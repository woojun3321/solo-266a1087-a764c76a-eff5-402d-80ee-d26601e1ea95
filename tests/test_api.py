"""Flask 接口层自测：/api/plan、/api/replan、/api/health 与错误处理。

直接运行：python -I tests/test_api.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402


def sample_config():
    return {
        "target_pdu": 0,
        "pdus": [
            {"name": "A", "rating": 2000, "outlets": 4, "disabled_outlets": []},
            {"name": "B", "rating": 2000, "outlets": 4, "disabled_outlets": []},
            {"name": "C", "rating": 2000, "outlets": 4, "disabled_outlets": []},
        ],
        "servers": [
            {"name": "S1", "power": 1000, "connections": [0, 1]},
            {"name": "S2", "power": 800, "connections": [0, 2]},
        ],
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def test_health_and_index(self):
        self.assertEqual(self.client.get("/api/health").get_json(), {"status": "ok"})
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("PDU".encode(), page.data)

    def test_plan_success_both_objectives(self):
        for obj in ("moves", "peak"):
            resp = self.client.post("/api/plan", json={**sample_config(), "objective": obj})
            self.assertEqual(resp.status_code, 200, resp.data)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            plan = data["plan"]
            self.assertTrue(plan["feasible"])
            self.assertEqual(plan["objective"], obj)
            self.assertNotIn(plan["target_pdu"], plan["final"]["state"])
            self.assertIn("steps", plan)
            self.assertIn("peak_rate", plan)

    def test_plan_invalid_payload(self):
        resp = self.client.post("/api/plan", json={"pdus": [], "servers": [], "target_pdu": 0})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

        resp2 = self.client.post("/api/plan", data="not-json")
        self.assertEqual(resp2.status_code, 400)

    def test_plan_infeasible_returns_200_with_flag(self):
        cfg = sample_config()
        # 初始安全，但腾空 A 后唯一备选 PDU 无法同时满足双路异 PDU/容量
        cfg["pdus"] = [
            {"name": "A", "rating": 5000, "outlets": 4},
            {"name": "B", "rating": 5000, "outlets": 4},
            {"name": "C", "rating": 5000, "outlets": 1},
        ]
        cfg["servers"] = [
            {"name": "S1", "power": 2000, "connections": [0, 1]},
            {"name": "S2", "power": 2000, "connections": [0, 2]},
        ]
        resp = self.client.post("/api/plan", json=cfg)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["plan"]["feasible"])
        self.assertIn("reason", data["plan"])
        self.assertIn("current_snapshot", data["plan"])

    def test_replan_after_failure_flow(self):
        # 先生成方案
        resp = self.client.post("/api/plan", json=sample_config())
        plan = resp.get_json()["plan"]
        step0 = plan["steps"][0]
        self.assertEqual(step0["action"], "move")

        # 模拟拔线后插接失败：线悬空，停用目标插座，带实接插座回传
        current = plan["initial"]["state"][:]
        current[step0["cord_index"]] = None
        outlets = {}
        for idx, w in enumerate(plan["initial"]["wiring"]):
            if w["pdu"] is not None and idx != step0["cord_index"]:
                outlets[str(idx)] = [w["pdu"], w["outlet"]]

        replan_resp = self.client.post("/api/replan", json={
            "config": sample_config(),
            "objective": "moves",
            "current_connections": current,
            "current_outlets": outlets,
            "extra_disabled": [[step0["dst_pdu"], step0["dst_outlet"]]],
        })
        self.assertEqual(replan_resp.status_code, 200, replan_resp.data)
        new_plan = replan_resp.get_json()["plan"]
        self.assertTrue(new_plan["feasible"])
        # 新方案不得再使用被停用的插座
        for st in new_plan["steps"]:
            if st.get("dst_pdu") == step0["dst_pdu"]:
                self.assertNotEqual(st["dst_outlet"], step0["dst_outlet"])

    def test_replan_missing_fields(self):
        resp = self.client.post("/api/replan", json={"config": {}})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

    def test_replan_unsafe_current_rejected(self):
        # 当前接线本身过载：返回 400 而不是给出危险方案
        cfg = sample_config()
        cfg["pdus"][1]["rating"] = 100  # B 额定调到极低
        resp = self.client.post("/api/replan", json={
            "config": cfg,
            "objective": "moves",
            "current_connections": [0, 1, 0, 2],
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不安全", resp.get_json()["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
