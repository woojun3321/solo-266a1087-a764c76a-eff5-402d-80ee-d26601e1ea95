"""断供告警回放引擎自测：判定规则、改线生效、迟报与缺测、告警合并。

直接运行：python -I tests/test_outage.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.outage import (  # noqa: E402
    STATUS_MISSING,
    STATUS_ON,
    STATUS_OUT,
    STATUS_PENDING,
    OutageError,
    OutageStore,
    add_reading,
    change_wiring,
    get_sample_detail,
    get_state,
    start_session,
    tick,
)


def outage_config():
    return {
        "target_pdu": 0,
        "pdus": [
            {"name": "A", "rating": 2000, "outlets": 4},
            {"name": "B", "rating": 2000, "outlets": 4},
            {"name": "C", "rating": 2000, "outlets": 4},
        ],
        "servers": [
            {"name": "S1", "power": 1000, "connections": [0, 1]},
            {"name": "S2", "power": 800, "connections": [0, 2]},
        ],
    }


class OutageEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = OutageStore(str(Path(self.tmp.name) / "outage.sqlite3"))

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, limit=2, config=None):
        sid = start_session(self.store, config or outage_config(), limit)
        return sid, get_state(self.store, sid)

    def read(self, sid, pdu, second, state):
        return add_reading(self.store, sid, pdu, second, state)

    def status_at(self, state, server_index, second):
        for sample in state["samples"]:
            if sample["second"] == second:
                return sample["statuses"][server_index]
        raise AssertionError(f"没有采样秒 {second}")

    # ------------------------------------------------------------------
    def test_01_start_baseline_and_validation(self):
        sid, state = self.start(limit=2)
        self.assertEqual(state["clock"], 0)
        self.assertEqual(state["start_second"], 0)
        self.assertEqual(state["backfill_limit"], 2)
        self.assertEqual(state["current_wiring"][0]["pdu_index"], 0)
        self.assertEqual(state["current_wiring"][1]["pdu_index"], 1)
        self.assertEqual(len(state["samples"]), 1)
        # 尚未有读数：当前秒待补报而不是缺测
        self.assertEqual(self.status_at(state, 0, 0), STATUS_PENDING)
        self.assertEqual(state["alarms"], [])

        # 每台服务器至少接一路
        cfg = outage_config()
        cfg["servers"][0]["connections"] = [None, None]
        with self.assertRaises(OutageError):
            start_session(self.store, cfg, 2)
        # 两根线不能同 PDU
        cfg = outage_config()
        cfg["servers"][0]["connections"] = [0, 0]
        with self.assertRaises(OutageError):
            start_session(self.store, cfg, 2)
        # 补报时限必须是整数且在范围内
        for bad in (-1, 100000, "2", True, 1.5):
            with self.assertRaises(OutageError):
                start_session(self.store, outage_config(), bad)

    def test_02_any_on_wins_all_off_confirms_outage(self):
        sid, _ = self.start(limit=2)
        # 采样秒 0：S1 的 A/B 路都报失电 → 确认断供
        self.read(sid, 0, 0, "off")
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 0), STATUS_PENDING)  # B 路仍缺
        self.read(sid, 1, 0, "off")
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 0), STATUS_OUT)

        tick(self.store, sid, 1)  # clock=1
        # 采样秒 1：A 路来电、B 路缺报 → 任一路来电即判有电
        self.read(sid, 0, 1, "on")
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 1), STATUS_ON)
        self.assertEqual(len(state["alarms"]), 1)  # 只有秒 0 断供
        self.assertEqual(state["alarms"][0]["start"], 0)
        self.assertEqual(state["alarms"][0]["end"], 0)

    def test_03_early_conclusion_before_deadline(self):
        """截止前证据齐全即可提前定论（不必等时钟越过截止）。"""
        sid, _ = self.start(limit=3)
        self.read(sid, 0, 0, "off")
        tick(self.store, sid, 2)  # clock=2，采样秒 0 的截止是 3
        self.read(sid, 1, 0, "off")  # 仍在截止前提交
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 0), STATUS_OUT)
        self.assertTrue(state["readings"][1]["on_time"])
        self.assertEqual(state["alarms"][0]["start"], 0)
        self.assertEqual(state["alarms"][0]["end"], 0)

    def test_04_pending_then_missing_and_late_reading_does_not_change(self):
        sid, _ = self.start(limit=2)
        tick(self.store, sid, 4)  # clock=4；采样秒 0 的截止为 2，已过期
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 0), STATUS_MISSING)
        self.assertEqual(self.status_at(state, 1, 0), STATUS_MISSING)
        self.assertEqual(state["missing_segments"][0]["start"], 0)
        self.assertEqual(self.status_at(state, 0, 4), STATUS_PENDING)
        self.assertEqual(state["pending_segments"][0]["start"], 2)
        before = [s["statuses"] for s in state["samples"]]

        # 逾期补录两条“失电”读数：只留痕（on_time=False），不改缺测结论
        late1 = self.read(sid, 0, 0, "off")
        late2 = self.read(sid, 1, 0, "off")
        self.assertFalse(late1["on_time"])
        self.assertFalse(late2["on_time"])
        after = get_state(self.store, sid)
        self.assertEqual([s["statuses"] for s in after["samples"]], before)
        self.assertEqual(self.status_at(after, 0, 0), STATUS_MISSING)

        # 迟到读数仍记录在案，核对页能看出逾期提交且不参与判定
        detail = get_sample_detail(self.store, sid, 0)
        self.assertTrue(detail["expired"])
        for item in detail["readings"]:
            self.assertFalse(item["on_time"])
            self.assertFalse(item["used"])

    def test_05_rewiring_takes_effect_next_second_and_not_retroactive(self):
        sid, initial = self.start(limit=1)
        # 采样秒 0 两路失电 → 断供
        self.read(sid, 0, 0, "off")
        self.read(sid, 1, 0, "off")
        self.assertEqual(
            self.status_at(get_state(self.store, sid), 0, 0), STATUS_OUT
        )

        # clock=0 时改线：S1-A 从 PDU0 挪到 PDU2，下一秒（1）起生效
        change = change_wiring(self.store, sid, 0, 2)
        self.assertEqual(change["effective_from"], 1)
        state = get_state(self.store, sid)
        self.assertEqual(state["current_wiring"][0]["pdu_index"], 0)  # 本秒仍按旧线
        self.assertEqual(state["wiring_changes"][0]["effective_from"], 1)

        # 秒 0 核对：接线仍是 A→PDU0，结论不变
        detail0 = get_sample_detail(self.store, sid, 0)
        self.assertEqual(detail0["wiring"][0]["pdu_index"], 0)
        # 推进到 1：新接线生效，旧读数不再参与
        tick(self.store, sid, 1)
        detail1 = get_sample_detail(self.store, sid, 1)
        self.assertEqual(detail1["wiring"][0]["pdu_index"], 2)
        self.assertEqual(detail1["wiring"][0]["since"], 1)
        state = get_state(self.store, sid)
        self.assertEqual(state["current_wiring"][0]["pdu_index"], 2)
        # 采样秒 1 的 A 路现在读 PDU2；PDU2 来电 → 有电
        self.read(sid, 2, 1, "on")
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 1), STATUS_ON)
        # 秒 0 仍是断供，不被新接线追溯改写
        self.assertEqual(self.status_at(state, 0, 0), STATUS_OUT)

        # 改线校验：双线不能同 PDU；单线/最后一路不能拔空
        with self.assertRaises(OutageError):
            change_wiring(self.store, sid, 0, 1)  # S1-B 已在 PDU1
        with self.assertRaises(OutageError):
            change_wiring(self.store, sid, 0, 9)
        # 先把 A 路改接 PDU2 已生效；再把 B 路拔空仍有一路，允许
        ch = change_wiring(self.store, sid, 1, None)
        self.assertEqual(ch["effective_from"], state["clock"] + 1)
        with self.assertRaises(OutageError):
            # 下一时钟把 A 路也拔空会使服务器一路都不接
            change_wiring(self.store, sid, 0, None)

    def test_06_missing_splits_adjacent_outages_and_contiguous_merges(self):
        sid, _ = self.start(limit=1)
        # 秒 0：两路失电 → 断供
        self.read(sid, 0, 0, "off")
        self.read(sid, 1, 0, "off")
        tick(self.store, sid, 1)  # clock=1
        # 秒 1：只报 A 路失电，B 路缺报 → 待补报
        self.read(sid, 0, 1, "off")
        tick(self.store, sid, 1)  # clock=2；秒 1 截止 2，尚未过期
        self.assertEqual(
            self.status_at(get_state(self.store, sid), 0, 1), STATUS_PENDING
        )
        # 秒 2：两路失电 → 断供
        self.read(sid, 0, 2, "off")
        self.read(sid, 1, 2, "off")
        tick(self.store, sid, 2)  # clock=4；秒 1 截止 2 已过期
        state = get_state(self.store, sid)
        self.assertEqual(self.status_at(state, 0, 0), STATUS_OUT)
        self.assertEqual(self.status_at(state, 0, 1), STATUS_MISSING)
        self.assertEqual(self.status_at(state, 0, 2), STATUS_OUT)
        self.assertEqual(len(state["alarms_by_server"][0]["alarms"]), 2)
        first, second = state["alarms_by_server"][0]["alarms"]
        self.assertEqual((first["start"], first["end"]), (0, 0))
        self.assertEqual((second["start"], second["end"]), (2, 2))
        # 缺测段被单独标出
        self.assertTrue(any(
            seg["start"] == 1 and seg["end"] == 1
            for seg in state["missing_segments"]
        ))

        # 连续断供合并为一条告警：另起一场回放，秒 0/1 都两路失电
        sid2, _ = self.start(limit=0)
        for sec in (0, 1):
            if sec == 1:
                tick(self.store, sid2, 1)
            self.read(sid2, 0, sec, "off")
            self.read(sid2, 1, sec, "off")
        state2 = get_state(self.store, sid2)
        alarms = state2["alarms_by_server"][0]["alarms"]
        self.assertEqual(len(alarms), 1)
        self.assertEqual((alarms[0]["start"], alarms[0]["end"]), (0, 1))
        self.assertEqual(alarms[0]["samples"], 2)

    def test_07_duplicate_reading_and_bounds(self):
        sid, _ = self.start(limit=2)
        self.read(sid, 0, 0, "on")
        with self.assertRaises(OutageError) as ctx:
            self.read(sid, 0, 0, "off")
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(OutageError):
            self.read(sid, 0, 1, "on")  # 未来采样秒
        with self.assertRaises(OutageError):
            self.read(sid, 9, 0, "on")
        with self.assertRaises(OutageError):
            self.read(sid, 0, 0, "断供")  # 状态只能是 on/off

    def test_08_detail_exposes_wiring_readings_and_missing(self):
        sid, _ = self.start(limit=2)
        tick(self.store, sid, 2)
        self.read(sid, 0, 1, "on")
        detail = get_sample_detail(self.store, sid, 1)
        self.assertEqual(detail["second"], 1)
        self.assertEqual(detail["deadline_second"], 3)
        self.assertFalse(detail["expired"])
        server = detail["servers"][0]
        # S1 A路接 PDU0（读数 on），B路接 PDU1（缺报）
        self.assertEqual(server["cords"][0]["pdu_index"], 0)
        self.assertEqual(server["cords"][0]["reading"], "on")
        self.assertIsNone(server["cords"][1]["reading"])
        self.assertEqual(server["status"], STATUS_ON)
        self.assertIn("A", server["reason"])
        # S2 的 A 路接 PDU0 有读数，C 缺报；任一路来电仍然有电
        self.assertEqual(detail["servers"][1]["status"], STATUS_ON)
        self.assertIn("B", detail["servers"][0]["missing_pdus"])

        with self.assertRaises(OutageError):
            get_sample_detail(self.store, sid, 3)  # 超出当前时钟

    def test_09_session_not_found(self):
        with self.assertRaises(OutageError) as ctx:
            get_state(self.store, "nope")
        self.assertEqual(ctx.exception.status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
