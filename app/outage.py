"""断供告警回放的存储与判定引擎。

规则要点（与页面说明一致）：
- 开播时沿用配置表中的服务器接线作为起点，每台服务器至少接入一路；
- 回放中改线从模拟时钟下一秒（clock + 1）起生效，采样秒按当时接线判定；
- PDU 读数带采样秒，每台 PDU 每个采样秒只接受一条；
- 某服务器在采样秒 s：任一接入 PDU 报 on -> 有电；所有接入 PDU 报 off ->
  确认断供；缺报且未过补报截止 -> 待补报，过了截止 -> 缺测；
- 开播时设置的补报时限 D 使采样秒 s 的补报截止为 s + D。截止前证据充分可
  提前定论；时钟越过截止仍无法判定即记缺测。逾期读数只留痕，不参与判定，
  也不改变已有结论；
- 连续断供采样秒合并为一条告警。非断供秒（有电 / 待补报 / 缺测）都会切开
  告警，其中缺测会把前后两段断供明确分成两条。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager

from .planner import ValidationError, normalize_config

READ_ON = "on"              # 来电
READ_OFF = "off"            # 失电

STATUS_ON = "on"            # 有电
STATUS_OUT = "out"          # 确认断供
STATUS_PENDING = "pending"  # 待补报（尚未到补报截止）
STATUS_MISSING = "missing"  # 缺测（已过截止仍无法判定）

MAX_TICK = 1000
MAX_CLOCK = 100_000
MAX_BACKFILL = 3_600


class OutageError(ValueError):
    """断供回放的输入/状态错误，可映射为 HTTP 错误码。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# SQLite 存储
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id             TEXT PRIMARY KEY,
    config_json    TEXT NOT NULL,
    backfill_limit INTEGER NOT NULL,
    clock          INTEGER NOT NULL,
    start_second   INTEGER NOT NULL,
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS wiring_changes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id       TEXT NOT NULL,
    cord_index       INTEGER NOT NULL,
    pdu_index        INTEGER,             -- NULL = 未接入
    effective_from   INTEGER NOT NULL,
    changed_at_clock INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wiring_session
    ON wiring_changes(session_id, effective_from, id);
CREATE TABLE IF NOT EXISTS readings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id         TEXT NOT NULL,
    pdu_index          INTEGER NOT NULL,
    sample_second      INTEGER NOT NULL,
    state              TEXT NOT NULL,
    submitted_at_clock INTEGER NOT NULL,
    on_time            INTEGER NOT NULL,
    created_at         REAL NOT NULL,
    UNIQUE(session_id, pdu_index, sample_second)
);
CREATE INDEX IF NOT EXISTS idx_readings_session
    ON readings(session_id, sample_second, pdu_index);
"""


class OutageStore:
    """断供回放的持久化服务。SQLite 让 gunicorn 多 worker 共享同一份回放。"""

    def __init__(self, path):
        self.path = path
        self._init_lock = threading.Lock()
        self.init_schema()

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def init_schema(self):
        with self._init_lock:
            for attempt in range(8):
                try:
                    conn = self.connect()
                    try:
                        conn.execute("PRAGMA journal_mode = WAL")
                        conn.executescript(_SCHEMA)
                    finally:
                        conn.close()
                    return
                except sqlite3.OperationalError:
                    if attempt == 7:
                        raise
                    time.sleep(0.05 * (attempt + 1))

    @contextmanager
    def _read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            finally:
                conn.close()
            raise
        else:
            conn.close()


# ---------------------------------------------------------------------------
# 配置校验与派生信息
# ---------------------------------------------------------------------------

def _cord_label(server_name, cord_no, total_cords):
    if total_cords == 1:
        return f"{server_name}-单线"
    return f"{server_name}-A路" if cord_no == 0 else f"{server_name}-B路"


def normalize_outage_config(raw):
    """校验配置并生成回放用的公开配置（要求每台服务器至少接入一路）。"""
    if not isinstance(raw, dict):
        raise OutageError("配置必须是 JSON 对象")
    payload = dict(raw)
    # 断供告警不关心待检修 PDU；沿用换线配置时通常带着，缺省为第一台。
    if payload.get("target_pdu") is None:
        payload["target_pdu"] = 0
    try:
        cfg = normalize_config(payload)
    except ValidationError as exc:
        raise OutageError(str(exc)) from exc

    servers_out, cords = [], []
    for srv_idx, srv in enumerate(cfg["servers"]):
        conns = list(srv["connections"])
        if not any(c is not None for c in conns):
            raise OutageError(
                f"服务器 {srv['name']} 一路电源线都未接入；每台服务器至少接入一路"
            )
        servers_out.append(
            {
                "index": srv_idx,
                "name": srv["name"],
                "power": srv["power"],
                "connections": conns,
            }
        )
        for cord_no, pdu_idx in enumerate(conns):
            cords.append(
                {
                    "index": len(cords),
                    "server_index": srv_idx,
                    "cord_no": cord_no,
                    "server_name": srv["name"],
                    "label": _cord_label(srv["name"], cord_no, len(conns)),
                    "baseline_pdu": pdu_idx,
                }
            )

    return {
        "pdus": [
            {"name": p["name"], "rating": p["rating"], "outlets": p["outlets"]}
            for p in cfg["pdus"]
        ],
        "servers": servers_out,
        "cords": cords,
        "baseline_wiring": [c["baseline_pdu"] for c in cords],
    }


def _session_config(row):
    return json.loads(row["config_json"])


def _load_session(conn, session_id):
    row = conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise OutageError("回放会话不存在（可能尚未开播或已被清理）", 404)
    return row


def _load_changes(conn, session_id):
    return conn.execute(
        "SELECT * FROM wiring_changes WHERE session_id = ? "
        "ORDER BY effective_from, id",
        (session_id,),
    ).fetchall()


def _load_readings(conn, session_id):
    return conn.execute(
        "SELECT * FROM readings WHERE session_id = ? "
        "ORDER BY sample_second, pdu_index",
        (session_id,),
    ).fetchall()


def _wiring_at(cfg, changes, second):
    wiring = list(cfg["baseline_wiring"])
    for ch in changes:
        if ch["effective_from"] <= second:
            wiring[ch["cord_index"]] = ch["pdu_index"]
    return wiring


def _validate_wiring(cfg, wiring):
    """每台服务器至少一路接入；双线不得同 PDU。"""
    for srv in cfg["servers"]:
        idxs = [c["index"] for c in cfg["cords"] if c["server_index"] == srv["index"]]
        online = [wiring[i] for i in idxs if wiring[i] is not None]
        if not online:
            raise OutageError(
                f"服务器 {srv['name']} 改线后一路都不接；每台服务器至少接入一路"
            )
        if len(idxs) == 2 and len(online) == 2 and online[0] == online[1]:
            raise OutageError(
                f"服务器 {srv['name']} 的两根电源线不能接在同一台 PDU"
            )


def _connected_pdus(cfg, wiring, server_index):
    return [
        wiring[c["index"]]
        for c in cfg["cords"]
        if c["server_index"] == server_index and wiring[c["index"]] is not None
    ]


def _judge_status(connected_pdus, on_time_readings, expired):
    """任一接入路报来电 -> 有电；所有接入路报失电 -> 断供；否则待补报/缺测。"""
    if not connected_pdus:
        return STATUS_MISSING if expired else STATUS_PENDING
    readings = [on_time_readings.get(p) for p in connected_pdus]
    if any(r == READ_ON for r in readings):
        return STATUS_ON
    if all(r == READ_OFF for r in readings):
        return STATUS_OUT
    return STATUS_MISSING if expired else STATUS_PENDING


def _status_runs(statuses, wanted):
    runs, start = [], None
    for sec, status in enumerate(statuses):
        if status in wanted:
            if start is None:
                start = sec
        elif start is not None:
            runs.append((start, sec - 1))
            start = None
    if start is not None:
        runs.append((start, len(statuses) - 1))
    return runs


def _normalize_reading_state(state):
    if state in (READ_ON, READ_OFF):
        return state
    aliases = {
        "power": READ_ON, "powered": READ_ON, "live": READ_ON, "up": READ_ON,
        "on": READ_ON, "来电": READ_ON, "有电": READ_ON,
        "lost": READ_OFF, "out": READ_OFF, "outage": READ_OFF, "down": READ_OFF,
        "off": READ_OFF, "失电": READ_OFF, "断电": READ_OFF,
    }
    if isinstance(state, str) and state.strip().lower() in aliases:
        return aliases[state.strip().lower()]
    raise OutageError("读数状态必须是 on（来电）或 off（失电）")


def _int_field(value, name):
    if isinstance(value, bool):
        raise OutageError(f"{name} 必须是整数")
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, int):
        raise OutageError(f"{name} 必须是整数")
    return value


# ---------------------------------------------------------------------------
# 开播、推进时钟、读数、改线
# ---------------------------------------------------------------------------

def start_session(store, raw_config, backfill_limit):
    limit = _int_field(backfill_limit, "补报时限")
    if not 0 <= limit <= MAX_BACKFILL:
        raise OutageError(f"补报时限必须在 0~{MAX_BACKFILL} 秒之间")

    cfg = normalize_outage_config(raw_config)
    sid = uuid.uuid4().hex
    with store._write() as conn:
        conn.execute(
            "INSERT INTO sessions "
            "(id, config_json, backfill_limit, clock, start_second, created_at) "
            "VALUES (?, ?, ?, 0, 0, ?)",
            (sid, json.dumps(cfg, ensure_ascii=False), limit, time.time()),
        )
    return sid


def tick(store, session_id, seconds=1):
    step = _int_field(seconds, "推进秒数")
    if not 1 <= step <= MAX_TICK:
        raise OutageError(f"单次推进秒数必须在 1~{MAX_TICK} 之间")
    with store._write() as conn:
        row = _load_session(conn, session_id)
        new_clock = row["clock"] + step
        if new_clock > MAX_CLOCK:
            raise OutageError(f"模拟时钟不能超过 {MAX_CLOCK} 秒")
        conn.execute("UPDATE sessions SET clock = ? WHERE id = ?",
                     (new_clock, session_id))


def add_reading(store, session_id, pdu_index, sample_second, state):
    pdu_index = _int_field(pdu_index, "PDU 序号")
    sample_second = _int_field(sample_second, "采样秒")
    state = _normalize_reading_state(state)
    with store._write() as conn:
        row = _load_session(conn, session_id)
        cfg = _session_config(row)
        if not 0 <= pdu_index < len(cfg["pdus"]):
            raise OutageError("PDU 序号超出范围")
        if not 0 <= sample_second <= row["clock"]:
            raise OutageError(
                f"只能补录 0~{row['clock']} 之间（含当前秒）的采样读数"
            )
        submitted = row["clock"]
        deadline = sample_second + row["backfill_limit"]
        on_time = 1 if submitted <= deadline else 0
        try:
            conn.execute(
                "INSERT INTO readings "
                "(session_id, pdu_index, sample_second, state, "
                " submitted_at_clock, on_time, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, pdu_index, sample_second, state,
                 submitted, on_time, time.time()),
            )
        except sqlite3.IntegrityError as exc:
            raise OutageError(
                f"{cfg['pdus'][pdu_index]['name']} 在采样秒 {sample_second} "
                "已有读数；每台 PDU 每个采样秒只收一条",
                409,
            ) from exc
    return {
        "pdu_index": pdu_index,
        "sample_second": sample_second,
        "state": state,
        "on_time": bool(on_time),
        "deadline_second": deadline,
        "submitted_at_clock": submitted,
    }


def change_wiring(store, session_id, cord_index, pdu_index):
    cord_index = _int_field(cord_index, "线序号")
    if pdu_index is not None:
        pdu_index = _int_field(pdu_index, "目标 PDU 序号")
    with store._write() as conn:
        row = _load_session(conn, session_id)
        cfg = _session_config(row)
        if not 0 <= cord_index < len(cfg["cords"]):
            raise OutageError("线序号超出范围")
        if pdu_index is not None and not 0 <= pdu_index < len(cfg["pdus"]):
            raise OutageError("目标 PDU 序号超出范围")
        effective = row["clock"] + 1
        changes = _load_changes(conn, session_id)
        wiring = _wiring_at(cfg, changes, effective)
        wiring[cord_index] = pdu_index
        _validate_wiring(cfg, wiring)
        conn.execute(
            "INSERT INTO wiring_changes "
            "(session_id, cord_index, pdu_index, effective_from, changed_at_clock) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, cord_index, pdu_index, effective, row["clock"]),
        )
    return {
        "cord_index": cord_index,
        "cord_label": cfg["cords"][cord_index]["label"],
        "pdu_index": pdu_index,
        "effective_from": effective,
        "changed_at_clock": row["clock"],
    }


# ---------------------------------------------------------------------------
# 判定结果
# ---------------------------------------------------------------------------

def get_state(store, session_id):
    with store._read() as conn:
        row = _load_session(conn, session_id)
        cfg = _session_config(row)
        clock, start, limit = row["clock"], row["start_second"], row["backfill_limit"]
        changes = _load_changes(conn, session_id)
        readings = _load_readings(conn, session_id)

        on_time_by_second = {}
        for r in readings:
            if r["on_time"]:
                on_time_by_second.setdefault(r["sample_second"], {})[
                    r["pdu_index"]
                ] = r["state"]

        wiring = list(cfg["baseline_wiring"])
        changes_by_eff = {}
        for ch in changes:
            changes_by_eff.setdefault(ch["effective_from"], []).append(ch)

        samples, per_server_status = [], [[] for _ in cfg["servers"]]
        for sec in range(start, clock + 1):
            for ch in changes_by_eff.get(sec, ()):
                wiring[ch["cord_index"]] = ch["pdu_index"]
            expired = clock > sec + limit
            statuses = []
            for srv_idx in range(len(cfg["servers"])):
                status = _judge_status(
                    _connected_pdus(cfg, wiring, srv_idx),
                    on_time_by_second.get(sec, {}),
                    expired,
                )
                statuses.append(status)
                per_server_status[srv_idx].append(status)
            samples.append({"second": sec, "statuses": statuses})

        all_alarms, alarms_by_server = [], []
        pending_segments, missing_segments = [], []
        summary = []
        for srv_idx, srv in enumerate(cfg["servers"]):
            st = per_server_status[srv_idx]
            out_runs = _status_runs(st, (STATUS_OUT,))
            pending_runs = _status_runs(st, (STATUS_PENDING,))
            missing_runs = _status_runs(st, (STATUS_MISSING,))
            alarms = [
                {
                    "id": f"S{srv_idx}-{start + a}",
                    "server_index": srv_idx,
                    "server": srv["name"],
                    "start": start + a,
                    "end": start + b,
                    "samples": b - a + 1,
                    "open": start + b == clock,
                }
                for a, b in out_runs
            ]
            all_alarms.extend(alarms)
            alarms_by_server.append(
                {"server_index": srv_idx, "server": srv["name"], "alarms": alarms}
            )
            for kind, runs, rows in (
                ("pending", pending_runs, pending_segments),
                ("missing", missing_runs, missing_segments),
            ):
                for a, b in runs:
                    rows.append(
                        {
                            "kind": kind,
                            "server_index": srv_idx,
                            "server": srv["name"],
                            "start": start + a,
                            "end": start + b,
                            "samples": b - a + 1,
                            "deadline": start + a + limit,
                        }
                    )
            summary.append(
                {
                    "server_index": srv_idx,
                    "server": srv["name"],
                    "on": st.count(STATUS_ON),
                    "out": st.count(STATUS_OUT),
                    "pending": st.count(STATUS_PENDING),
                    "missing": st.count(STATUS_MISSING),
                    "alarm_count": len(out_runs),
                    # 供页面横向条形图直接使用
                    "samples": [
                        {"second": start + i, "status": s}
                        for i, s in enumerate(st)
                    ],
                }
            )

        current_wiring = []
        wiring_now = _wiring_at(cfg, changes, clock)
        for c in cfg["cords"]:
            pdu_idx = wiring_now[c["index"]]
            current_wiring.append(
                {
                    "cord_index": c["index"],
                    "label": c["label"],
                    "server_index": c["server_index"],
                    "pdu_index": pdu_idx,
                    "pdu_name": None if pdu_idx is None
                    else cfg["pdus"][pdu_idx]["name"],
                }
            )
        wiring_changes = [
            {
                "cord_index": ch["cord_index"],
                "label": cfg["cords"][ch["cord_index"]]["label"],
                "pdu_index": ch["pdu_index"],
                "pdu_name": None if ch["pdu_index"] is None
                else cfg["pdus"][ch["pdu_index"]]["name"],
                "effective_from": ch["effective_from"],
                "changed_at_clock": ch["changed_at_clock"],
                "active": ch["effective_from"] <= clock,
            }
            for ch in changes
        ]
        readings_out = [
            {
                "pdu_index": r["pdu_index"],
                "pdu_name": cfg["pdus"][r["pdu_index"]]["name"],
                "sample_second": r["sample_second"],
                "state": r["state"],
                "on_time": bool(r["on_time"]),
                "submitted_at_clock": r["submitted_at_clock"],
            }
            for r in readings
        ]

    return {
        "session_id": session_id,
        "clock": clock,
        "start_second": start,
        "backfill_limit": limit,
        "pdus": cfg["pdus"],
        "servers": [dict(s) for s in cfg["servers"]],
        "cords": cfg["cords"],
        "current_wiring": current_wiring,
        "wiring_changes": wiring_changes,
        "readings": readings_out,
        "samples": samples,
        "alarms": all_alarms,
        "alarms_by_server": alarms_by_server,
        "pending_segments": pending_segments,
        "missing_segments": missing_segments,
        "summary": summary,
    }


def get_sample_detail(store, session_id, second):
    second = _int_field(second, "采样秒")
    with store._read() as conn:
        row = _load_session(conn, session_id)
        cfg = _session_config(row)
        clock, start, limit = row["clock"], row["start_second"], row["backfill_limit"]
        if not start <= second <= clock:
            raise OutageError(f"只能核对 {start}~{clock} 之间的采样秒")
        changes = _load_changes(conn, session_id)
        readings = _load_readings(conn, session_id)
        wiring = _wiring_at(cfg, changes, second)
        expired = clock > second + limit

        readings_at = {
            r["pdu_index"]: r for r in readings if r["sample_second"] == second
        }
        on_time_readings = {
            pdu: r["state"] for pdu, r in readings_at.items() if r["on_time"]
        }
        since = {}
        for ch in changes:
            if ch["effective_from"] <= second:
                since[ch["cord_index"]] = ch["effective_from"]

        servers_out = []
        for srv_idx, srv in enumerate(cfg["servers"]):
            connected = _connected_pdus(cfg, wiring, srv_idx)
            status = _judge_status(connected, on_time_readings, expired)
            cords_out, missing_names = [], []
            for c in cfg["cords"]:
                if c["server_index"] != srv_idx:
                    continue
                pdu_idx = wiring[c["index"]]
                reading = readings_at.get(pdu_idx) if pdu_idx is not None else None
                if pdu_idx is not None:
                    if pdu_idx not in readings_at:
                        missing_names.append(cfg["pdus"][pdu_idx]["name"])
                    elif not readings_at[pdu_idx]["on_time"]:
                        missing_names.append(f"{cfg['pdus'][pdu_idx]['name']}(逾期读数)")
                cords_out.append(
                    {
                        "cord_index": c["index"],
                        "label": c["label"],
                        "pdu_index": pdu_idx,
                        "pdu_name": None if pdu_idx is None
                        else cfg["pdus"][pdu_idx]["name"],
                        "since": since.get(c["index"], start),
                        "reading": None if reading is None else reading["state"],
                        "on_time": None if reading is None else bool(reading["on_time"]),
                        "submitted_at_clock": None if reading is None
                        else reading["submitted_at_clock"],
                        "connected": pdu_idx is not None,
                    }
                )
            if status == STATUS_ON:
                witness = [
                    cfg["pdus"][p]["name"] for p in connected
                    if on_time_readings.get(p) == READ_ON
                ]
                reason = "任一路报来电即为有电：" + "、".join(witness)
            elif status == STATUS_OUT:
                reason = "所有接入路均报失电，确认断供"
            elif status == STATUS_MISSING:
                reason = "补报期限已过仍无法判定；缺报：" + (
                    "、".join(missing_names) or "无"
                )
            else:
                reason = (
                    f"待补报：补报截止采样秒 {second + limit}；仍缺 "
                    + ("、".join(missing_names) or "读数")
                )
            servers_out.append(
                {
                    "server_index": srv_idx,
                    "server": srv["name"],
                    "status": status,
                    "reason": reason,
                    "connected": bool(connected),
                    "missing_pdus": missing_names,
                    "cords": cords_out,
                }
            )

        readings_out = [
            {
                "pdu_index": pdu_idx,
                "pdu_name": cfg["pdus"][pdu_idx]["name"],
                "state": r["state"],
                "on_time": bool(r["on_time"]),
                "submitted_at_clock": r["submitted_at_clock"],
                "used": pdu_idx in on_time_readings,
            }
            for pdu_idx, r in sorted(readings_at.items())
        ]

    return {
        "session_id": session_id,
        "second": second,
        "clock": clock,
        "backfill_limit": limit,
        "deadline_second": second + limit,
        "expired": expired,
        "wiring": [
            {
                "cord_index": c["index"],
                "label": c["label"],
                "server_index": c["server_index"],
                "pdu_index": wiring[c["index"]],
                "pdu_name": None if wiring[c["index"]] is None
                else cfg["pdus"][wiring[c["index"]]]["name"],
                "since": since.get(c["index"], start),
            }
            for c in cfg["cords"]
        ],
        "servers": servers_out,
        "readings": readings_out,
    }


def default_db_path():
    return os.environ.get(
        "OUTAGE_DB",
        os.path.join(tempfile.gettempdir(), "pdu_supply_outage.sqlite3"),
    )
