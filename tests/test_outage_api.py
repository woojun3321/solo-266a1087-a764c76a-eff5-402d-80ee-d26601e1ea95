"""断供告警回放 HTTP 接口自测。

直接运行：python -I tests/test_outage_api.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from app.outage import OutageStore  # noqa: E402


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


class OutageApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store = OutageStore(str(Path(self.tmp.name) / "outage.sqlite3"))
        self.app = create_app(outage_store=store)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, limit=2):
        resp = self.client.post(
            "/api/outage/start",
            json={"config": outage_config(), "backfill_limit": limit},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        return data["session_id"]

    def test_page_and_health(self):
        page = self.client.get("/outage")
        self.assertEqual(page.status_code, 200)
        self.assertIn("断供告警".encode(), page.data)
        self.assertEqual(self.client.get("/api/health").get_json(), {"status": "ok"})

    def test_start_validation_errors(self):
        resp = self.client.post("/api/outage/start", json={"backfill_limit": 2})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])
        resp = self.client.post(
            "/api/outage/start",
            json={"config": outage_config(), "backfill_limit": -1},
        )
        self.assertEqual(resp.status_code, 400)
        # 一台服务器一路都不接
        cfg = outage_config()
        cfg["servers"][0]["connections"] = [None, None]
        resp = self.client.post(
            "/api/outage/start", json={"config": cfg, "backfill_limit": 2}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("至少接入一路", resp.get_json()["error"])

    def test_tick_readings_alarms_and_detail(self):
        sid = self.start(limit=1)
        # 秒 0：S1/S2 的 A 路（PDU0）失电，S1 B 路（PDU1）/S2 A路(PDU2) 失电
        for pdu, state in ((0, "off"), (1, "off"), (2, "off")):
            resp = self.client.post(
                f"/api/outage/{sid}/readings",
                json={"pdu_index": pdu, "sample_second": 0, "state": state},
            )
            self.assertEqual(resp.status_code, 200, resp.data)
        state = self.client.get(f"/api/outage/{sid}").get_json()
        self.assertEqual(state["clock"], 0)
        self.assertEqual(state["samples"][0]["statuses"], ["out", "out"])
        self.assertEqual(len(state["alarms"]), 2)
        self.assertEqual(state["alarms"][0]["start"], 0)

        # 同 PDU 同秒第二条读数被拒绝
        resp = self.client.post(
            f"/api/outage/{sid}/readings",
            json={"pdu_index": 0, "sample_second": 0, "state": "on"},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("只收一条", resp.get_json()["error"])

        # 改线（下一秒生效）→ 推进时钟 → 核对详情
        resp = self.client.post(
            f"/api/outage/{sid}/wiring",
            json={"cord_index": 0, "pdu_index": 2},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.get_json()["change"]["effective_from"], 1)

        tick = self.client.post(f"/api/outage/{sid}/tick", json={"seconds": 3})
        self.assertEqual(tick.status_code, 200, tick.data)
        ticked = tick.get_json()
        self.assertEqual(ticked["clock"], 3)
        self.assertEqual(ticked["current_wiring"][0]["pdu_index"], 2)

        detail = self.client.get(f"/api/outage/{sid}/samples/0").get_json()
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["detail"]["wiring"][0]["pdu_index"], 0)
        detail1 = self.client.get(f"/api/outage/{sid}/samples/1").get_json()["detail"]
        self.assertEqual(detail1["wiring"][0]["pdu_index"], 2)
        # 秒 1 的 S1 现在接 PDU2（改线前 PDU1 的失电读数不再算数）→ 缺报
        self.assertEqual(detail1["servers"][0]["status"], "missing")

        # 逾期读数照收但不改结论
        before = self.client.get(f"/api/outage/{sid}").get_json()
        resp = self.client.post(
            f"/api/outage/{sid}/readings",
            json={"pdu_index": 2, "sample_second": 1, "state": "on"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["reading"]["on_time"])
        after = self.client.get(f"/api/outage/{sid}").get_json()
        self.assertEqual(after["samples"], before["samples"])

    def test_wiring_validation_via_api(self):
        sid = self.start(limit=2)
        resp = self.client.post(
            f"/api/outage/{sid}/wiring",
            json={"cord_index": 0, "pdu_index": 1},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("同一台 PDU", resp.get_json()["error"])
        resp = self.client.post(f"/api/outage/{sid}/wiring",
                                json={"cord_index": 8, "pdu_index": 0})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.get(f"/api/outage/{sid}/samples/99")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.get("/api/outage/no-such-session")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
