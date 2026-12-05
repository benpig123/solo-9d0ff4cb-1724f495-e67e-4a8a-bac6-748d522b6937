# 离线段路由编排 + 专线割接演练（Offline SR Orchestrator & Cutover Drill）

跨机房备份流量必须沿网管指定的逐跳线路转发，而入口设备能压入的标签数量有限。
本服务用 FastAPI 实现离线的段路由（SR-MPLS 风格）编排：录入有向拓扑与正整数链路
代价后，为指定线路计算**标签数最少**的段栈；网管可登记采用的段栈，调价后按新代价
复核，若原栈可能走偏则指出最早可能偏离的一跳并给出替代栈。

在此基础上新增**割接演练 API**：从同一拓扑已登记的专线中最多选 8 条，为每条填写
同起讫点的新逐跳线路、预留速率，填写各有向链路可用带宽与单批条数上限；服务给出
迁完所需的**最少批次**与**各批峰值占用**，并支持整批原子预留/失败退回、网管逐条
回报（确认切换只留新路、确认撤销退回旧路待排、结果未明双路占用），以及按实际
占用重排待开工专线、排不完指出受限链路。

## 概念与规则

- **指定线路**：一个有序节点列表 `path = [v0, v1, …, vn]`，每一跳 `(vi, vi+1)`
  必须是拓扑中存在的有向链路。
- **邻接段（adjacency segment）**：精确钉住一跳指定链路，占 1 个标签，永不走偏。
- **节点段（node segment）**：把流量沿最短路送往某中间/目标节点，占 1 个标签。
  仅当从当前位置到该节点的**每条最短路都与指定路段一致**（即指定路段是唯一最短
  路，无 ECMP 分支）时才可用。
- **编排目标**：段栈能走完整条线路且标签数不超过上限；服务返回标签数最少的段栈
  （平局时优先节点段、优先更长的跳跃）。最少标签数仍超限则报告无解，并给出所需
  的最少标签数。
- **复核**：调价（只允许修改已有链路的代价，拓扑版本号 +1）后对已登记栈重放校验。
  邻接段永远安全；节点段重新做唯一最短路检查。若失效，报告**最早可能偏离的一跳**
  （位置、期望下一跳、可能分流到的替代下一跳），并按新代价重新规划替代栈；替代栈
  也不可行时明确报告无解。原登记永不修改，复核结果追加进审计历史。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 进行交互式演示
```

本地开发（Python 3.11+）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

服务启动后：

- 交互式文档：<http://localhost:8000/docs>（割接端点在 **cutover-drills** 分组）；
- 段路由一键演示：`python3 scripts/demo.py`；
- 割接演练一键演示（含整批失败与未齐重排，24 项自检）：
  `python3 scripts/demo_cutover.py http://localhost:8000`。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/topologies` | 录入有向拓扑（名称 + 链路列表） |
| GET | `/topologies/{tid}` | 查看拓扑与当前版本 |
| POST | `/topologies/{tid}/plans` | 为指定线路规划最少标签段栈 |
| POST | `/topologies/{tid}/registrations` | 登记采用的段栈（先按当前代价校验） |
| GET | `/topologies/{tid}/registrations` | 列出全部登记 |
| GET | `/topologies/{tid}/registrations/{rid}` | 查看原登记与复核历史 |
| POST | `/topologies/{tid}/cost-updates` | 调价（已有链路的新代价），版本 +1 |
| POST | `/topologies/{tid}/registrations/{rid}/revalidate` | 按新代价复核登记栈 |
| POST | `/topologies/{tid}/cutover-drills` | **新建割接演练**：选 ≤8 条登记专线 + 新路由/速率/链路带宽/批上限，返回最少批次与各批峰值 |
| GET | `/topologies/{tid}/cutover-drills` | 列出该拓扑的全部演练 |
| GET | `/topologies/{tid}/cutover-drills/{did}` | 演练快照：计划、当前批次、实时占用台账、链路利用率、审计事件 |
| POST | `/topologies/{tid}/cutover-drills/{did}/batches/{n}/start` | 开工第 n 批：整批原子预留新路带宽；失败 409 整批退回、占用照旧 |
| POST | `/topologies/{tid}/cutover-drills/{did}/reports` | 按批逐条回报（`switch`/`cancel` 列表） |
| POST | `/topologies/{tid}/cutover-drills/{did}/lines/{lid}/report` | 单条专线回报（逐条回报的便捷端点） |
| POST | `/topologies/{tid}/cutover-drills/{did}/reschedule` | 按实际占用重排待开工专线；排不完返回受限链路 |
| GET | `/health` | 健康检查 |

> 兼容别名：`POST/GET /topologies/{tid}/cutovers` 等价于割接演练集合端点
> （不出现在 OpenAPI 文档中）。所有新端点在 `/docs` 的 **cutover-drills** 分组下
> 都有带示例的交互式表单。

## 演示流程（也可在 /docs 中逐步执行）

```bash
# 1. 录入拓扑：指定线路 A-B-C-D（各代价 1），备选绕行 A-E-D（各代价 2）
curl -s -X POST localhost:8000/topologies -H 'Content-Type: application/json' -d '{
  "name": "demo",
  "edges": [
    {"source":"A","target":"B","cost":1},
    {"source":"B","target":"C","cost":1},
    {"source":"C","target":"D","cost":1},
    {"source":"A","target":"E","cost":2},
    {"source":"E","target":"D","cost":2}
  ]}'
# 2. 规划：线路 ["A","B","C","D"]，标签上限 3 → 1 个节点段 A->D
curl -s -X POST localhost:8000/topologies/<tid>/plans -H 'Content-Type: application/json' \
  -d '{"path":["A","B","C","D"],"label_limit":3}'
# 3. 登记返回的段栈
curl -s -X POST localhost:8000/topologies/<tid>/registrations -H 'Content-Type: application/json' \
  -d '{"path":["A","B","C","D"],"label_limit":3,"segments":[{"type":"node","source":"A","target":"D","hops":["A","B","C","D"]}]}'
# 4. 调价：C->D 从 1 调到 3（绕行 A-E-D 变得更便宜）
curl -s -X POST localhost:8000/topologies/<tid>/cost-updates -H 'Content-Type: application/json' \
  -d '{"updates":[{"source":"C","target":"D","cost":3}]}'
# 5. 复核：status=at_risk，最早可能偏离第 0 跳（A 处可能分流到 E），
#    并给出替代栈 [节点段 A->C, 节点段 C->D]（2 个标签）
curl -s -X POST localhost:8000/topologies/<tid>/registrations/<rid>/revalidate
```

一键演示（服务已启动时）：`python3 scripts/demo.py`

## 割接演练（Cutover Drill）

检修前把备份专线迁到新线路。演练以**已登记专线**（即上面的 registration，其
`path` 为旧路）为对象，在同一拓扑内一次最多选 8 条。

### 输入与校验

`POST /topologies/{tid}/cutover-drills`：

```json
{
  "name": "pre-maintenance",
  "max_batch_size": 1,
  "link_bandwidth": [
    {"source": "A", "target": "B", "available": 20},
    {"source": "B", "target": "D", "available": 20},
    {"source": "A", "target": "C", "available": 40},
    {"source": "C", "target": "D", "available": 40}
  ],
  "lines": [
    {"registration_id": "<r1>", "new_path": ["A", "C", "D"], "reserved_rate": 20},
    {"registration_id": "<r2>", "new_path": ["A", "B", "D"], "reserved_rate": 20}
  ]
}
```

规则与校验（违例返回 400/422，并带中文/英文明细）：

- `lines` 1–8 条；`max_batch_size` 1–8；`reserved_rate`、`available` 为正整数。
- 每个 `registration_id` 必须属于路径中的同一拓扑，且一次演练内不得重复选择。
- `new_path` 至少两跳，**起点/终点必须与登记旧路完全一致**；每一跳必须是拓扑中
  存在的有向链路；**同一条新路线不得重复经过同一条有向链路**（按 `(u,v)` 去重，
  反向链路 `(v,u)` 视为不同链路）。
- `link_bandwidth` 按有向链路给出可用带宽（占用上限）；旧路/新路经过的每条链路
  都必须有覆盖，重复条目、拓扑外链路均拒绝。

### 占用台账与批次峰值

每条专线在任一时刻的占用由其状态决定：

| 状态 | 含义 | 占用链路 |
| --- | --- | --- |
| `pending` | 待开工；或确认撤销后退回旧路待排 | 旧路 `O` |
| `switching` | 整批预留成功、网管尚未回报，结果未明 | 旧路 ∪ 新路（重合链路只算一份速率） |
| `switched` | 已确认切换 | 仅新路 `N` |

关键记账式：某批 `B` 开工时，当前台账为 `occ`（批内专线仍在旧路），则该批的
**预留峰值**为

```
peak[e] = occ[e] + Σ_{i∈B} r_i · [ e ∈ N_i \ O_i ]
```

即只有“新路相对旧路的新增有向链路”需要追加预留；新旧路重合链路因旧路份额本就
存在，同一专线只占一份，不重复计数。所有链路满足 `peak[e] ≤ available[e]` 才
允许整批预留。

### 最少批次规划

建演练时即返回 `plan`：在“每批确认后才开下一批”的理想流程下，把全部专线划成
有序批次，每批条数 ≤ `max_batch_size`，且逐批峰值不超带宽；搜索在 ≤8 条的子集
空间上做带记忆化的 DFS（主目标批次数最少，平局按输入顺序的字典序确定性选择），
返回 `batch_count` 与每批 `batch_no / line_ids / peak_occupancy /
increment_occupancy / max_utilization`。

若即使单条分批也不存在可行顺序，演练仍会创建（`status="blocked"`），`plan.feasible
=false` 并给出 `constrained_links`（链路、容量、峰值、赤字、相关专线）与
`unscheduled_line_ids`，而不是静默失败。

### 执行、回报与重排状态机

1. `POST .../batches/{n}/start`：对当前调度中的第 `n` 批做原子预留。
   - 全部链路通过 → 批内专线一起变为 `switching`，批次 `reserved`，记录实际峰值
     与审计事件，响应含 `occupancy_after_reservation`。
   - 任一链路超限 → **整批退回**：专线状态与占用台账完全不变，批次标记 `failed`
     并记录失败事件；接口返回 **409**，`detail` 为结构化
     `reservation_failed`（含 `constrained_links`、`peak_occupancy`、
     `occupancy_before`）。可在调整状态/重排后重试该批。
2. 网管按批逐条回报：
   - `POST .../lines/{lid}/report {"decision":"switch"}`：该线变 `switched`，
     台账自动只剩新路；
   - `{"decision":"cancel"}`：该线回到 `pending`（旧路照占），等待重排；
   - 也可用 `POST .../reports` 一次提交多条 `[{line_id, decision}]`。
   - 未回报的专线保持 `switching`，继续双路占用；重复相同决策幂等，已确认切换
     后再撤销返回 400。
3. `POST .../reschedule`：取所有 `pending` 专线（含撤销退回者），以**实时台账**
   为固定基线（已切换=新路；未明=双路并集）重新求最少批次划分并替换当前
   `schedule`，原始 `plan` 与历次 `reschedules`/`events` 全部留痕。排不完时
   `feasible=false` 并逐链路指出受限原因。
4. 全部专线 `switched` → 演练 `status="completed"`；任意时刻 `GET .../cutover-drills/{did}`
   可查看完整快照（含 `link_status` 每链路容量/实时占用/利用率）。

### 确定性演示（含整批失败与确认未齐重排）

`scripts/demo_cutover.py` 对运行中的服务跑两个场景并内置 24 项 CHECK
（`python3 scripts/demo_cutover.py [BASE]`，默认 `http://localhost:8000`）：

- 场景一：4 条登记专线、`max_batch_size=2`，得到 2 个批次及峰值，逐批开工、
  逐条确认切换，演练完成。
- 场景二（紧容量互换拓扑，`K=1`，速率 20）：L1 旧 `A-B-D`→新 `A-C-D`，
  L2 旧 `A-C-D`→新 `A-B-D`；链路 `A->B/B->D` 容量 20、`A->C/C->D` 容量 40。
  ① 开工批 1（L1）成功且 L1 未回报（双占）；② 此时开工批 2（L2）因
  `A->B/B->D` 峰值 40 > 容量 20 返回 **409 整批失败**，核对占用与批 1 后完全
  一致；③ 在 L1 确认未齐时调 `reschedule`，L2 无法排下，返回受限链路
  `A->B、B->D`（赤字各 20）；④ 回报 L1 `switch` 释放旧路 `A-B/B-D` 后再次
  重排，得到 L2 的单批计划，开工并确认后演练 `completed`，最终台账只剩新路
  `{A->B:20, B->D:20, A->C:20, C->D:20}`。

也可在 `/docs` 的 **cutover-drills** 分组里按 Schema 示例手工逐步操作。

## 测试

```bash
pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_sr.py`：最短路计数、节点段唯一性判定、DP 规划、标签上限无解、
  最早偏离跳定位（段首/段中/不可达）、邻接段永不走偏、登记校验。
- `tests/test_api.py`：建拓扑 → 规划 → 登记 → 调价 → 复核全生命周期，
  原登记保留与审计历史、无解分支、各类 400/404。
- `tests/test_cutover.py`：新路由校验（同起讫点/重复有向链路/未知链路/带宽
  覆盖）、三态占用台账与重合去重、最少批次 DFS（条数上限与容量逼出更多批）、
  不可行受限链路诊断、整批预留成功/失败回滚、switch/cancel/幂等/冲突、
  未齐重排受阻到恢复完成。
- `tests/test_cutover_api.py`：经 HTTP 的完整割接生命周期，含 9 条/批上限
  422、各类 400/404、**409 整批失败 + 占用不变**、**确认未齐时 reschedule
  返回 blocked 与受限链路**、撤销退回重排、别名 `/cutovers`、`/docs` 与
  OpenAPI 覆盖新端点。

当前全套：`71 passed`（原 36 + 割接核心 19 + 割接 API 16）。

## 设计说明与已知限制

- 并行边按最小代价合并（最短路意义下不可区分）；不允许自环与零/负代价。
- 节点段可用性 = 指定路段是**唯一**最短路（Dijkstra + 最短路计数，计数截断到 2）。
- 最早偏离跳：沿指定路段顺序扫描，找到第一个满足“指定前缀仍是最短路、且存在一条
  非指定出边落在某条最短路上”的位置。
- 状态保存在进程内存中（离线工具），重启即清空；如需持久化可替换 `app/store.py`。
- 调价只支持修改已有链路代价，不支持增删链路/节点（可作为后续扩展）。
- 割接演练同样是**离线编排/演练**：带宽与速率为调用方填入的整数快照，服务不
  对接真实网管/设备，“预留”体现为进程内占用台账与原子状态流转；并发请求由
  `Store` 锁串行化。
- 批次规划的平局规则为“批次数最少 → 各批成员按输入序号字典序最小”，结果确定
  可复现；容量不可行时返回贪心最佳前缀与受限链路诊断，而不是虚构可行计划。
- 演练状态（含原始计划、重排历史、事件审计）保存在拓扑记录内，重启清空；
  每条专线的 `history` 与演练级 `events`/`reschedules` 可用于事后核对。
- 带宽/速率目前按正整数计（与既有链路代价风格一致）；如需小数或单位换算可在
  `app/cutover.py` 与 Pydantic 模型中放宽。
