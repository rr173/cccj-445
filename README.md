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
  service.py              # 用例服务、状态机、授权和覆盖计算
  storage.py              # SQLite schema 与连接
  domain.py               # 时间/身份/差异/覆盖纯逻辑
tests/test_backend.py     # 端到端 HTTP 不变量测试
```

数据保存在 SQLite 文件中；删除数据库文件即可重置。测试会使用临时数据库，不会污染默认 `audioguide.db`。
