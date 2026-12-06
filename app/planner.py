"""PDU 换线演练规划引擎。

领域约定
--------
- 最多 4 台 PDU、4 台服务器；每台服务器有 1~2 根电源线。
- 双线服务器：两根线必须接在不同 PDU 上，每根线承担一半功率。
- 单线服务器：唯一一根线承担全功率。
- 任何时刻：
  * 双线服务器至少有一根线在线（不能断供）；
  * 一台服务器的两根线不能落在同一台 PDU 上；
  * 每台 PDU 的负载不超过额定功率；
  * 每台 PDU 的在用插座数不超过（可用插座数 - 已停用插座数）。
- 一次“换线”= 拔一根线再插到另一台 PDU 的空闲插座（两步算一次换线）。
- 目标：把选中的待检修 PDU 腾空，其余每台双线服务器最终恢复双路供电。

规划层只跟踪“每根线接在哪台 PDU”（None 表示拔下悬空），
插座实体化由 :func:`materialize_plan` 完成；停用插座参与插座容量校验。
"""

from __future__ import annotations

from collections import deque
from fractions import Fraction
from heapq import heappop, heappush
from itertools import count

MAX_PDU = 4
MAX_SERVER = 4
# 搜索扩展上限，防止极端输入下无界搜索。
MAX_EXPANDED = 1_000_000


class ValidationError(ValueError):
    """输入配置或当前接线不合法。"""


# ---------------------------------------------------------------------------
# 配置规范化与校验
# ---------------------------------------------------------------------------

def _int(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} 必须是数字")
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"{name} 必须是整数")
    return int(value)


def normalize_config(config):
    """校验并规范化前端/调用方提交的配置，返回内部使用的纯字典。"""
    if not isinstance(config, dict):
        raise ValidationError("配置必须是 JSON 对象")

    raw_pdus = config.get("pdus")
    raw_servers = config.get("servers")
    if not isinstance(raw_pdus, list) or not isinstance(raw_servers, list):
        raise ValidationError("pdus 与 servers 必须是数组")
    if not 1 <= len(raw_pdus) <= MAX_PDU:
        raise ValidationError(f"PDU 数量必须在 1~{MAX_PDU} 之间")
    if not 1 <= len(raw_servers) <= MAX_SERVER:
        raise ValidationError(f"服务器数量必须在 1~{MAX_SERVER} 之间")

    pdus = []
    for i, p in enumerate(raw_pdus):
        if not isinstance(p, dict):
            raise ValidationError(f"PDU {i + 1} 配置格式错误")
        rating = _int(p.get("rating"), f"PDU {i + 1} 额定功率")
        outlets = _int(p.get("outlets"), f"PDU {i + 1} 插座数")
        if rating <= 0:
            raise ValidationError(f"PDU {i + 1} 额定功率必须为正数")
        if outlets <= 0:
            raise ValidationError(f"PDU {i + 1} 插座数必须为正数")
        disabled = p.get("disabled_outlets", []) or []
        if not isinstance(disabled, list):
            raise ValidationError(f"PDU {i + 1} 停用插座格式错误")
        disabled_set = set()
        for o in disabled:
            n = _int(o, f"PDU {i + 1} 停用插座编号")
            if not 1 <= n <= outlets:
                raise ValidationError(
                    f"PDU {i + 1} 停用插座编号 {n} 超出范围 1~{outlets}"
                )
            disabled_set.add(n - 1)  # 内部统一 0 基
        if len(disabled_set) >= outlets:
            raise ValidationError(f"PDU {i + 1} 的插座已全部停用，无法使用")
        pdus.append(
            {
                "name": str(p.get("name") or f"PDU{i + 1}"),
                "rating": rating,
                "outlets": outlets,
                "disabled_outlets": sorted(disabled_set),
            }
        )

    target = config.get("target_pdu")
    target_idx = _int(target, "待腾空 PDU 序号")
    if not 0 <= target_idx < len(pdus):
        raise ValidationError("待腾空 PDU 序号超出范围")

    servers = []
    cords = []  # (server_idx, cord_idx, power_share)
    for i, s in enumerate(raw_servers):
        if not isinstance(s, dict):
            raise ValidationError(f"服务器 {i + 1} 配置格式错误")
        power = _int(s.get("power"), f"服务器 {i + 1} 功率")
        if power <= 0:
            raise ValidationError(f"服务器 {i + 1} 功率必须为正数")
        conns = s.get("connections")
        if not isinstance(conns, list) or not 1 <= len(conns) <= 2:
            raise ValidationError(f"服务器 {i + 1} 电源线数量必须为 1 或 2")
        norm_conns = []
        for j, c in enumerate(conns):
            if c is None:
                norm_conns.append(None)
                cords.append((i, j, power))
                continue
            pdu_idx = _int(c, f"服务器 {i + 1} 电源线 {j + 1} 所接 PDU")
            if not 0 <= pdu_idx < len(pdus):
                raise ValidationError(
                    f"服务器 {i + 1} 电源线 {j + 1} 的 PDU 序号超出范围"
                )
            norm_conns.append(pdu_idx)
            share = power if len(conns) == 1 else Fraction(power, 2)
            cords.append((i, j, share))
        if len(norm_conns) == 2 and norm_conns[0] is not None and norm_conns[0] == norm_conns[1]:
            raise ValidationError(f"服务器 {i + 1} 的两根电源线不能接在同一台 PDU 上")
        servers.append(
            {
                "name": str(s.get("name") or f"服务器{i + 1}"),
                "power": power,
                "connections": norm_conns,
            }
        )

    return {"pdus": pdus, "servers": servers, "cords": cords, "target_pdu": target_idx}


def build_state(cfg, connections=None):
    """根据规范化配置构造状态元组（每根线的 PDU 序号或 None）。"""
    if connections is None:
        return tuple(
            None if c is None else c
            for s in cfg["servers"]
            for c in s["connections"]
        )
    state = []
    for c in connections:
        state.append(None if c is None else _int(c, "当前接线"))
    if len(state) != len(cfg["cords"]):
        raise ValidationError("当前接线与电源线数量不一致")
    return tuple(state)


# ---------------------------------------------------------------------------
# 安全校验与负载
# ---------------------------------------------------------------------------

def pdu_loads(cfg, state):
    """返回每台 PDU 的负载（Fraction 列表，单位 W）。"""
    loads = [Fraction(0) for _ in cfg["pdus"]]
    for (srv_idx, _, share), pdu_idx in zip(cfg["cords"], state):
        if pdu_idx is not None:
            loads[pdu_idx] += share
    return loads


def state_safety(cfg, state):
    """校验一个状态是否安全，返回 (是否安全, 原因说明)。"""
    server_cords = {}
    for cord_idx, (srv_idx, _, _) in enumerate(cfg["cords"]):
        server_cords.setdefault(srv_idx, []).append(cord_idx)

    for srv_idx, idxs in server_cords.items():
        online = [state[i] for i in idxs if state[i] is not None]
        if not online:
            return False, f"服务器 {cfg['servers'][srv_idx]['name']} 双线均已断开，供电中断"
        if len(idxs) == 2 and len(online) == 2 and online[0] == online[1]:
            return False, (
                f"服务器 {cfg['servers'][srv_idx]['name']} 的两根线接在同一台 PDU 上"
            )

    loads = pdu_loads(cfg, state)
    for pdu_idx, load in enumerate(loads):
        pdu = cfg["pdus"][pdu_idx]
        if load > pdu["rating"]:
            return False, (
                f"{pdu['name']} 负载 {_num(load)}W 超过额定 {pdu['rating']}W"
            )

    for pdu_idx, pdu in enumerate(cfg["pdus"]):
        used = sum(1 for p in state if p == pdu_idx)
        # 物理占用数不得超过插座总数；停用插座允许被历史接线继续占用（演练中
        # 插接失败只停用“空闲”插座，已在线的线不会被强行拔出）。
        if used > pdu["outlets"]:
            return False, f"{pdu['name']} 在用插座 {used} 超过插座总数 {pdu['outlets']}"

    return True, ""


def path_peak(cfg, states):
    """一条状态序列中的最高负载率（含起始状态），返回 Fraction。"""
    peak = Fraction(0)
    for st in states:
        loads = pdu_loads(cfg, st)
        for pdu_idx, pdu in enumerate(cfg["pdus"]):
            rate = loads[pdu_idx] / pdu["rating"]
            if rate > peak:
                peak = rate
    return peak


def _num(value):
    """Fraction/数字转可 JSON 序列化的数字（整数保持 int，其余保留 4 位小数 float）。"""
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return value.numerator
        return round(float(value), 4)
    return value


# ---------------------------------------------------------------------------
# 状态空间搜索
#
# 性能要点：
# - 负载统一放大 2 倍用整数表示（单线全功率 2P、双线每路 P），全程无 Fraction 运算；
# - 兄弟线索引、双倍功率、容量/功率上限均预计算；
# - 后继生成采用“原地改、校验、回退”，只对受影响 PDU 做增量校验，
#   峰值率也只在受影响 PDU 上重算。
# ---------------------------------------------------------------------------

def _build_ctx(cfg):
    n_pdu = len(cfg["pdus"])
    sibling = [-1] * len(cfg["cords"])
    weight2 = [0] * len(cfg["cords"])  # 双倍负载贡献
    groups = {}  # srv_idx -> [cord_idx, ...]
    for i, (srv_idx, _, share) in enumerate(cfg["cords"]):
        groups.setdefault(srv_idx, []).append(i)
        weight2[i] = int(share * 2)
    for idxs in groups.values():
        if len(idxs) == 2:
            sibling[idxs[0]] = idxs[1]
            sibling[idxs[1]] = idxs[0]
    return {
        "n_pdu": n_pdu,
        "target": cfg["target_pdu"],
        "sibling": sibling,
        "weight2": weight2,
        "limit2": [2 * p["rating"] for p in cfg["pdus"]],
        # 可分配上限 = 插座总数；停用插座已不可再分配（free_outlet 会跳过），
        # 历史占用停用插座的线仍计入物理占用。
        "capacity": [p["outlets"] for p in cfg["pdus"]],
        "groups": list(groups.values()),
        "ratings": [p["rating"] for p in cfg["pdus"]],
    }


def _state_arrays(ctx, state):
    """从状态元组计算双倍负载与插座占用（整数列表）。"""
    loads2 = [0] * ctx["n_pdu"]
    counts = [0] * ctx["n_pdu"]
    for cord_idx, pdu_idx in enumerate(state):
        if pdu_idx is not None:
            loads2[pdu_idx] += ctx["weight2"][cord_idx]
            counts[pdu_idx] += 1
    return loads2, counts


def _state_peak(ctx, loads2):
    """当前状态的峰值负载率（Fraction，仅用于 Dijkstra 排序与结果输出）。"""
    peak = Fraction(0)
    for i, load2 in enumerate(loads2):
        rate = Fraction(load2, 2 * ctx["ratings"][i])
        if rate > peak:
            peak = rate
    return peak


def _goal_reached_ctx(ctx, state):
    target = ctx["target"]
    for pdu_idx in state:
        if pdu_idx == target:
            return False
    for idxs in ctx["groups"]:
        if len(idxs) == 2:
            a, b = state[idxs[0]], state[idxs[1]]
            if a is None or b is None or a == b:
                return False
        elif state[idxs[0]] is None:
            return False
    return True


def _iter_neighbors(ctx, state, loads2, counts):
    """增量生成合法后继：(新状态, 动作, 新负载数组, 新计数数组, 受影响 PDU 的峰值率元组)。"""
    work = list(state)
    n_pdu = ctx["n_pdu"]
    for cord_idx, current in enumerate(state):
        sib_idx = ctx["sibling"][cord_idx]
        sibling_pdu = state[sib_idx] if sib_idx >= 0 else -1
        w = ctx["weight2"][cord_idx]

        if current is not None:
            # 双线服务器：另一根必须在线才允许拔/换；单线服务器：
            # 不允许悬空（unplug 会断供），但允许带电直接换线到别的 PDU。
            if sib_idx >= 0 and sibling_pdu is None:
                continue
            nxt_loads = loads2.copy()
            nxt_counts = counts.copy()
            nxt_loads[current] -= w
            nxt_counts[current] -= 1

            if sib_idx >= 0:
                # 双线：先产出“单纯拔线（悬空）”动作
                work[cord_idx] = None
                yield (
                    tuple(work),
                    ("unplug", cord_idx, current),
                    nxt_loads,
                    nxt_counts,
                    (),
                )
            # —— 换线到另一台 PDU ——
            for dest in range(n_pdu):
                if dest == current or dest == sibling_pdu:
                    continue
                if nxt_loads[dest] + w > ctx["limit2"][dest]:
                    continue
                if nxt_counts[dest] + 1 > ctx["capacity"][dest]:
                    continue
                mv_loads = nxt_loads.copy()
                mv_counts = nxt_counts.copy()
                mv_loads[dest] += w
                mv_counts[dest] += 1
                work[cord_idx] = dest
                yield (
                    tuple(work),
                    ("move", cord_idx, current, dest),
                    mv_loads,
                    mv_counts,
                    (Fraction(mv_loads[dest], 2 * ctx["ratings"][dest]),),
                )
            work[cord_idx] = current
        else:
            # —— 悬空线重新插接 ——
            for dest in range(n_pdu):
                if dest == sibling_pdu:
                    continue  # 双路不能同 PDU
                if loads2[dest] + w > ctx["limit2"][dest]:
                    continue
                if counts[dest] + 1 > ctx["capacity"][dest]:
                    continue
                nxt_loads = loads2.copy()
                nxt_counts = counts.copy()
                nxt_loads[dest] += w
                nxt_counts[dest] += 1
                work[cord_idx] = dest
                yield (
                    tuple(work),
                    ("plug", cord_idx, dest),
                    nxt_loads,
                    nxt_counts,
                    (Fraction(nxt_loads[dest], 2 * ctx["ratings"][dest]),),
                )
            work[cord_idx] = None


def _reconstruct(prev, goal, start):
    states = [goal]
    actions = []
    cur = goal
    while cur != start:
        prev_state, action = prev[cur]
        actions.append(action)
        states.append(prev_state)
        cur = prev_state
    states.reverse()
    actions.reverse()
    return states, actions


def search_min_moves(cfg, start):
    """BFS：换线次数最少（一次 move 计 1 次，单独 unplug/plug 各计 1 次）。"""
    ctx = _build_ctx(cfg)
    if _goal_reached_ctx(ctx, start):
        return [start], [], 0
    prev = {start: None}
    queue = deque([start])
    expanded = 0
    while queue:
        cur = queue.popleft()
        expanded += 1
        if expanded > MAX_EXPANDED:
            raise ValidationError("搜索空间过大，已终止（可减少设备数量或插座约束后重试）")
        loads2, counts = _state_arrays(ctx, cur)
        for nxt, action, _, _, _ in _iter_neighbors(ctx, cur, loads2, counts):
            if nxt in prev:
                continue
            prev[nxt] = (cur, action)
            if _goal_reached_ctx(ctx, nxt):
                states, actions = _reconstruct(prev, nxt, start)
                return states, actions, expanded
            queue.append(nxt)
    return None, None, expanded


def search_min_peak(cfg, start):
    """Dijkstra：路径峰值负载率最低，峰值相同则换线次数更少。"""
    ctx = _build_ctx(cfg)
    counter = count()
    start_loads, _ = _state_arrays(ctx, start)
    start_peak = _state_peak(ctx, start_loads)
    # 节点代价：(峰值率, 换线次数)
    best = {start: (start_peak, 0)}
    prev = {start: None}
    heap = [(start_peak, 0, next(counter), start)]
    expanded = 0
    goal = None
    while heap:
        peak_so_far, moves_so_far, _, cur = heappop(heap)
        if best.get(cur) != (peak_so_far, moves_so_far):
            continue
        if _goal_reached_ctx(ctx, cur):
            goal = cur
            break
        expanded += 1
        if expanded > MAX_EXPANDED:
            raise ValidationError("搜索空间过大，已终止（可减少设备数量或插座约束后重试）")
        loads2, counts = _state_arrays(ctx, cur)
        for nxt, action, _, _, peak_deltas in _iter_neighbors(ctx, cur, loads2, counts):
            new_peak = peak_so_far
            for rate in peak_deltas:
                if rate > new_peak:
                    new_peak = rate
            new_moves = moves_so_far + 1
            cand = (new_peak, new_moves)
            if nxt not in best or cand < best[nxt]:
                best[nxt] = cand
                prev[nxt] = (cur, action)
                heappush(heap, (new_peak, new_moves, next(counter), nxt))
    if goal is None:
        return None, None, expanded
    states, actions = _reconstruct(prev, goal, start)
    return states, actions, expanded


# ---------------------------------------------------------------------------
# 方案实体化（把 PDU 级状态映射到具体插座编号）
# ---------------------------------------------------------------------------

def _cord_label(cfg, cord_idx):
    srv_idx, cord_no, _ = cfg["cords"][cord_idx]
    srv = cfg["servers"][srv_idx]
    n_cords = sum(1 for c in cfg["cords"] if c[0] == srv_idx)
    tag = "单线" if n_cords == 1 else ("A路" if cord_no == 0 else "B路")
    return f"{srv['name']}-{tag}"


def materialize_plan(cfg, start_state, states, actions, seed=None):
    """把搜索结果转成带具体插座编号、逐动作快照的演练步骤。

    返回 dict：初始接线、逐步动作（含拔线中间态）、每步负载、峰值、换线次数。

    seed: 续排时由前端回传的现场实接插座，
          {cord_idx: (pdu_idx, outlet_idx_0based)}，仅允许包含 start 中在线的线。
          提供时起始插座编号沿用现场实物，后续新插接再分配空闲插座。
    """
    pdus = cfg["pdus"]
    # 每台 PDU 的占用情况：set(0 基插座号)；停用插座始终视为不可用。
    occupied = [set() for _ in pdus]
    assignment = [None] * len(cfg["cords"])  # (pdu_idx, outlet_idx) 或 None

    def free_outlet(pdu_idx):
        pdu = pdus[pdu_idx]
        disabled = set(pdu["disabled_outlets"])
        for o in range(pdu["outlets"]):
            if o in disabled or o in occupied[pdu_idx]:
                continue
            return o
        # 续排时可能存在“历史接线占用停用插座”的状态（无 seed 回退路径）：
        # 允许复用一个已停用且未被其它线占用的编号，仅用于还原现场快照。
        for o in sorted(disabled):
            if o not in occupied[pdu_idx]:
                return o
        raise ValidationError(f"{pdu['name']} 没有可用空闲插座（规划结果异常）")

    def snapshot(state):
        loads = pdu_loads(cfg, state)
        return {
            "state": list(state),
            "pdus": [
                {
                    "load": _num(loads[i]),
                    "load_rate": round(float(loads[i] / pdus[i]["rating"]), 4),
                    "used_outlets": sum(1 for p in state if p == i),
                    "capacity": pdus[i]["outlets"] - len(pdus[i]["disabled_outlets"]),
                }
                for i in range(len(pdus))
            ],
            "wiring": [
                {
                    "cord": _cord_label(cfg, idx),
                    "pdu": state[idx],
                    "outlet": (assignment[idx][1] + 1) if assignment[idx] is not None else None,
                }
                for idx in range(len(cfg["cords"]))
            ],
        }

    # 实体化起始接线：优先沿用现场实接插座（续排场景）
    if seed:
        for idx, pdu_idx in enumerate(start_state):
            if idx not in seed:
                continue
            seed_pdu, seed_outlet = seed[idx]
            if pdu_idx is None or seed_pdu != pdu_idx:
                raise ValidationError("实接插座与当前接线不一致（续排数据异常）")
            pdu = pdus[pdu_idx]
            if not 0 <= seed_outlet < pdu["outlets"]:
                raise ValidationError(f"{pdu['name']} 实接插座编号越界")
            # 允许历史接线继续占用“已停用”插座：停用只禁止新插接，不强制拔线。
            if seed_outlet in occupied[pdu_idx]:
                raise ValidationError(f"{pdu['name']} #{seed_outlet + 1} 被重复占用")
            occupied[pdu_idx].add(seed_outlet)
            assignment[idx] = (pdu_idx, seed_outlet)
    for idx, pdu_idx in enumerate(start_state):
        if pdu_idx is not None and assignment[idx] is None:
            o = free_outlet(pdu_idx)
            occupied[pdu_idx].add(o)
            assignment[idx] = (pdu_idx, o)

    initial_snapshot = snapshot(start_state)
    steps = []
    move_count = 0

    for action, before, after in zip(actions, states[:-1], states[1:]):
        kind = action[0]
        cord_idx = action[1]
        label = _cord_label(cfg, cord_idx)
        entry = {
            "cord_index": cord_idx,
            "cord": label,
            "action": kind,
            "before": snapshot(before),
        }
        if kind == "move":
            _, _, src, dst = action
            old_pdu, old_outlet = assignment[cord_idx]
            occupied[src].remove(old_outlet)
            assignment[cord_idx] = None
            # 双线换线存在“拔线悬空”的真实中间态；单线为带电直接换线，无悬空态。
            is_dual = sum(1 for c in cfg["cords"] if c[0] == cfg["cords"][cord_idx][0]) == 2
            if is_dual:
                entry["after_unplug"] = snapshot(
                    tuple(None if i == cord_idx else before[i] for i in range(len(before)))
                )
            new_outlet = free_outlet(dst)
            occupied[dst].add(new_outlet)
            assignment[cord_idx] = (dst, new_outlet)
            entry["description"] = (
                f"将 {label} 从 {pdus[src]['name']} # {old_outlet + 1} "
                f"换到 {pdus[dst]['name']} # {new_outlet + 1}"
            )
            entry["src_pdu"], entry["dst_pdu"] = src, dst
            entry["src_outlet"], entry["dst_outlet"] = old_outlet + 1, new_outlet + 1
            move_count += 1
        elif kind == "unplug":
            _, _, src = action
            old_pdu, old_outlet = assignment[cord_idx]
            occupied[src].remove(old_outlet)
            assignment[cord_idx] = None
            entry["description"] = f"拔下 {label}（{pdus[src]['name']} # {old_outlet + 1}）"
            entry["src_pdu"], entry["src_outlet"] = src, old_outlet + 1
            move_count += 1
        else:  # plug
            _, _, dst = action
            new_outlet = free_outlet(dst)
            occupied[dst].add(new_outlet)
            assignment[cord_idx] = (dst, new_outlet)
            entry["description"] = f"将 {label} 插入 {pdus[dst]['name']} # {new_outlet + 1}"
            entry["dst_pdu"], entry["dst_outlet"] = dst, new_outlet + 1
            move_count += 1
        entry["after"] = snapshot(after)
        steps.append(entry)

    peak_rate = path_peak(cfg, states)
    return {
        "initial": initial_snapshot,
        "steps": steps,
        "final": snapshot(states[-1]),
        "move_count": move_count,
        "peak_rate": round(float(peak_rate), 4),
        "goal_achieved": _goal_reached_ctx(_build_ctx(cfg), states[-1]),
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def build_plan(
    config,
    objective="moves",
    current_connections=None,
    extra_disabled=None,
    current_outlets=None,
):
    """完整规划流程：校验 -> （可选）应用当前状态/新增停用插座 -> 搜索 -> 实体化。

    参数
    ----
    config: 前端提交的完整配置。
    objective: "moves"（换线次数最少）或 "peak"（峰值负载率最低）。
    current_connections: 演练续排时的实际接线（每根线的 PDU 序号或 null）。
    extra_disabled: 本次插接失败新增的停用插座，形如 [[pdu_idx, outlet_no_1based], ...]。
    current_outlets: 续排时的现场实接插座，{cord_idx: [pdu_idx, outlet_no_1based]}。
    """
    if objective not in ("moves", "peak"):
        raise ValidationError("优化目标必须是 moves 或 peak")

    cfg = normalize_config(config)

    if extra_disabled:
        for pdu_idx, outlet_no in extra_disabled:
            p = cfg["pdus"][pdu_idx]
            if not 1 <= outlet_no <= p["outlets"]:
                raise ValidationError(
                    f"停用插座编号 {outlet_no} 超出 {p['name']} 范围"
                )
            p["disabled_outlets"] = sorted(
                set(p["disabled_outlets"]) | {outlet_no - 1}
            )
        # 续排允许某台 PDU 插座被全部停用（容量归零）：
        # 搜索自然无法再往该机放线，最终表现为无安全方案并停在当前接线。

    if current_connections is not None:
        start = build_state(cfg, current_connections)
    else:
        start = build_state(cfg)

    safe, reason = state_safety(cfg, start)
    if not safe:
        raise ValidationError(f"当前接线不安全，无法续排：{reason}")

    seed = None
    if current_outlets:
        if not isinstance(current_outlets, dict):
            raise ValidationError("实接插座 current_outlets 必须是对象")
        seed = {}
        for raw_idx, pair in current_outlets.items():
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                raise ValidationError("实接插座的线序号必须是整数")
            if not 0 <= idx < len(cfg["cords"]) or not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValidationError("实接插座数据格式错误")
            seed[idx] = (_int(pair[0], "实接 PDU 序号"), _int(pair[1], "实接插座编号") - 1)

    if objective == "moves":
        states, actions, expanded = search_min_moves(cfg, start)
    else:
        states, actions, expanded = search_min_peak(cfg, start)

    result = {
        "feasible": states is not None,
        "objective": objective,
        "expanded_states": expanded,
        "target_pdu": cfg["target_pdu"],
        "pdu_names": [p["name"] for p in cfg["pdus"]],
        "server_names": [s["name"] for s in cfg["servers"]],
        "cord_labels": [_cord_label(cfg, i) for i in range(len(cfg["cords"]))],
    }
    if states is None:
        result.update(
            {
                "reason": "在不断供、不过载、不超插座且最终恢复双路的约束下，没有可行换线方案",
                "current_snapshot": materialize_plan(cfg, start, [start], [], seed=seed)[
                    "initial"
                ],
            }
        )
        return result

    result.update(materialize_plan(cfg, start, states, actions, seed=seed))
    return result
