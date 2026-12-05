# 割接演练 API — 实现与实测报告

任务：检修前把最多 8 条同一拓扑下已登记的备份专线迁到同起讫点的新逐跳线路；
给出最少批次与各批峰值占用；整批先预留新路带宽、旧路照占、同线新旧重合链路只
占一份；预留失败整批退回；网管逐条回报切换/撤销/未明；按实际占用重排，排不完
指出受限链路；Docker Compose 启动、`/docs` 演示；并实测“整批预留失败”和
“确认未齐时的重排”。

本报告记录实现位置、算法、复现方式与**真实实测结果**，以及余项。

## 1. 交付物

| 文件 | 状态 | 说明 |
| --- | --- | --- |
| `app/cutover.py` | 新增（约 950 行） | 割接领域核心：输入校验、占用台账、最少批次 DFS、原子预留/回滚、回报状态机、占用驱动重排与受限链路诊断 |
| `app/models.py` | 修改 | 新增 17 个割接相关 Pydantic 模型（创建/回报/重排请求、演练/批次/线路/链路/受限链路/重排记录/启动响应） |
| `app/store.py` | 修改 | 拓扑记录内新增 `drills` 容器与 `create_drill/get_drill/list_drills` |
| `app/main.py` | 修改 | 新增 7 个割接路由（+ `/cutovers` 兼容别名）、响应快照构造、409 结构化错误；应用标题/版本升至 1.1.0 |
| `tests/test_cutover.py` | 新增（19 项） | 核心单元测试 |
| `tests/test_cutover_api.py` | 新增（16 项） | HTTP 端到端测试，含两条必测剧情 |
| `scripts/demo_cutover.py` | 新增（319 行） | 对运行中服务的双场景演示，内置 24 项 CHECK，失败退出码 1 |
| `README.md` | 修改 | 新增“割接演练”完整章节、API 表、运行/测试说明与限制 |
| `.dockerignore` | 新增 | 排除 `.venv/.tools/.uv-cache/.git/__pycache__` 等构建上下文 |
| `.gitignore` | 修改 | 忽略本地 uv 工具与缓存目录 |
| `CUTOVER_REPORT.md` | 新增 | 本报告 |

既有段路由功能与 36 个旧测试保持不变并全部通过。

## 2. 实现要点

### 2.1 API（均在 `/docs` 的 `cutover-drills` 分组）

```
POST /topologies/{tid}/cutover-drills                创建演练并返回最少批次计划
GET  /topologies/{tid}/cutover-drills                 列出演练
GET  /topologies/{tid}/cutover-drills/{did}           完整快照（计划/调度/台账/事件）
POST /topologies/{tid}/cutover-drills/{did}/batches/{n}/start   整批原子预留
POST /topologies/{tid}/cutover-drills/{did}/reports   批量逐条回报
POST /topologies/{tid}/cutover-drills/{did}/lines/{lid}/report 单条回报
POST /topologies/{tid}/cutover-drills/{did}/reschedule         按实际占用重排
```

`POST /topologies/{tid}/cutovers` 与集合端点等价（别名，不在 schema 中重复展示）。

### 2.2 校验

- 1–8 条专线（Pydantic `max_length=8`，第 9 条返回 422）；`max_batch_size`
  1–8；速率/带宽正整数。
- `registration_id` 必须存在于路径拓扑内且不得重复选择；新路径长度 ≥2、首尾节点
  与登记旧路**完全相同**、每跳是拓扑中存在的有向链路、同一 `(u,v)` 有向链路在
  一条新路线中至多出现一次（`A->B` 与 `B->A` 算两条不同链路）。
- `link_bandwidth` 按有向链路给上限；旧路/新路触及的每条链路必须覆盖，重复条目
  与拓扑外链路拒绝。违例为 400/422 并带明细。

### 2.3 占用模型（严格落实题面记账）

专线三态：`pending`（旧路 `O`）、`switching`（结果未明，占用 `O ∪ N`，重合
链路速率只计一次）、`switched`（仅新路 `N`）。

批 `B` 开工时，当前台账为 `occ`（批内线仍在旧路），预留峰值：

```
peak[e] = occ[e] + Σ_{i∈B} r_i · [ e ∈ N_i \ O_i ]
```

即重合链路不产生追加需求（旧份额已覆盖同一速率），只有新路上的新增有向链路
追加。`peak[e] ≤ capacity[e]` 全满足才提交；否则抛 `ReservationFailed`，路由
映射 **409**，响应 `detail` 含 `error=reservation_failed`、`constrained_links`
（link/capacity/occupancy/peak/deficit/相关线）、`peak_occupancy`、
`occupancy_before`。失败路径只写审计事件与批次 `failed` 状态，**线状态与台账
零改动**。

### 2.4 最少批次算法

`app/cutover.py::schedule_pending` 在 ≤8 条的子集空间做记忆化 DFS：状态为
“已确认切换集合 `D`”，枚举剩余线的非空子集 `B`（`|B| ≤ max_batch_size`），
用 2.3 的峰值公式（名义流程：每批确认后才开下一批，已完成线只占新路）判可行；
目标先最小化批次数，平局按各批成员输入序号元组的字典序，结果确定可复现。
不可行时返回贪心最佳前缀 + 卡住点的最小赤字子集诊断与受限链路。重排复用同一
调度器，把“已切换/未明”线的真实台账作为 `fixed_occupancy` 基线。

### 2.5 状态机与审计

- 建演练：生成原始 `plan`（永不被重排覆盖）与初始 `schedule`。
- start 成功 → 批内所有线一起 `switching`，批次 `reserved`，记录峰值/时间/事件；
  路由在 `Store` 锁内完成“检查—提交—快照”。
- 回报 `switch` → `switched`；`cancel` → 回到 `pending`（`last_decision=cancel`）
  待重排；未回报者持续双占。重复相同决策幂等，冲突终态 400；无预留先回报 400。
- `reschedule` → 仅对 `pending` 线重算划分并替换当前 `schedule`，原始计划保留，
  每次重排追加 `reschedules[]` 记录与事件；全 switched → `completed`。

## 3. 实测结果（本环境真实执行）

环境：容器内 Linux，Python 3.11.2（venv），FastAPI 0.165.2 / Pydantic 2.14.4 /
Uvicorn 0.55.0 / pytest 9.2.0 / httpx 0.29.0；网络可用但**沙箱内没有 docker
CLI/daemon 与 `/var/run/docker.sock`**（`command -v docker podman nerdctl` 均无），
故 Compose 启动在本沙箱无法实际执行；已用 Dockerfile 中完全相同的 uvicorn 命令
本地起服务做 HTTP 实测，并校验 `docker-compose.yml` YAML 合法、Dockerfile
`COPY app ./app` 自动包含新模块。

### 3.1 自动化测试

```
$ .venv/bin/python -m pytest -q
....................................................................... [100%]
71 passed, 1 warning in 1.62s
```

构成：原 `test_sr.py` + `test_api.py` 36 项全部回归通过；新增割接核心 19 项、
割接 API 16 项。`python -m compileall app scripts tests` 通过。

### 3.2 活服务 + 一键演示（必测两剧情）

以 `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000` 起服务
（与 Dockerfile CMD 同命令），运行
`python3 scripts/demo_cutover.py http://127.0.0.1:8000`：

```
DEMO EXIT=0
CHECKS: 24 passed, 0 failed, 24 total
```

场景一（4 线 / `max_batch_size=2`，速率 10，9 条有向链路）：计划返回
**2 批**，批 1 峰值 `{A->B:30, A->C:10, A->P:20, B->C:10, B->D:20,
C->D:20, P->D:20}`（最大利用率 0.75），批 2 峰值含 `B->E:10/E->D:10`
（最大 0.6667）；两批逐线确认后演练 `completed`，最终台账仅新路。

场景二（紧容量互换，K=1，速率 20；`A->B/B->D` 容量 20，`A->C/C->D`
容量 40）完整复现题面要求：

1. 建演练返回 2 个单线条批次，批 1 峰值
   `{A->B:20, A->C:40, B->D:20, C->D:40}`。
2. 开工批 1（L1 旧 `A-B-D`→新 `A-C-D`）成功，L1 未回报，台账
   `{A->B:20, A->C:40, B->D:20, C->D:40}`（L1 双占、与 L2 旧路在
   `A->C/C->D` 叠加）。
3. **整批预留失败**：随后开工批 2（L2）返回 `HTTP 409`，结构化明细给出
   `A->B`、`B->D` 峰值 40 > 容量 20、**赤字各 20**，并列出贡献专线；
   失败后 `GET` 演练的 `occupancy` 与批 1 后**逐键相同**
   （`{A->B:20, A->C:40, B->D:20, C->D:40}`），批 2 状态 `failed`、
   L2 仍 `pending`，事件含 `batch_reservation_failed`。
4. **确认未齐时重排**：L1 仍 `switching` 时调 `/reschedule`，结果
   `feasible=false`、`pending_line_ids=[L2]`、`constrained_links={A->B,
   B->D}`（peak 40/cap 20/deficit 20）、`unscheduled_line_ids=[L2]`，
   演练 `blocked`、当前调度为空。
5. 单条回报 L1 `switch` 后台账降为 `{A->C:40, C->D:40}`（旧 `A->B/B->D`
   释放）；再次重排得到 L2 的 1 个可行批次（增量仅 `A->B/B->D` 各 20，
   利用率 1.0）；开工成功，批量回报 L2 `switch`，演练 `completed`，
   最终台账 `{A->B:20, B->D:20, A->C:20, C->D:20}`，两次重排与全部
   事件留痕。

服务端日志（最终代码重启后的干净运行）中，本次演示脚本自身的 25 次调用为
10 次 `201`（建拓扑/登记/建演练）、14 次 `200`、1 次预期 `409`；连同健康检查
与 OpenAPI 探测合计日志统计为 10×`201`、17×`200`、1×`409`，**全程无
5xx / Traceback**。（此前一轮服务还叠加运行了旧 `scripts/demo.py` 回归与
curl 检查，统计口径更大。）

### 3.3 `/docs` 与回归

- `GET /docs` → `HTTP 200`，页面标题
  `Offline Segment Routing & Cutover Orchestrator - Swagger UI`；
  `GET /openapi.json` 含全部 7 个割接路径与请求/响应 Schema（含字段说明与
  示例）。
- 原段路由一键演示 `python3 scripts/demo.py` 对同一活服务退出码 0：
  建拓扑→1 标签节点段→登记→调价 `C->D=3`→复核 `at_risk`、最早偏离第 0 跳
  `A` 可能分流到 `E`、替代栈 2 标签，原登记保留审计——旧功能无回归。
- `docker-compose.yml` 通过 YAML 解析，服务 `sr-orchestrator` 构建 `.`、
  映射 `8000:8000`、带 `/health` 健康检查；Dockerfile 为
  `python:3.12-slim` + `pip install -r requirements.txt` + `COPY app ./app`
  + `uvicorn app.main:app --host 0.0.0.0 --port 8000`，新模块随包进入镜像，
  无需新增依赖。

### 3.4 复现步骤

```bash
# 方式一：Docker Compose（题目指定；在有 Docker 的环境）
docker compose up --build
# 浏览器打开 http://localhost:8000/docs ，cutover-drills 分组即可逐步演示
python3 scripts/demo_cutover.py http://localhost:8000      # 另开终端，24 项自检

# 方式二：本地（本报告实测方式）
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
.venv/bin/python -m pytest -q
.venv/bin/python scripts/demo_cutover.py http://127.0.0.1:8000
```

## 4. 余项与已知限制

1. **本沙箱无 Docker 运行时**，未能在此容器内实际执行 `docker compose up
   --build`；Compose/Dockerfile 已做静态校验并用同一启动命令完成等价活服务
   实测。在带 Docker 的目标环境应可直接起；若需，可在目标机补一次
   `docker compose up --build` 与 `scripts/demo_cutover.py` 作为验收。
2. 状态仍为**进程内存**（沿用原离线工具定位），重启清空；多 worker
   （`uvicorn --workers>1`）下各进程台账不共享——当前 Compose 为单 worker；
   如需生产化可把 `Store` 换成 SQLite/Redis 并把锁换成事务。
3. 这是**演练/编排**而非真实割接：不连接网管/设备，“预留”是台账与状态流转；
   真实系统需把 start/report 对接到设备/网管并做幂等与超时（当前重复决策幂等、
   冲突有 400，但未做报告超时自动置未知）。
4. 带宽/速率使用正整数，且 `link_bandwidth` 被定义为占用上限（容量口径）；
   若网管给的是“扣除既有占用后的剩余带宽”，需要在创建时先折算或在模型中增加
   链路总容量与既有占用字段——当前题面的“旧路照占 + 峰值核对”按容量上限口径
   实现，与必测失败剧情的数字一致。
5. 规划只保证**名义确认流**（每批确认后开下一批）下的最少批次；运行期因未齐
   回报产生的偏差由显式 `/reschedule` 收敛，不会自动后台改计划。平局选择为
   确定性字典序，若评审期望特定分批顺序，可在 `schedule_pending` 的 `seq_rank`
   调整偏好（如优先大批量/最小最大利用率）。
6. 新路由只校验拓扑存在性、端点一致与有向链路不重复；不校验代价/最短路（割接
   路由是网管指定的逐跳线路，与 SR 规划的代价体系相互独立）。
