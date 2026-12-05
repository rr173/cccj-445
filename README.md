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
  storage.py              # SQLite schema 与连接
  domain.py               # 时间/身份/差异/覆盖纯逻辑
tests/test_backend.py     # 讲解接续端到端 HTTP 不变量测试
tests/test_tour_booking.py# 团体预约与联合换场端到端测试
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
