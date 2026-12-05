# 区域志愿讲解接续后端

纯 Python 标准库实现的本地 HTTP/JSON 后端，用于支持两个不同班次的讲解员接续同一段专业展览讲解。系统不做录音识别；讲解员登记实际申报，同场同步听录员校对/证实后，证据才会进入“已讲”和缺口计算。

## 运行

```bash
cd /workspace
python3 server.py --host 127.0.0.1 --port 8000 --db data/audioguide.db
```

也可以使用模块入口或启动脚本：

```bash
python3 -m audioguide --host 127.0.0.1 --port 8000 --db data/audioguide.db

# 或使用环境变量 HOST/PORT/DB
./run.sh
```

健康检查：

```bash
curl http://127.0.0.1:8000/healthz
```

测试（使用临时 SQLite 和随机端口启动真实 HTTP 服务）：

```bash
python3 -m unittest discover -s tests -v
```

依赖：Python 3.10+，仅使用标准库（`http.server`、`sqlite3`、`json`、`urllib` 等）。

## 核心规则

1. **原句身份**：一个逐句义务由 `paragraph_key + occurrence_no + content` 确定。相同内容但 `occurrence_no` 不同，是两个独立义务。
2. **讲稿类型**：
   - `delivery_mode="verbatim"`：段内句子默认都是必须逐句播到的义务；
   - `delivery_mode="summary"`：段落可摘要，句子作为参考材料，不进入逐句缺口；
   - 单句也可用 `"requirement":"summary"` 标记为非逐句义务。
3. **证据分层**：
   - `POST /api/sessions/{id}/narration-events` 只登记讲解员自报，状态为 `registered`，不会向听众显示；
   - 同场、在该真实时间窗内派班的听录员通过校对接口确认后，才生成 `confirmed` 的 `verification_intervals` 和 `verified_links`；
   - `GET /api/sessions/{id}/audience-view` 只返回已由证实区间覆盖的句子。
4. **场次内幂等**：同一原句可在不同场次使用；同一场次中同一身份的义务在缺口/清单状态中只完成一次。重复申报和重复证实不会制造第二个义务完成状态。
5. **听录员时间冲突**：派班和证实都会检查同一听录员的真实时间区间重叠；同一真实分钟不能在两个场次同时证实。同一场次同一角色也不允许存在重叠派班，因此直接给同场再派一名听录员会返回 `409 session_staff_time_conflict`；手动换人会先关闭旧派班并建立新派班。跨换人边界的区间必须拆分。
6. **改稿与继续位置**：每次提交完整新修订版即可翻页改稿。`GET /api/sessions/{id}/resume-guidance` 会返回 diff、第一个未完成项和继续说明；`POST /api/sessions/{id}/continuation-list` 会签发可执行清单和授权项。
7. **等价证明**：旧稿已证实原句不会自动完成新稿句子。编辑提交 `equivalence-proof`，由对应场次的听录员接纳后，映射才能抵充新义务。
8. **拆分/合并/部分证据**：
   - 一个旧句拆成多个新句：同一已证实旧句可通过多条映射分别抵充；
   - 多个旧句合并为一个新句：所有来源映射都必须有 `full` 证实证据，否则新句为 `partial`，并在 `missing_sources` 中列出仍缺的来源；
   - 只有部分证实的链接只产生 `partial` 抵充。
9. **第二次接续授权**：清单只为该场次 `session_state != covered` 的逐句项签发 `authorization="granted"`。默认 handover 清单把其他场次已覆盖的项标为 `not_in_continuation`；需要在新场次重复使用时可传 `include_reuse=true`，签发 `grant_kind="reuse"`。登记时可携带 `checklist_id`，服务端会校验该句是否在授权项中。
10. **迟到听录**：证实使用区间的真实时间和当时派班覆盖关系，不使用提交时间。换人后，旧听录员仍可证实其旧派班覆盖的历史区间；新听录员不能证实换人之前或跨越边界的区间。

## 时间格式

所有时间使用 ISO-8601 UTC，例如 `2026-12-05T09:00:00Z`。不带时区的时间按 UTC 解释。区间按半开区间 `[start_at, end_at)` 判断重叠。

## 主要接口

所有接口前缀为 `/api`；POST 请求体为 JSON。错误响应格式：

```json
{"error":{"code":"...","message":"...","details":{}}}
```

### 人员

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/people?role=transcriber` | 人员列表 |
| POST | `/api/people` | 创建人员，`roles` 可为 `narrator/transcriber/editor/admin` 或中文别名 |
| GET | `/api/people/{person_id}` | 人员详情 |

示例：

```bash
curl -s -X POST http://127.0.0.1:8000/api/people \
  -H 'Content-Type: application/json' \
  -d '{"name":"听录员小听","roles":["transcriber"]}'
```

### 讲稿与修订

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/scripts` | 列表/创建讲稿；POST 可直接带 `paragraphs` 创建 v1 |
| GET | `/api/scripts/{script_id}` | 讲稿及当前修订版 |
| POST | `/api/scripts/{script_id}/revisions` | 提交新修订版（翻页改稿） |
| GET | `/api/scripts/{script_id}/revisions/{revision_id}` | 读取修订版和原句 |
| GET | `/api/scripts/{script_id}/diff?from=rev_v1&to=rev_v2` | 编辑差异启发式结果 |

段落载荷：

```json
{
  "version": 2,
  "note": "补正用字并拆句",
  "paragraphs": [
    {
      "paragraph_key": "p_bronze",
      "title": "青铜器段",
      "delivery_mode": "verbatim",
      "sentences": [
        {"occurrence_no": 1, "content": "展览从这里启程。"},
        {"occurrence_no": 2, "content": "这件器物由青铜"},
        {"occurrence_no": 3, "content": "铸成，距今约两千年。"}
      ]
    }
  ]
}
```

`occurrence_no` 是来源稿指定的段内出现编号；省略时按句序使用位置编号。

### 接续任务与场次

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/handovers` | 创建两段班次接续任务，可一次带两个 `sessions/shifts` |
| GET | `/api/handovers/{handover_id}` | 任务及两个场次 |
| GET | `/api/handovers/{handover_id}/audience-view` | 跨场次已证实听众视图 |
| GET/POST | `/api/sessions` | 查询/创建场次 |
| GET | `/api/sessions/{session_id}` | 场次、派班、登记、证实和最新清单 |
| POST | `/api/sessions/{session_id}/start` | 标记开始 |
| POST | `/api/sessions/{session_id}/end` | 标记结束 |
| POST | `/api/sessions/{session_id}/staff-change` | 手动更换讲解员或听录员 |

创建两班接续任务示例：

```json
{
  "script_id": "script_xxx",
  "paragraph_key": "p_bronze",
  "title": "青铜段两班接续",
  "sessions": [
    {
      "shift_index": 1,
      "narrator_id": "person_n1",
      "transcriber_id": "person_t1",
      "start_at": "2026-12-05T09:00:00Z",
      "end_at": "2026-12-05T10:00:00Z"
    },
    {
      "shift_index": 2,
      "narrator_id": "person_n2",
      "transcriber_id": "person_t2",
      "start_at": "2026-12-05T10:00:00Z",
      "end_at": "2026-12-05T11:00:00Z"
    }
  ]
}
```

手动换人：

```json
{
  "role": "transcriber",
  "person_id": "person_t3",
  "start_at": "2026-12-05T09:10:00Z",
  "reason": "手动换听录员"
}
```

### 排听录

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/transcriber-schedules` | 查询/创建听录派班；POST 字段使用 `transcriber_id` 或 `person_id` |
| GET | `/api/assignments` | 查询全部派班，可按 `session_id/person_id/role` 过滤 |
| GET | `/api/assignments/{assignment_id}` | 派班详情 |

派班冲突返回 `409 transcriber_schedule_conflict`，详情包含冲突派班。

### 接续清单与继续位置

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/sessions/{session_id}/continuation-list` | 签发清单和授权项 |
| GET | `/api/sessions/{session_id}/continuation-list` | 最新已签发清单；带 `revision_id` 时实时预览 |
| POST | `/api/sessions/{session_id}/continuation-lists` | 同上，复数别名 |
| GET | `/api/continuation-lists/{list_id}` | 读取某次签发的清单快照 |
| GET | `/api/sessions/{session_id}/resume-guidance?revision_id=rev_v2` | 改稿 diff、从何处继续和处理说明 |

签发第二班清单：

```json
{
  "revision_id": "rev_v2",
  "scope": "handover",
  "include_reuse": false
}
```

清单 item 的关键状态：

- `state`：本次清单作用域下的 `covered/partial/missing`；
- `session_state`：该场次自身证据/抵充状态；
- `segment_state`：整个接续段跨场次聚合状态；
- `authorization`：`granted`、`already_completed_in_session`、`not_in_continuation` 等；
- `coverage.missing_sources`：合并/映射中尚缺证实的来源。

### 登记实际讲解

```bash
curl -s -X POST http://127.0.0.1:8000/api/sessions/session_xxx/narration-events \
  -H 'Content-Type: application/json' \
  -d '{
    "idempotency_key": "event-001",
    "checklist_id": "clist_xxx",
    "start_at": "2026-12-05T10:00:00Z",
    "end_at": "2026-12-05T10:04:00Z",
    "sentences": [
      {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": "左侧是彩绘陶俑，右侧是青铜器。"}
    ]
  }'
```

`sentences` 中每个引用可使用：

- `sentence_id`；或
- 公开身份 `paragraph_key + occurrence_no + content`。

`checklist_id` 可选；提供时会执行授权校验。`Idempotency-Key` 请求头或 body 中的 `idempotency_key` 可防止重复登记。

查询：

- `GET /api/sessions/{session_id}/narration-events`
- `GET /api/narration-events/{event_id}`
- `GET /api/proofreading/queue?session_id=...&status=registered`

### 校对与证实

推荐流程是听录员校对登记事件：

```bash
curl -s -X POST \
  http://127.0.0.1:8000/api/proofreading/events/event_xxx/review \
  -H 'Content-Type: application/json' \
  -d '{
    "reviewer_id": "person_t1",
    "decision": "confirm",
    "note": "区间与逐句映射无误"
  }'
```

`decision` 支持：

- `confirm`：确认事件中的全部申报句；
- `reject`：驳回，不产生证据；
- `correct`：通过 `sentences`/`changes` 调整时间、句子映射或 `coverage`。

也可以直接创建证实区间：

```text
POST /api/verifications
GET  /api/verifications?session_id=...
GET  /api/verifications/{interval_id}
POST /api/verifications/{interval_id}/revoke
```

直接证实请求必须包含同场听录员、真实区间和至少一个已核对源句。服务端会检查：

- 听录员角色；
- 该区间被同场 transcriber 派班完整覆盖；
- 同一听录员没有重叠的已证实区间或其他派班冲突。

### 逐句等价证明

```text
POST /api/equivalence-proofs
GET  /api/equivalence-proofs?script_id=...&status=submitted
GET  /api/equivalence-proofs/{proof_id}
POST /api/equivalence-proofs/{proof_id}/accept
POST /api/equivalence-proofs/{proof_id}/reject
```

提交示例：

```json
{
  "script_id": "script_xxx",
  "from_revision_id": "rev_v1",
  "to_revision_id": "rev_v2",
  "session_id": "session_s1",
  "editor_id": "person_editor",
  "mappings": [
    {
      "relation": "corrected",
      "source": {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": "展览从这里开始。"},
      "target": {"paragraph_key": "p_bronze", "occurrence_no": 1, "content": "展览从这里启程。"}
    },
    {
      "relation": "merge",
      "source": {"paragraph_key": "p_bronze", "occurrence_no": 3, "content": "左侧是彩绘陶俑。"},
      "target": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": "左侧是彩绘陶俑，右侧是青铜器。"}
    },
    {
      "relation": "merge",
      "source": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": "右侧是青铜器。"},
      "target": {"paragraph_key": "p_bronze", "occurrence_no": 4, "content": "左侧是彩绘陶俑，右侧是青铜器。"}
    }
  ]
}
```

只有 `proof.session_id` 对应场次的派班听录员可以接纳/驳回。接纳后，缺口和清单会实时根据活跃证实链接计算抵充；撤销证实后抵充自动失效。

### 缺口与听众视图

```bash
# 整个接续段、最新/指定修订版
curl 'http://127.0.0.1:8000/api/gaps?script_id=script_xxx&revision_id=rev_v2&handover_id=handover_xxx'

# 某一场次自身缺口
curl 'http://127.0.0.1:8000/api/gaps?script_id=script_xxx&revision_id=rev_v2&session_id=session_s2&scope=session'

# 仅看可向听众显示的内容
curl 'http://127.0.0.1:8000/api/sessions/session_s1/audience-view?revision_id=rev_v2'
```

`GET /api/gaps` 参数：

- `script_id`（必填）
- `revision_id`（默认当前修订版）
- `paragraph_key` / `segment_key`
- `handover_id`
- `session_id`
- `scope=session|handover|script`
- `include_summary=true`（默认只返回逐句义务）

返回中的 `gaps` 是所有 `partial/missing` 项，`resume_from` 是第一个需要继续的项；`coverage.missing_sources` 说明合并句还缺哪个来源的真实证实。

## 代码结构

```text
server.py                 # 根入口
audioguide/
  cli.py                  # 命令行参数和启动
  http_api.py             # HTTP 路由、JSON、线程服务器
  service.py              # 讲解接续用例服务、状态机、授权和覆盖计算
  booking.py              # 场馆团体预约与联合换场用例服务
  admissions.py           # 离线验票：中心发权、记录/封存回传、结清与场次账目
  gate_terminal.py        # 可断网运行的闸口终端入口（本地 SQLite + CLI + 可选本地 HTTP）
  storage.py              # SQLite schema 与连接
  domain.py               # 时间/身份/差异/覆盖纯逻辑
tests/test_backend.py     # 讲解接续端到端 HTTP 不变量测试
tests/test_tour_booking.py# 团体预约与联合换场端到端测试
tests/test_offline_admission.py # 离线验票/闸口终端/并发/重启端到端测试
examples/demo_tour.sh     # 团体预约与联合换场示例
examples/demo_offline_gate.py / .sh  # 分批进场、断网退班补传、余量转交第二闸口的可复跑示例
```

数据保存在 SQLite 文件中；删除数据库文件即可重置。测试会使用临时数据库，不会污染默认 `audioguide.db`。

---

# 场馆无障碍导览：团体预约与联合换场

同一后端还提供多馆无障碍导览的团体预约能力。馆务为讲解场次登记**普通席**与**轮椅位**两类名额；团体按一条按参观顺序排列的场次线路报名，需要联合换场时由各领队分别确认。所有接口前缀为 `/api/tour`，规则与讲解接续服务共用同一把操作锁和同一个 SQLite 文件，重启后规则不变。

## 核心规则

1. **场次与名额**：场次登记两类容量；只有**尚未开场**且名额够的场次才能排入线路。开场时间取 `min(排定开场, 实际开场)`，实际开场登记一旦到达该时刻即生效（未来时刻的登记不会提前开场）。
2. **线路**：线路内场次不得重复；按参观顺序排列，各站半开区间 `[start,end)` 不得重叠，前站结束时刻可以等于下一站开场时刻。整团在每站都要占足 `regular_count` 个普通席和 `wheelchair_count` 个轮椅位。
3. **报名/退订**：报名成功后用报名号查看生效线路。原线路任一场次已开场的团不能换场也不能退订。
4. **联合换场（求解）**：为每团提交按偏好排列的候选线路（顺位从 1 起）和统一确认截止时间。服务为每团选一条，所有团一齐换过去仍坐得下才出方案：优先**总顺位最小**，平局时按报名号字典序逐团比较顺位；无解返回 `409 swap_no_solution`，原票照常可用。
5. **确认与失效**：每团只能参加一份待确认方案；各团分别 `accept/reject`，全部同意后在**一个数据库事务**内整批换票，任何请求都看不到只换了一部分团的名单。出现任一拒绝、退订、截止时间到达、或任一原线路/选中线路场次开场，整份方案立即失效（后台巡检 0.25 秒一次，读接口也会惰性校验）。
6. **名额保护（不超额）**：待确认方案会预留兑现所需名额。场次的受保护占用 = 当前已报名占用 + 各待确认方案在该场次的**正净增量**（方案内团体原线路腾出的名额会计入）。因此无论哪些方案最终获准/失效都不会超额；余量内的新报名仍可办理。涉及不同团的方案可同时存在，即使使用相同场次。
7. **幂等**：报名、方案创建支持 `idempotency_key`；重复提交同一决定只产生一条决定、同一换票结果，重复同决定返回同一状态，提交相反决定返回 `409 decision_locked`。

## 本地 HTTP 操作与示例

### 1. 馆务登记讲解场次

```bash
curl -s -X POST http://127.0.0.1:8000/api/tour/sessions \
  -H 'Content-Type: application/json' \
  -d '{
    "title": "青铜器馆上午场",
    "venue": "青铜馆",
    "planned_start_at": "2030-03-10T09:00:00Z",
    "planned_end_at":   "2030-03-10T10:00:00Z",
    "capacity_regular": 10,
    "capacity_wheelchair": 2
  }'
```

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/tour/sessions` | 登记场次（两类名额、排定时间） |
| GET | `/api/tour/sessions` | 场次列表；`?unstarted_only=true` 只看未开场 |
| GET | `/api/tour/sessions/{id}` | 场次详情：容量、已订、预留、可订余量、名单 |
| POST | `/api/tour/sessions/{id}/start` | 登记实际开场（body 可带 `actual_start_at`，默认当前时间） |
| GET | `/api/tour/sessions/{id}/roster` | 进场名单 + 还可接受的普通席/轮椅位预订量 |

### 2. 团体报名、查询、退订

```bash
# 报名：两类名额需求 + 按参观顺序的场次线路
curl -s -X POST http://127.0.0.1:8000/api/tour/bookings \
  -H 'Content-Type: application/json' \
  -d '{
    "leader_name": "领队甲",
    "contact": "13800000000",
    "regular_count": 5,
    "wheelchair_count": 1,
    "route": ["tsess_aaaa", "tsess_bbbb"],
    "idempotency_key": "team-a-2030-03-10"
  }'

# 用报名号查看生效线路
curl -s http://127.0.0.1:8000/api/tour/bookings/book_xxxx

# 退订（原线路已开场则 409）
curl -s -X POST http://127.0.0.1:8000/api/tour/bookings/book_xxxx/cancel \
  -H 'Content-Type: application/json' -d '{"reason": "行程变更"}'
```

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/tour/bookings` | 报名；满额/开场/线路重叠返回 409，线路重复或缺场返回 400/404 |
| GET | `/api/tour/bookings` | 全部报名，可 `?status=active/cancelled` |
| GET | `/api/tour/bookings/{id}` | 报名详情与当前生效线路、待确认方案号 |
| POST | `/api/tour/bookings/{id}/cancel` | 退订；会同时作废涉及该团的待确认方案 |

### 3. 发起联合换场

```bash
curl -s -X POST http://127.0.0.1:8000/api/tour/swap-plans \
  -H 'Content-Type: application/json' \
  -d '{
    "confirm_deadline": "2030-03-10T08:00:00Z",
    "idempotency_key": "joint-swap-2030-03-10-1",
    "groups": [
      {
        "booking_id": "book_aaaa",
        "candidates": [
          {"route": ["tsess_cccc", "tsess_dddd"]},
          {"route": ["tsess_aaaa", "tsess_bbbb"]}
        ]
      },
      {
        "booking_id": "book_bbbb",
        "candidates": [
          {"route": ["tsess_aaaa", "tsess_bbbb"]},
          {"route": ["tsess_cccc", "tsess_dddd"]}
        ]
      }
    ]
  }'
```

返回中每个团体带 `selected_rank`（选中的顺位）与 `selected_route`（选中的新线路），并整体返回方案状态。无解时：

```json
{"error": {"code": "swap_no_solution", "message": "所有候选组合都无法同时满足场次名额，办理失败，原票照常"}}
```

### 4. 各团分别同意/拒绝、查询方案状态与各团决定

```bash
# 同意（也可 POST /api/tour/swap-plans/{id}/decisions，body 带 "decision":"accept"）
curl -s -X POST http://127.0.0.1:8000/api/tour/swap-plans/swap_xxxx/accept \
  -H 'Content-Type: application/json' -d '{"booking_id": "book_aaaa"}'

# 拒绝：方案立即失效，原票照常
curl -s -X POST http://127.0.0.1:8000/api/tour/swap-plans/swap_xxxx/reject \
  -H 'Content-Type: application/json' -d '{"booking_id": "book_bbbb"}'

# 查方案状态和每团决定
curl -s http://127.0.0.1:8000/api/tour/swap-plans/swap_xxxx
curl -s 'http://127.0.0.1:8000/api/tour/swap-plans?status=pending'
curl -s 'http://127.0.0.1:8000/api/tour/swap-plans?booking_id=book_aaaa'
```

方案状态取值：`pending`（待确认）、`swapped`（已整批换票）、`invalidated`（已失效，`invalidate_reason` 为 `rejected / booking_cancelled / deadline_passed / original_session_started / selected_session_started`）。办理期间原票始终有效并照常出现在各场名单上；只有 `swapped` 后名单才整体切换。

### 主要错误码

| code | 含义 |
|---|---|
| `tour_session_started` | 场次已开场，不能报名/排入线路/换场/退订 |
| `route_stops_overlap` | 线路相邻站时间重叠 |
| `duplicate_session_in_route` | 同一线路内场次重复 |
| `not_enough_regular_seats` / `not_enough_wheelchair_seats` | 对应类型名额不足（含待确认方案预留） |
| `swap_no_solution` | 候选组合无一齐可行解，办理失败原票照常 |
| `group_already_in_pending_plan` | 该团已参加另一份待确认方案 |
| `plan_not_pending` | 方案已结束，不能再提交决定 |
| `decision_locked` | 决定已提交且不可更改（重复相同决定仍幂等返回） |

---

# 场馆无障碍导览：离线验票与多闸口名额分配

在团体预约服务之上新增**离线验票**子系统（`audioguide/admissions.py` 中心侧 + `audioguide/gate_terminal.py` 闸口终端）。地下入口断网时，已预约访客仍可凭报名号在闸口本地验票放行；联网后分批补传，中心按退班封存清单结清，结清后的余量才可交给其他入口。所有数据仍在同一个 SQLite 文件、同一把操作锁内，中心与终端各自重启后继续办理。

## 核心模型与账目恒等式

- **授权（authorization）**：馆务联网时按 `报名号 booking_id + 场次/站 session_id + 闸口 gate_id` 把该团该站的票额切成若干**名额片**，每片指定一台**馆方终端 terminal_id**，并分别给出 `regular_quota`（普通席）与 `wheelchair_quota`（轮椅位）。同一团同一站可以有任意多片授权，分给多个闸口；两类名额始终独立计算。
- **放行记录（release）**：终端按报名号每次登记一批放行，携带两类人数；记录先在终端本地 SQLite 提交持久化，再向操作员返回回执。终端校验“累计已放 + 本次”对两类名额都不超过本授权配额（同时足额）。
- **退班封存（seal manifest）**：闸口退班时终端把该授权下全部放行记录的 `release_id` 清单与两类合计封存，授权在本地停用（之后放行返回 `auth_sealed`）。
- **结清（settlement）**：中心收到封存清单后，必须等清单内每条记录都到齐且合计一致，才把授权置为 `settled`。记录与封存可以乱序、分批、重送或漏传；重复内容幂等，同号不同内容的重送返回 `409` 且原记录保留。

对每个 `(报名号, 站)`、每一类名额，中心台账满足：

```
票额 ticket（= 报名的 regular_count / wheelchair_count，每站占同一数）
  = 已确认到场 C（中心已收到的放行记录合计）
  + 离线仍可能占用 O（未结清授权的“配额 − 已收到记录”）
  + 还能分配 A（ticket − 占用 E）
```

其中**占用 E** 的计算是保守的：已结清授权只计**实到**；任何未结清授权（`active` 或 `sealed` 等待补齐）整笔配额都继续由旧闸口占用——即使中心一条记录都没收到、封存确认也没到、旧终端很久没联网，也不会提前释放。发新授权时校验 `E + 新配额 ≤ ticket`；结清后该授权的贡献从“整笔配额”收缩为“实到”，差额即可以交给其他入口的余量。验票名额只是既有报名票额的**内部分配**，不会在场次容量中二次占用（`/api/tour/sessions/{id}/roster` 的 `booked_*` 仍只来自报名）。

## 与报名/换场规则的衔接

1. 只有该团**当前生效线路**中的站可以发授权；联合换场方案待确认期间，只能给**原线路与选中线路的交集站**发新授权，选中线路里的新站等整批换票生效后再办（错误码 `station_not_in_swap_intersection`）。
2. 某站存在**未结清授权**或**任何已收到的放行记录**时，不能通过退订或换场把该站移出生效线路：退订整体被 `409 admission_station_locked` 拒绝；联合换场求解时，会自动剔除“丢弃这些锁定站”的候选（候选仍保留在方案里并标注 `admission_allowed=false` 与 `admission_dropped_locked_stations`），仍按原顺位最小/报名号字典序规则在可行候选中选择，保留原站的候选照常参选。
3. 换票整批生效时只替换 `tour_booking_stops`；验票表以 `(booking_id, session_id)` 为键，**该站的授权与放行账继续有效**。退订/换场均不删除验票记录；`GET /api/tour/admissions/bookings/{booking_id}/ledger` 永久保全授权与实到记录。
4. 开场前允许准备授权、允许提前放行（验票不校验开场时间）；原有的开场/截止/换场失效规则全部不变。发权、回传、结清、退订、换票在同一把操作锁与 SQLite 事务内串行，并发下约束同样成立（见 `tests/test_offline_admission.py::test_04` 的 20 线程并发发权）。

## 中心本地 HTTP 接口

前缀 `/api/tour`，错误格式与既有接口一致。

### 闸口与终端

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tour/gates` | 闸口列表（含绑定终端与 `terminal_last_seen_at`） |
| POST | `/api/tour/gates` | 显式登记闸口 `{gate_id,name?,terminal_id?}`；闸口改绑终端返回 `409 gate_terminal_mismatch`（发权时也会自动登记） |
| GET | `/api/tour/terminals/{terminal_id}/authorizations` | 终端拉取分配给它的全部授权（含中心侧已收到合计、封存与结清状态） |

### 发权（馆务联网操作）

`POST /api/tour/admissions/authorizations`

```json
{
  "booking_id": "book_demo_group",
  "session_id": "tsess_xxx",
  "gate_id": "gate_underground_b1",
  "gate_name": "地下一层入口闸机",
  "terminal_id": "term_underground_t1",
  "regular_quota": 5,
  "wheelchair_quota": 1,
  "idempotency_key": "demo-auth-a1-g1"
}
```

- 成功 `201`（同 `idempotency_key` 同内容重送 `200` 返回原授权；同号不同内容 `409 idempotency_conflict`）。
- 站不在生效线路 → `409 station_not_on_effective_route`；待确认换场期间不在交集 → `409 station_not_in_swap_intersection`。
- 超过 `E + q ≤ ticket` → `409 admission_quota_exceeded`，`details` 带 `ticket_* / encumbered_* / allocatable_* / requested_*`。
- 查询：`GET /api/tour/admissions/authorizations?booking_id=&session_id=&gate_id=&terminal_id=&status=`；`GET /api/tour/admissions/authorizations/{auth_id}` 含 `released_regular/wheelchair`、`record_count`、`seal`、`settlement.missing_release_ids`、`terminal_last_seen_at`；`POST /api/tour/admissions/authorizations/{auth_id}/reconcile` 手工触发一次结清尝试。

### 终端回传（中心接收端）

`POST /api/tour/terminals/{terminal_id}/records`

```json
{
  "terminal_id": "term_underground_t1",
  "records": [
    {
      "release_id": "rel_xxxxxxxx", "request_id": "demo-r-001",
      "auth_id": "auth_xxx", "booking_id": "book_demo_group", "session_id": "tsess_xxx",
      "gate_id": "gate_underground_b1", "terminal_id": "term_underground_t1",
      "regular_count": 2, "wheelchair_count": 1,
      "occurred_at": "2030-03-11T09:05:00Z", "created_at": "2030-03-11T09:05:01Z"
    }
  ]
}
```

- 整批在一个事务内校验写入；返回每条 `accepted/duplicate` 与受影响授权的最新 `settlements`。
- 同 `release_id` 同内容 → `duplicate`；同 `release_id` 不同内容 → `409 admission_record_conflict`（原记录保留，`details.existing/incoming` 给出对比）；同 `(auth_id,request_id)` 换号 → `409 admission_request_conflict`；累计超授权配额 → `409 auth_quota_exceeded` 且整批回滚；已结清授权收到新号 → `409 authorization_settled`（重复旧记录仍幂等）；终端/闸口/团/站与授权不一致 → `409 terminal_auth_mismatch / record_authorization_mismatch`。

`POST /api/tour/terminals/{terminal_id}/seals`

```json
{
  "seal_id": "seal_xxxxxxxx", "auth_id": "auth_xxx",
  "sealed_at": "2030-03-11T10:30:00Z",
  "release_ids": ["rel_...", "rel_..."],
  "regular_total": 5, "wheelchair_total": 1
}
```

- 同一授权只允许一份封存清单：同内容重放返回 `replayed:true`；不同清单 → `409 seal_conflict`。
- 清单到齐且合计一致时在同一处理链路内自动结清；未齐时返回 `settled:false, reason:"waiting_records", missing_release_ids:[...]`，合计不符返回 `reason:"totals_mismatch"`。

### 馆务场次账目

```bash
curl -s 'http://127.0.0.1:8000/api/tour/admissions/session-summary?session_id=tsess_xxx'
```

每个团返回一行关键账：

```json
{
  "booking_id": "book_demo_group",
  "ticket_regular": 8, "ticket_wheelchair": 2,
  "confirmed_regular": 5, "confirmed_wheelchair": 1,
  "offline_pending_regular": 0, "offline_pending_wheelchair": 0,
  "allocatable_regular": 3, "allocatable_wheelchair": 1,
  "encumbered_regular": 5, "encumbered_wheelchair": 1,
  "unsettled_auth_count": 0,
  "auths": [ { "auth_id": "...", "gate_id": "...", "status": "settled", "...": "..." } ]
}
```

顶层 `totals` 是该场次所有团的合计。另有 `GET /api/tour/admissions/bookings/{booking_id}/ledger` 返回该团全部授权与放行记录（含已退订团的保全账）。

## 可断网运行的闸口终端入口

终端是纯标准库模块 `audioguide.gate_terminal`，自带 SQLite（WAL、`synchronous=FULL`），每个 CLI 调用都是新进程打开同一库文件，重启后继续。配置可用参数或环境变量 `GATE_TERMINAL_DB / CENTER_URL / TERMINAL_ID / GATE_ID`。

```bash
# 1) 首次：初始化本地库并保存身份与中心地址（联网一次）
python3 -m audioguide.gate_terminal init \
  --db data/gate_g1.db --terminal-id term_underground_t1 \
  --gate-id gate_underground_b1 --center http://127.0.0.1:8000

# 2) 联网拉取分配给本终端的授权片
python3 -m audioguide.gate_terminal pull --db data/gate_g1.db

# 3) 断网分批放行（按报名号对应的授权；先持久化再回执）
python3 -m audioguide.gate_terminal checkin --db data/gate_g1.db \
  --auth-id auth_xxx --regular 2 --wheelchair 1 --request-id req-001
#   也可 --booking-id book_xxx --session-id tsess_xxx（本地唯一匹配时）
#   同 --request-id 同内容重送 -> 返回原 release；改内容 -> 退出码 2
#   超额/两类不同时足额 -> terminal_quota_exceeded（退出码 2，不写记录）

# 4) 随时查看本地台账（离线可用）
python3 -m audioguide.gate_terminal status --db data/gate_g1.db
python3 -m audioguide.gate_terminal auths  --db data/gate_g1.db
python3 -m audioguide.gate_terminal records --db data/gate_g1.db [--pending]

# 5) 退班封存（也可 seal --all 封存本终端全部授权）
python3 -m audioguide.gate_terminal seal --db data/gate_g1.db --auth-id auth_xxx
python3 -m audioguide.gate_terminal manifest --db data/gate_g1.db --auth-id auth_xxx

# 6) 恢复联网后补传：分批记录、封存确认、再拉状态
python3 -m audioguide.gate_terminal push-records --db data/gate_g1.db \
  --center http://127.0.0.1:8000 --terminal-id term_underground_t1 \
  --batch-size 20 [--max-batches 1] [--all]   # --all 可重传已传记录验证幂等
python3 -m audioguide.gate_terminal push-seal --db data/gate_g1.db \
  --center http://127.0.0.1:8000 --terminal-id term_underground_t1 --auth-id auth_xxx
python3 -m audioguide.gate_terminal sync --db data/gate_g1.db \
  --center http://127.0.0.1:8000 --terminal-id term_underground_t1
#   中心不可达时 sync 返回 ok:false 且记录保持 pending，联网后重跑即可

# 7) 可选：把终端作为本机 HTTP  kiosk 服务常驻（断网时 /checkin、/seal 照常）
python3 -m audioguide.gate_terminal serve --db data/gate_g1.db --host 127.0.0.1 --port 8101
#   GET /healthz | GET /status | GET /auths | POST /checkin | POST /seal | POST /sync
```

CLI 成功输出单个 JSON 文档；业务拒绝输出 `{"ok":false,"error":{"code":...}}` 并以非零码退出（本地校验类 `2`，中心 4xx 冲突类 `3`，网络/其他 `1`），便于脚本与闸机程序判定。

## 可复跑示例

```bash
# 自动：起中心（随机空闲端口）-> 建场报名 -> G1 发权 5+1 -> T1 拉取 ->
# 断网三批放行/重启/超额与重送校验 -> 交班封存 -> 中心保守账目 ->
# 封存先到、分批、重送、冲突重送、漏传补传、自动结清 ->
# 余量 3+1 交 G2/T2 分批进场 -> 重启中心与终端续办 -> 最终 8+2 闭环
./examples/demo_offline_gate.sh
# 或：python3 examples/demo_offline_gate.py [--port 8131] [--no-restart-center]
```

脚本每次先清空 `examples/.offline_demo/`（含 `center.db`、两个终端库与 `center.log`），全过程带断言，任何不变量被破坏都会以非零码失败并打印中心日志尾部；成功时末尾打印两个闸口授权的最终状态。它演示的数字账：团票额 8 普通 + 2 轮椅；地下 G1 授权 5+1、实到 5+1，结清前中心显示 `C=0/0、O=5/1、A=3/1`；结清后 `A=3/1` 正好交给地面 G2；G2 实到 3+1 后全场 `C=8/2、O=0/0、A=0/0`。

自动化覆盖：

```bash
python3 -m unittest discover -s tests -v
# 新增 tests/test_offline_admission.py 共 9 个用例，含：
#  发权拆分/幂等/账目恒等式、乱序封存与冲突/漏传/自动结清、
#  退订换场锁定与交集规则、20 线程并发发权不超额、
#  中心重启状态保留、终端 CLI 子进程全流程、终端库重启持久化与 serve HTTP。
```

## 离线验票主要错误码

| code | HTTP | 含义 |
|---|---|---|
| `station_not_on_effective_route` | 409 | 站不在该团当前生效线路中，不能发权 |
| `station_not_in_swap_intersection` | 409 | 换场待确认期间只能给原线∩选中线的站发新权 |
| `admission_quota_exceeded` | 409 | `已结清实到 + 未结清授权整额 + 本次` 超出团站票额（两类独立） |
| `idempotency_conflict` | 409 | 同一发权请求号携带了不同内容 |
| `admission_station_locked` | 409 | 站有未结清授权或放行记录，不能退订/换场移除 |
| `admission_record_conflict` | 409 | 同 `release_id` 重送内容与原记录不同，原记录保留 |
| `admission_request_conflict` | 409 | 同 `(auth_id,request_id)` 对应了不同放行记录 |
| `seal_conflict` | 409 | 同一授权的封存清单内容不一致 |
| `auth_quota_exceeded` | 409 | 回传累计超过授权配额，整批未写入 |
| `authorization_settled` | 409 | 授权已结清，不接受新放行号 |
| `terminal_auth_mismatch` / `record_authorization_mismatch` | 409 | 终端/闸口/团/站与授权绑定不一致 |
| `terminal_quota_exceeded` | 终端退出码 2 | 终端本地两类余量不能同时覆盖本次放行 |
| `terminal_request_conflict` | 终端退出码 2 | 同一放行请求号重送内容改变 |
| `auth_sealed` | 终端退出码 2 / HTTP 409 | 授权已退班封存，终端停用 |
| `center_unreachable` | 终端退出码 1 | 补传时连不上中心；本地记录已持久化，稍后 `sync` |

