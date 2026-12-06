# PDU 停电检修换线演练台

机柜中一台 PDU 计划停电检修，值班员用本页面规划并演练电源线迁移：在
**不断供、不过载、不超插座、双线始终异 PDU、完工恢复双路** 的约束下，
把选中的待检修 PDU 腾空，并支持逐步演练与插接失败后续排。

另附 **断供告警回放页**（`/outage`）：检修期间按采样秒补录 PDU 来电/失电
读数、随时改线，服务端按采样时的接线判定每台服务器是否失电，给出断供告警
起止与待补报/缺测段，供值班员事后核对“哪些服务器失过电、断了多久”。

## 功能

- 最多 4 台 PDU、4 台服务器；可配置每台 PDU 的额定功率、插座数与已停用插座。
- 服务器支持单线（承担全功率）或双线（两根线平摊功率，必须接不同 PDU）。
- 单选待腾空（停电检修）的 PDU。
- 两种排程目标：
  - **换线次数最少**（BFS）；
  - **峰值负载率最低**（Dijkstra，峰值相同取换线更少）。
- 每一步展示动作（拔线/换线/插接）、每台 PDU 的负载、负载率与插座占用，
  并给出拔线后的悬空中间态快照。
- 逐步演练：
  - 拔线 → 模拟插接成功 / 模拟插接失败；
  - 插接失败会停用该插座，从**现场实接状态**（含真实插座编号）重新搜索；
  - 若无安全方案则停在当前接线，禁止继续操作。
- 安全规则（拔线到接回之间同样生效）：
  - 双线服务器至少一根线在线；单线服务器只允许带电直接换线，不允许悬空；
  - 一台服务器的两根线不能落在同一台 PDU；
  - 任一台 PDU 负载不超过额定功率、在用插座不超过物理插座数；
  - 完工时待检修 PDU 无任何电源线，每台双线服务器恢复双路供电。

## 断供告警回放页（`/outage`）

规则：

- 开播时沿用配置表中的服务器接线作为回放起点，**每台服务器至少接入一路**；
- 网页可推进模拟时钟（单次 1~1000 秒），补录标有采样秒的 PDU 来电（`on`）
  或失电（`off`）读数；**每台 PDU 每个采样秒只收一条**，重复提交返回 409；
- 回放中改线立即提交、**从模拟时钟的下一秒起生效**，采样秒按当时接线判定，
  不会追溯改写历史；
- 服务端判定某服务器在采样秒 s 的状态：
  - 任一接入路报来电 → **有电**；
  - 所有接入路都报失电 → **确认断供**；
  - 仍有接入路缺报 → 未过补报截止为**待补报**，过了截止为**缺测**；
- 值班员开播时设置补报时限 D：采样秒 s 的截止为 s + D。截止前证据齐全可
  **提前给结论**；时钟越过截止仍无法判定记缺测。**逾期读数只留痕，不参与
  判定、不改变已有结论**；
- 页面标出断供告警起止采样秒：**连续断供合并为一条告警**；待补报和缺测用不同
  颜色区分；任何非断供秒都会切开告警，**缺测会把前后两段断供分成两条告警**；
- 点选任一采样秒可核对当时的接线（含该接线自哪秒生效）、各路读数（按时/逾期、
  是否参与判定）与缺报。

回放会话用 SQLite 持久化（默认 `/tmp/pdu_supply_outage.sqlite3`，可用环境变量
`OUTAGE_DB` 指定），gunicorn 多 worker 共享同一份会话；未纳入 Docker 卷，容器
重建后历史回放会丢失。

## 目录结构

```
app/
  __init__.py        # Flask 应用与规划/断供回放路由
  planner.py         # 规划引擎：校验、BFS/Dijkstra 搜索、插座实体化
  outage.py          # 断供回放：SQLite 会话存储、采样判定、告警合并
  wsgi.py            # gunicorn / 本地启动入口
  templates/index.html   # 换线演练单页
  templates/outage.html  # 断供告警回放单页
tests/
  test_planner.py    # 规划引擎自测（13 个用例）
  test_api.py        # 规划接口自测（7 个用例）
  test_outage.py     # 断供判定引擎自测（9 个用例）
  test_outage_api.py # 断供接口自测（4 个用例）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 换线演练： http://localhost:8000
# 断供告警： http://localhost:8000/outage
```

健康检查：`GET http://localhost:8000/api/health` → `{"status":"ok"}`。

## 本地开发运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv
.venv/bin/python get-pip.py            # 若 venv 内没有 pip
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m flask --app app.wsgi run --port 8000
# 或：.venv/bin/gunicorn --bind 0.0.0.0:8000 app.wsgi:app
```

## 自测

```bash
.venv/bin/python -I tests/test_planner.py
.venv/bin/python -I tests/test_api.py
.venv/bin/python -I tests/test_outage.py
.venv/bin/python -I tests/test_outage_api.py
```

## HTTP 接口

### `POST /api/plan`
请求体：
```json
{
  "objective": "moves",
  "target_pdu": 0,
  "pdus": [{"name": "A", "rating": 2000, "outlets": 4, "disabled_outlets": []}],
  "servers": [{"name": "S1", "power": 1000, "connections": [0, 1]}]
}
```
`connections` 为每根电源线所接 PDU 的 0 基序号，`null` 表示悬空；双线两个序号不能相同。
响应 `plan.feasible=false` 表示无安全方案（HTTP 仍为 200），并回传当前接线快照；
输入非法返回 HTTP 400 与错误说明。

### `POST /api/replan`
插接失败后续排，额外字段：
- `current_connections`：当前每根线的实接 PDU（或 null）；
- `current_outlets`：实接插座 `{线序号: [PDU序号, 插座编号(1基)]}`；
- `extra_disabled`：本次新增停用插座 `[[PDU序号, 插座编号(1基)], ...]`。

停用插座只禁止新插接，已在线的线允许继续占用该插座（不强制拔线）。

### 断供告警回放接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/outage/start` | 开播，体 `{config, backfill_limit}`，沿用配置接线 |
| GET | `/api/outage/<sid>` | 时钟、接线、读数、告警、待补报/缺测汇总 |
| POST | `/api/outage/<sid>/tick` | 推进时钟，体 `{seconds}`（1~1000） |
| POST | `/api/outage/<sid>/readings` | 补录读数，体 `{pdu_index, sample_second, state:"on"/"off"}` |
| POST | `/api/outage/<sid>/wiring` | 改线，体 `{cord_index, pdu_index|null}`，下一秒生效 |
| GET | `/api/outage/<sid>/samples/<s>` | 核对采样秒 s 的接线、读数与判定 |

错误均为 `{"ok":false,"error":...}`：输入非法 400，重复读数 409，会话不存在 404。

