"""PDU 换线演练 Flask 应用。

路由：
- GET  /            换线演练页面
- GET  /outage      断供告警回放页面
- POST /api/plan    依据配置生成换线方案（初次规划）
- POST /api/replan  依据实接状态与新增停用插座续排（插接失败后续排）
- GET  /api/health  健康检查

断供告警回放接口（会话级，SQLite 持久化，gunicorn 多 worker 共享）：
- POST /api/outage/start             开播：提交配置与补报时限
- GET  /api/outage/<sid>             当前时钟、接线、读数、告警与缺测汇总
- POST /api/outage/<sid>/tick        推进模拟时钟
- POST /api/outage/<sid>/readings    补录 PDU 采样读数
- POST /api/outage/<sid>/wiring      改线（下一秒生效）
- GET  /api/outage/<sid>/samples/<s> 核对单个采样秒
"""

from flask import Flask, jsonify, render_template, request

from .outage import (
    OutageError,
    OutageStore,
    add_reading,
    change_wiring,
    default_db_path,
    get_sample_detail,
    get_state,
    start_session,
    tick,
)
from .planner import ValidationError, build_plan


def create_app(outage_store=None):
    app = Flask(__name__)
    store = outage_store or OutageStore(default_db_path())

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/outage")
    def outage_page():
        return render_template("outage.html")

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

    # ------------------------------------------------------------------
    # 断供告警回放
    # ------------------------------------------------------------------

    def _json_body():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise OutageError("请求体必须是 JSON 对象")
        return payload

    def _outage_response(fn):
        try:
            return jsonify({"ok": True, **fn()})
        except OutageError as exc:
            return jsonify({"ok": False, "error": str(exc)}), exc.status

    @app.post("/api/outage/start")
    def outage_start():
        def run():
            payload = _json_body()
            config = payload.get("config")
            if not isinstance(config, dict):
                raise OutageError("缺少配置 config")
            limit = payload.get("backfill_limit")
            if limit is None:
                raise OutageError("缺少补报时限 backfill_limit")
            sid = start_session(store, config, limit)
            return {"session_id": sid, "state": get_state(store, sid)}

        return _outage_response(run)

    @app.get("/api/outage/<session_id>")
    def outage_state(session_id):
        return _outage_response(lambda: get_state(store, session_id))

    @app.post("/api/outage/<session_id>/tick")
    def outage_tick(session_id):
        def run():
            payload = request.get_json(silent=True) or {}
            seconds = payload.get("seconds", 1)
            tick(store, session_id, seconds)
            return get_state(store, session_id)

        return _outage_response(run)

    @app.post("/api/outage/<session_id>/readings")
    def outage_reading(session_id):
        def run():
            payload = _json_body()
            for field in ("pdu_index", "sample_second", "state"):
                if field not in payload:
                    raise OutageError(f"缺少字段 {field}")
            reading = add_reading(
                store,
                session_id,
                payload["pdu_index"],
                payload["sample_second"],
                payload["state"],
            )
            return {"reading": reading, **get_state(store, session_id)}

        return _outage_response(run)

    @app.post("/api/outage/<session_id>/wiring")
    def outage_wiring(session_id):
        def run():
            payload = _json_body()
            if "cord_index" not in payload:
                raise OutageError("缺少字段 cord_index")
            if "pdu_index" not in payload:
                raise OutageError("缺少字段 pdu_index")
            change = change_wiring(
                store, session_id, payload["cord_index"], payload["pdu_index"]
            )
            return {"change": change, **get_state(store, session_id)}

        return _outage_response(run)

    @app.get("/api/outage/<session_id>/samples/<int:second>")
    def outage_sample(session_id, second):
        return _outage_response(
            lambda: {"detail": get_sample_detail(store, session_id, second)}
        )

    return app


app = create_app()
