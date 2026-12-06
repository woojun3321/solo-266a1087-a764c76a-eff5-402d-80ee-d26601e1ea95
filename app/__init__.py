"""PDU 换线演练 Flask 应用。

路由：
- GET  /            演练页面
- POST /api/plan    依据配置生成换线方案（初次规划）
- POST /api/replan  依据实接状态与新增停用插座续排（插接失败后续排）
- GET  /api/health  健康检查
"""

from flask import Flask, jsonify, render_template, request

from .planner import ValidationError, build_plan


def create_app():
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.post("/api/plan")
    def plan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        objective = payload.get("objective", "moves")
        try:
            result = build_plan(payload, objective=objective)
        except ValidationError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "plan": result})

    @app.post("/api/replan")
    def replan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        config = payload.get("config")
        current = payload.get("current_connections")
        extra_disabled = payload.get("extra_disabled", []) or []
        current_outlets = payload.get("current_outlets")
        objective = payload.get("objective", "moves")
        if not isinstance(config, dict):
            return jsonify({"ok": False, "error": "缺少原始配置 config"}), 400
        if not isinstance(current, list):
            return jsonify({"ok": False, "error": "缺少当前接线 current_connections"}), 400
        try:
            result = build_plan(
                config,
                objective=objective,
                current_connections=current,
                extra_disabled=extra_disabled,
                current_outlets=current_outlets,
            )
        except ValidationError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "plan": result})

    return app


app = create_app()
