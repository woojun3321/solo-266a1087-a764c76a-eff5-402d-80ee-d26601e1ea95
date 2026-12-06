"""规划引擎自测：换线排程、安全不变量、插接失败续排、无方案停机等。

直接运行：python -I tests/test_planner.py
也可被 pytest 收集。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.planner import (  # noqa: E402
    ValidationError,
    build_plan,
    build_state,
    normalize_config,
    pdu_loads,
    state_safety,
)


def base_config(pdus, servers, target=0):
    return {"pdus": pdus, "servers": servers, "target_pdu": target}


def check_path_safety(test, cfg, states):
    """路径上每个状态都必须满足：不断供、不双路同 PDU、不过载、不超插座。"""
    for st in states:
        ok, reason = state_safety(cfg, st)
        test.assertTrue(ok, f"路径出现不安全状态 {st}: {reason}")


def check_final(test, plan_result, cfg):
    test.assertTrue(plan_result["feasible"])
    target = cfg["target_pdu"]
    final_state = plan_result["final"]["state"]
    test.assertNotIn(target, final_state, "完工后待腾空 PDU 仍有电源线")
    # 双线服务器恢复双路且异 PDU
    per_server = {}
    for idx, (srv, _, _) in enumerate(cfg["cords"]):
        per_server.setdefault(srv, []).append(final_state[idx])
    for srv, placements in per_server.items():
        online = [p for p in placements if p is not None]
        if len(placements) == 2:
            test.assertEqual(len(online), 2, "双线服务器未恢复双路")
            test.assertNotEqual(online[0], online[1], "双路落在同一 PDU")
        else:
            test.assertEqual(len(online), 1, "单线服务器离线")


def states_of(result):
    """从实体化步骤中重建完整状态序列（含拔线中间态）。"""
    states = [result["initial"]["state"]]
    for st in result["steps"]:
        if st.get("after_unplug") is not None:
            states.append(st["after_unplug"]["state"])
        states.append(st["after"]["state"])
    return states


class PlannerTests(unittest.TestCase):
    def test_01_basic_evacuation_min_moves(self):
        """三台 PDU、一台双线服务器：A 路线只需一次带电换线到 C（B 路线不动）。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 1000, "outlets": 2},
                {"name": "B", "rating": 1000, "outlets": 2},
                {"name": "C", "rating": 1000, "outlets": 2},
            ],
            servers=[{"name": "S1", "power": 1000, "connections": [0, 1]}],
            target=0,
        )
        result = build_plan(cfg_in, objective="moves")
        cfg = normalize_config(cfg_in)
        self.assertTrue(result["feasible"])
        self.assertEqual(result["move_count"], 1)
        check_path_safety(self, cfg, states_of(result))
        check_final(self, result, cfg)
        # 峰值：任一 PDU 最多承担半功率 500W/1000W = 50%
        self.assertAlmostEqual(result["peak_rate"], 0.5, places=3)
        # 双线带电换线含拔线悬空中间态；每一步都带负载快照且悬空态安全
        for st in result["steps"]:
            self.assertIn("pdus", st["before"])
            self.assertIn("load_rate", st["after"]["pdus"][0])
            self.assertIsNotNone(st["after_unplug"], "双线换线必须含拔线中间态")
            check_path_safety(self, cfg, [st["after_unplug"]["state"]])
        # 完工状态：原 B 路线保持不动，A 路线落到 C
        self.assertEqual(result["final"]["state"], [2, 1])

    def test_01b_unplug_intermediate_when_premove_needed(self):
        """两台服务器占用待检修 PDU 时，双线换线带拔线悬空中间态且全程不断供。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 2000, "outlets": 4},
                {"name": "B", "rating": 2000, "outlets": 2},
                {"name": "C", "rating": 2000, "outlets": 2},
            ],
            servers=[
                {"name": "S1", "power": 1000, "connections": [0, 1]},
                {"name": "S2", "power": 1000, "connections": [0, 2]},
            ],
            target=0,
        )
        result = build_plan(cfg_in, objective="moves")
        cfg = normalize_config(cfg_in)
        self.assertTrue(result["feasible"])
        check_path_safety(self, cfg, states_of(result))
        check_final(self, result, cfg)
        # 每一步都是双线 move，带悬空中间态快照
        self.assertTrue(result["steps"])
        for st in result["steps"]:
            self.assertIsNotNone(st["after_unplug"], "双线换线必须给出拔线中间态")
        # 拔线后该服务器另一根仍在线
        for st in result["steps"]:
            states = st["after_unplug"]["state"]
            cord = st["cord_index"]
            srv = cfg["cords"][cord][0]
            sibling_online = any(
                states[i] is not None for i, (s, _, _) in enumerate(cfg["cords"])
                if s == srv and i != cord
            )
            self.assertTrue(sibling_online, "拔线后同服务器另一根必须在线")

    def test_02_single_cord_full_power(self):
        """单线服务器电源线承担全功率；腾空所在 PDU 需别处能吃下全功率。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 1200, "outlets": 2},
                {"name": "B", "rating": 1200, "outlets": 2},
            ],
            servers=[{"name": "S1", "power": 1000, "connections": [0]}],
            target=0,
        )
        result = build_plan(cfg_in, objective="moves")
        cfg = normalize_config(cfg_in)
        self.assertTrue(result["feasible"], "B(1200W) 应能承接 1000W 单线全功率")
        check_path_safety(self, cfg, states_of(result))
        check_final(self, result, cfg)
        # 单线只能带电直接换线，不允许悬空
        self.assertEqual(result["move_count"], 1)
        self.assertEqual(result["steps"][0]["action"], "move")
        self.assertNotIn("after_unplug", result["steps"][0])
        self.assertEqual(result["final"]["state"], [1])
        self.assertAlmostEqual(result["peak_rate"], 1000 / 1200, places=3)

        # 备选 PDU 额定功率不足：无方案
        tight = base_config(
            pdus=[
                {"name": "A", "rating": 1200, "outlets": 2},
                {"name": "B", "rating": 800, "outlets": 2},
            ],
            servers=[{"name": "S1", "power": 1000, "connections": [0]}],
            target=0,
        )
        self.assertFalse(build_plan(tight, "moves")["feasible"])

    def test_03_no_solution_overload(self):
        """两台双线服务器、唯一备选 PDU 容量不足：无安全方案，当前接线不动。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 5000, "outlets": 4},
                {"name": "B", "rating": 3000, "outlets": 4},
            ],
            servers=[
                {"name": "S1", "power": 2000, "connections": [0, 1]},
                {"name": "S2", "power": 2000, "connections": [0, 1]},
            ],
            target=0,
        )
        result = build_plan(cfg_in, objective="moves")
        self.assertFalse(result["feasible"])
        # 腾空 A 后 B 需承担 4000W > 3000W，且只有一台备选 PDU 无法双路异 PDU
        self.assertIn("没有可行", result["reason"])
        self.assertEqual(result["current_snapshot"]["state"], [0, 1, 0, 1])

    def test_04_two_objectives_consistency_and_ordering(self):
        """两种优化目标都安全可达；峰值最优的峰值不高于最少换线方案，
        且若峰值更优则允许付出更多换线次数。"""
        pdus = [
            {"name": "A", "rating": 1000, "outlets": 6},
            {"name": "B", "rating": 1000, "outlets": 6},
            {"name": "C", "rating": 1000, "outlets": 6},
            {"name": "D", "rating": 1000, "outlets": 6},
        ]
        servers = [
            {"name": "S1", "power": 600, "connections": [0, 1]},
            {"name": "S2", "power": 1000, "connections": [0, 2]},
            {"name": "S3", "power": 600, "connections": [1, 3]},
        ]
        cfg_in = base_config(pdus=pdus, servers=servers, target=0)
        cfg = normalize_config(cfg_in)

        moves = build_plan(cfg_in, objective="moves")
        peak = build_plan(cfg_in, objective="peak")
        self.assertTrue(moves["feasible"] and peak["feasible"])
        check_path_safety(self, cfg, states_of(moves))
        check_path_safety(self, cfg, states_of(peak))
        check_final(self, moves, cfg)
        check_final(self, peak, cfg)

        # 最少换线目标在该目标下确实给出最小次数
        self.assertLessEqual(moves["move_count"], peak["move_count"])
        # 峰值最优目标给出不更高的峰值
        self.assertLessEqual(peak["peak_rate"], moves["peak_rate"])
        # 峰值最优方案的峰值不低于其完工状态峰值（路径上各态都在统计内）
        self.assertGreaterEqual(peak["peak_rate"], max(
            p["load_rate"] for p in peak["final"]["pdus"]
        ) - 1e-9)

    def test_04b_divergence_when_exists(self):
        """限制 D 的插座余量，制造“次数最少峰值高 / 峰值最优步数多”的真实分歧。"""
        pdus = [
            {"name": "A", "rating": 1000, "outlets": 6},
            {"name": "B", "rating": 1000, "outlets": 6},
            {"name": "C", "rating": 1000, "outlets": 6},
            {"name": "D", "rating": 1000, "outlets": 2},
        ]
        # 初始负载：A=700 B=500 C=900 D=100
        servers = [
            {"name": "S1", "power": 400,  "connections": [0, 1]},  # 200/200
            {"name": "S2", "power": 1000, "connections": [0, 2]},  # 500/500
            {"name": "S3", "power": 600,  "connections": [1, 2]},  # 300/300
            {"name": "S4", "power": 200,  "connections": [2, 3]},  # 100/100
        ]
        cfg_in = base_config(pdus=pdus, servers=servers, target=0)
        cfg = normalize_config(cfg_in)
        moves = build_plan(cfg_in, "moves")
        peak = build_plan(cfg_in, "peak")
        self.assertTrue(moves["feasible"] and peak["feasible"])
        check_path_safety(self, cfg, states_of(moves))
        check_path_safety(self, cfg, states_of(peak))
        check_final(self, moves, cfg)
        check_final(self, peak, cfg)
        # 最少换线：2 次、峰值 100%；峰值最优：多一次腾挪（3 次）、峰值 90%
        self.assertEqual(moves["move_count"], 2)
        self.assertAlmostEqual(moves["peak_rate"], 1.0, places=3)
        self.assertEqual(peak["move_count"], 3)
        self.assertAlmostEqual(peak["peak_rate"], 0.9, places=3)
        self.assertLess(peak["peak_rate"], moves["peak_rate"])
        self.assertGreater(peak["move_count"], moves["move_count"])

    def test_05_replan_after_plug_failure(self):
        """演练中插接失败：停用目标插座，从实接状态续排得到新方案。"""
        pdus = [
            {"name": "A", "rating": 2000, "outlets": 4},
            {"name": "B", "rating": 2000, "outlets": 2},
            {"name": "C", "rating": 2000, "outlets": 4},
        ]
        servers = [
            {"name": "S1", "power": 1000, "connections": [0, 1]},
            {"name": "S2", "power": 800, "connections": [0, 2]},
        ]
        cfg_in = base_config(pdus=pdus, servers=servers, target=0)
        first = build_plan(cfg_in, objective="moves")
        self.assertTrue(first["feasible"])

        # 演练第一步是一次 move；模拟拔线后插接目标插座失败。
        step0 = first["steps"][0]
        self.assertEqual(step0["action"], "move")
        self.assertEqual(step0["src_pdu"], 0)
        failed_pdu = step0["dst_pdu"]
        failed_outlet = step0["dst_outlet"]  # 1 基
        # 目标 PDU 至少有 2 个插座，停用一个后仍有余量可以续排
        self.assertGreaterEqual(cfg_in["pdus"][failed_pdu]["outlets"], 2)

        # 实接状态：被拔的线悬空，其余保持；实接插座按方案编号回传
        current = first["initial"]["state"]
        current[step0["cord_index"]] = None
        current_outlets = {}
        for idx, w in enumerate(first["initial"]["wiring"]):
            if w["pdu"] is not None and idx != step0["cord_index"]:
                current_outlets[idx] = [w["pdu"], w["outlet"]]

        replanned = build_plan(
            cfg_in,
            objective="moves",
            current_connections=current,
            extra_disabled=[[failed_pdu, failed_outlet]],
            current_outlets=current_outlets,
        )
        cfg2 = normalize_config(cfg_in)
        cfg2["pdus"][failed_pdu]["disabled_outlets"] = [failed_outlet - 1]
        self.assertTrue(replanned["feasible"], "目标 PDU 还有第二个插座，应能续排")
        check_path_safety(self, cfg2, states_of(replanned))
        check_final(self, replanned, cfg2)
        # 续排实体化沿用现场插座：未动过的线插座编号不变
        for idx, pair in current_outlets.items():
            self.assertEqual(replanned["initial"]["wiring"][idx]["pdu"], pair[0])
            self.assertEqual(replanned["initial"]["wiring"][idx]["outlet"], pair[1])
        # 新方案任何动作都不得再使用已停用插座
        for st in replanned["steps"]:
            if st.get("dst_pdu") == failed_pdu:
                self.assertNotEqual(st["dst_outlet"], failed_outlet)

    def test_06_replan_blocks_when_no_safe_plan(self):
        """停用插座后无安全方案：feasible=False，停在当前接线。"""
        pdus = [
            {"name": "A", "rating": 2000, "outlets": 2},
            {"name": "B", "rating": 2000, "outlets": 1},
        ]
        servers = [{"name": "S1", "power": 1000, "connections": [0, 1]}]
        cfg_in = base_config(pdus=pdus, servers=servers, target=0)
        # 当前实接：A 路线悬空，B 上有一根线；B 唯一插座停用 → 悬空线无处可去
        result = build_plan(
            cfg_in,
            objective="moves",
            current_connections=[None, 1],
            extra_disabled=[[1, 1]],
        )
        self.assertFalse(result["feasible"])
        self.assertEqual(result["current_snapshot"]["state"], [None, 1])

    def test_07_invariants_never_violated(self):
        """随机化若干配置，所有返回路径上绝不断供/不过载/不双路同 PDU。"""
        import random

        rng = random.Random(42)
        for trial in range(60):
            n_pdu = rng.randint(2, 4)
            n_srv = rng.randint(1, 4)
            pdus = [
                {"name": f"P{i}", "rating": rng.choice([800, 1200, 2000, 3000]),
                 "outlets": rng.randint(2, 6)}
                for i in range(n_pdu)
            ]
            servers = []
            for i in range(n_srv):
                nc = rng.choice([1, 2])
                if nc == 1:
                    conns = [rng.randrange(n_pdu)]
                else:
                    a, b = rng.sample(range(n_pdu), 2)
                    conns = [a, b]
                servers.append({"name": f"S{i}", "power": rng.choice([400, 600, 800, 1000]),
                                "connections": conns})
            cfg_in = base_config(pdus=pdus, servers=servers, target=rng.randrange(n_pdu))
            try:
                cfg = normalize_config(cfg_in)
            except ValidationError:
                continue
            # 只对本身安全的初始接线做规划测试
            if not state_safety(cfg, build_state(cfg))[0]:
                continue
            for obj in ("moves", "peak"):
                result = build_plan(cfg_in, objective=obj)
                if not result["feasible"]:
                    continue
                check_path_safety(self, cfg, states_of(result))
                check_final(self, result, cfg)
                # 每个快照内同一 PDU 的插座编号不得冲突，且不得落在停用插座上
                disabled = [set(p.get("disabled_outlets", []) or []) for p in pdus]
                for snap in [result["initial"]] + [s["after"] for s in result["steps"]] + [result["final"]]:
                    seen = {}
                    for w in snap["wiring"]:
                        if w["pdu"] is None:
                            continue
                        self.assertNotIn(w["outlet"] - 1, disabled[w["pdu"]])
                        key = (w["pdu"], w["outlet"])
                        self.assertNotIn(key, seen, f"插座冲突 {key}")
                        seen[key] = True
                for pdu_snap in result["final"]["pdus"]:
                    self.assertLessEqual(pdu_snap["used_outlets"], pdu_snap["capacity"])

    def test_08_validation_errors(self):
        """非法输入被明确拒绝。"""
        with self.assertRaises(ValidationError):
            normalize_config({"pdus": [], "servers": [], "target_pdu": 0})
        # 零/负额定功率、插座数非法
        with self.assertRaises(ValidationError):
            normalize_config(base_config(
                [{"name": "A", "rating": 0, "outlets": 2},
                 {"name": "B", "rating": 1000, "outlets": 2}],
                [{"name": "S", "power": 100, "connections": [0, 1]}], target=0,
            ))
        with self.assertRaises(ValidationError):
            normalize_config(base_config(
                [{"name": "A", "rating": 1000, "outlets": 2},
                 {"name": "B", "rating": 1000, "outlets": 2}],
                [{"name": "S", "power": 100, "connections": [0, 1]}], target=5,
            ))
        # 停用插座越界
        with self.assertRaises(ValidationError):
            normalize_config(base_config(
                [{"name": "A", "rating": 1000, "outlets": 2, "disabled_outlets": [3]},
                 {"name": "B", "rating": 1000, "outlets": 2}],
                [{"name": "S", "power": 100, "connections": [0, 1]}], target=0,
            ))
        bad = base_config(
            [{"name": "A", "rating": 1000, "outlets": 2},
             {"name": "B", "rating": 1000, "outlets": 2}],
            [{"name": "S", "power": 1000, "connections": [0, 0]}], target=0,
        )
        with self.assertRaises(ValidationError):
            normalize_config(bad)  # 双路同 PDU
        with self.assertRaises(ValidationError):
            build_plan(bad, objective="unknown")
        # 单线服务器只有一台 PDU：配置合法但无法腾空，返回不可行而非报错
        single = base_config(
            [{"name": "A", "rating": 100, "outlets": 1}],
            [{"name": "S", "power": 100, "connections": [0]}], target=0,
        )
        self.assertFalse(build_plan(single, "moves")["feasible"])

    def test_09_outlet_capacity_and_disabled(self):
        """插座容量约束：目标 PDU 之外插座不够时无方案；停用插座参与容量计算。"""
        pdus = [
            {"name": "A", "rating": 5000, "outlets": 4},
            {"name": "B", "rating": 5000, "outlets": 1},
            {"name": "C", "rating": 5000, "outlets": 4},
        ]
        # 初始：两台服务器双线分布在 A、C（B 空闲，仅 1 插座）
        servers = [
            {"name": "S1", "power": 100, "connections": [0, 2]},
            {"name": "S2", "power": 100, "connections": [0, 2]},
        ]
        cfg_in = base_config(pdus=pdus, servers=servers, target=0)
        result = build_plan(cfg_in, objective="moves")
        # 腾空 A 的 2 根线需落到 B/C 且双路异 PDU；B 仅 1 插座，C 已各占 1 个，
        # 容量/双路约束下无可行方案
        self.assertFalse(result["feasible"])

        # 静态配置里把某台 PDU 插座全部停用：配置阶段即拒绝
        cfg_in2 = base_config(
            pdus=[
                {"name": "A", "rating": 1000, "outlets": 2},
                {"name": "B", "rating": 1000, "outlets": 1, "disabled_outlets": [1]},
            ],
            servers=[{"name": "S", "power": 100, "connections": [0]}],
            target=0,
        )
        with self.assertRaises(ValidationError):
            normalize_config(cfg_in2)  # B 插座全部停用，配置即拒绝

        # 续排场景：一根双线悬空，其兄弟线所在 PDU 不能接（会同 PDU），
        # 另一台备选 PDU 的唯一插座刚被停用 → 悬空线无处可去，无方案、停在当前接线
        blocked_cfg = base_config(
            [{"name": "A", "rating": 1000, "outlets": 2},
             {"name": "B", "rating": 1000, "outlets": 1}],
            [{"name": "S", "power": 100, "connections": [0, 1]}], target=0,
        )
        blocked = build_plan(
            blocked_cfg,
            objective="moves",
            # S 的 A 路线悬空（兄弟线在 B）；B 唯一插座被停用，但兄弟线仍物理占用，
            # A 路线既不能接 B（同 PDU），B 也无可用插座
            current_connections=[None, 1],
            current_outlets={1: [1, 1]},
            extra_disabled=[[1, 1]],
        )
        self.assertFalse(blocked["feasible"])
        self.assertEqual(blocked["current_snapshot"]["state"], [None, 1])

    def test_10_peak_objective_never_worse(self):
        """峰值最优方案的峰值不得高于最少换线方案的峰值。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 3000, "outlets": 6},
                {"name": "B", "rating": 3000, "outlets": 6},
                {"name": "C", "rating": 3000, "outlets": 6},
            ],
            servers=[
                {"name": "S1", "power": 1200, "connections": [0, 1]},
                {"name": "S2", "power": 1000, "connections": [0, 2]},
                {"name": "S3", "power": 600, "connections": [1, 2]},
            ],
            target=0,
        )
        cfg = normalize_config(cfg_in)
        moves = build_plan(cfg_in, "moves")
        peak = build_plan(cfg_in, "peak")
        self.assertTrue(moves["feasible"] and peak["feasible"])
        self.assertLessEqual(peak["peak_rate"], moves["peak_rate"])
        check_path_safety(self, cfg, states_of(peak))
        check_final(self, peak, cfg)

    def test_11_already_evacuated_is_zero_steps(self):
        """待腾空 PDU 本来就没有线且双路完整：零步方案。"""
        cfg_in = base_config(
            pdus=[
                {"name": "A", "rating": 1000, "outlets": 2},
                {"name": "B", "rating": 1000, "outlets": 2},
                {"name": "C", "rating": 1000, "outlets": 2},
            ],
            servers=[{"name": "S", "power": 400, "connections": [1, 2]}],
            target=0,
        )
        result = build_plan(cfg_in, "moves")
        self.assertTrue(result["feasible"])
        self.assertEqual(result["move_count"], 0)
        self.assertEqual(len(result["steps"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
