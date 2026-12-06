# PDU 停电检修换线演练台

机柜中一台 PDU 计划停电检修，值班员用本页面规划并演练电源线迁移：在
**不断供、不过载、不超插座、双线始终异 PDU、完工恢复双路** 的约束下，
把选中的待检修 PDU 腾空，并支持逐步演练与插接失败后续排。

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

## 目录结构

```
app/
  __init__.py        # Flask 应用与 /api/plan、/api/replan、/api/health 路由
  planner.py         # 规划引擎：校验、BFS/Dijkstra 搜索、插座实体化
  wsgi.py            # gunicorn / 本地启动入口
  templates/index.html  # 单页前端（原生 HTML/CSS/JS，无构建依赖）
tests/
  test_planner.py    # 引擎自测（13 个用例）
  test_api.py        # 接口自测（7 个用例）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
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
