# 球幕放映前 · 机位调光发单服务（FastAPI + SQLite + Docker Compose）

球幕放映前，各机位技师就地领单调光。本服务用 FastAPI 提供发单接口，SQLite 记录
**投影机档位范围、接缝约束、工单、接缝更正与后台作业、放映场次**，核心是一个差分约束
（Difference Constraints）整数解引擎：领单时只在「发单瞬间仍能让全场存在共同解」
的档位中取离技师当前档位最近的一个；已发档位永久固定，重领返回原单；完工不分先后；
接缝更正先过「已发档位相容闸门」，不相容即退回且原接缝/工单照用，相容则入队后台
重算应用，领单与完工全程不等待更正算完。值班员可**开场/散场**：开场条件全部满足才
发场次号，同一时间只放映一场；放映中变更类请求退回、接缝更正照常受理但一律到散场后
才生效；重启后在映锁继续有效；散场后更正按原入队顺序逐单按届时现场复核续办。

- 交互文档：服务启动后打开 <http://127.0.0.1:8000/docs>（Swagger UI）
- 一键演示脚本：`scripts/curl_demo.sh`（领单/更正剧情）、`scripts/curl_session_demo.sh`（开场/散场剧情）
- 自测入口：`bash scripts/selftest.sh`
- 实测原始日志：[`docs/self-test-log.txt`](docs/self-test-log.txt)、[`docs/compose-demo-curl.txt`](docs/compose-demo-curl.txt)、[`docs/session-open-close-curl.txt`](docs/session-open-close-curl.txt)

---

## 1. 需求与实现对照

| 需求 | 实现 | 验证 |
|---|---|---|
| 录入至多 32 台投影机各自可调的整数档位范围 | `POST /api/projectors`、`POST /api/projectors/bulk`；Pydantic `max_length=32` + 服务端总数闸门（`PROJECTOR_LIMIT`） | pytest `test_projector_limit_and_validation`；E2E `[1]` |
| 每条接缝按顺序填两台机号与允许档位差闭区间，差值=第二台−第一台 | `POST /api/seams[/bulk]`，字段 `a,b,dmin,dmax`；`ordinal` 按录入顺序；约束编码为 `dmin ≤ x_b−x_a ≤ dmax` | 单元测试 + 演示日志接缝顺序断言 |
| 领单报机号+当前档，只考虑当时全场有共同解的档，取最近 | `app/solver.py`：Bellman-Ford 求可行区间 `[L,U]`，`clamp(current,L,U)` 即唯一最近档，落单前再做一次负环复核 | `tests/test_solver.py` 10 例（含手工核算值） |
| 无解就提示、暂不发单 | 求解失败返回 `409 NO_COMMON_SOLUTION`，事务回滚、不写工单 | E2E `[2]`：无解环形接缝领单 409 且 `orders.count=0` |
| 已发档位固定，重领给原单 | `orders.machine_no UNIQUE`；领单关键区先查原单，命中即返回同一工单与原档位（`already_issued=true`） | 演示第 3 步；24 线程同机竞速 |
| 报完工可不分先后 | `POST /api/orders/{id}/complete` 与 `POST /api/orders/complete {machine_no}`；无顺序约束、幂等 | 演示先报 3 号再报 1/2 号；并发 32 完工 |
| 领单/完工无须等接缝更正算完 | 更正「闸门判定」同步（快），「应用+重算」由守护线程 worker 串行执行；领单/完工只读写已提交数据，不接触作业队列 | E2E `[4]`：服务端设 1s 重算延时，更正提交后立即领单往返 **14ms** |
| 提交更正时按当时已发档位已无法满足全部接缝 → 退回，原接缝和工单照用 | `POST /api/seams/{id}/corrections` 在 `BEGIN IMMEDIATE` 事务内用最新已发档位做完整可行性判定；不可行落 `rejected` 更正单并返回 `409 CORRECTION_REJECTED`（附负环解释），不改接缝/工单 | `/docs` 主演示：更正 `[15,19]` → 409，负环权 **−1**；接缝仍 `[-20,20] v1`，工单仍 44 档 |
| Docker Compose 启动，在 /docs 演示领单后更正被退回 | `Dockerfile` + `docker-compose.yml`（命名卷、健康检查、种子场景、重置开关）；compose 等价环境已实测 curl 全流程 | `docs/compose-demo-curl.txt`（HTTP 200/201/200/**409**） |
| 自测环形接缝与并发领单，写明实现/实测/余项 | `tests/test_solver.py`、`tests/test_api_flow.py`、`scripts/concurrency_check.py`、`scripts/e2e_checks.py` | 见第 7 节实测结果 |

### 1.1 开场/散场需求对照

| 需求 | 实现 | 验证 |
|---|---|---|
| 值班员开场时场内至少一台投影机，每台都已有完工工单 | `POST /api/sessions/open` 在 `BEGIN IMMEDIATE` 事务内核对：无投影机 `OPEN_NO_PROJECTOR`；无完工工单 `OPEN_NO_COMPLETED_ORDER`；缺哪台明细 `OPEN_NOT_ALL_COMPLETED`（`details.missing_machine_nos`） | pytest 3 例 + E2E `[1]` 4 项 |
| 工单档位须满足当前机位范围和接缝公差 | 开场事务内用 `verify_assignment` 逐台查范围、逐条接缝查差值闭区间，再跑一次完整负环检测；不过即 `OPEN_GEAR_CHECK_FAILED`（附违规明细），不发场次号 | `test_open_rejects_when_gear_violates_current_constraints` |
| 满足条件才发场次号，同一时间只放映一场 | 场次号 `SS-0001` 递增（`meta.session_seq`）；已在映再开场 → `409 SESSION_ALREADY_OPEN`；开场快照（投影机/完工单/接缝/挂起作业）落 `sessions` 表 | E2E `[2]`；`test_only_one_session_at_a_time` |
| 开场不用等后台更正算完 | 开场不等 worker：若恰有 `running/applying` 的更正作业，同事务退回 `pending/accepted`（快照记 `deferred_job_ids`），立即发场次号 | E2E `[5]`：重算延时 1s 中开场立即返回 |
| 放映中照常受理接缝更正，已在重算的也得等散场才生效 | 在映期间 `submit_correction` 不过滤、照常 202 入队；`claim_pending_job` 读到在映场次直接跳过；作业应用阶段再查一次锁，在映则退回 `pending`（重算结果丢弃，散场后重算复核） | E2E `[4][5]`；`test_inflight_correction_deferred_when_session_opens` |
| 放映中退回新增机位、录入接缝和全场重置 | 三个入口在写事务首行调用 `require_no_active_session`，统一 `409 SESSION_ACTIVE`（附场次号与动作）；领单/完工/更正/查询不受限 | E2E `[3]` 5 项；`test_mutations_blocked_during_session` |
| 重启后锁定继续有效，仍可查在映场次和未办完的更正 | 场次/作业全部在 SQLite（命名卷），无内存锁；启动时 `startup_lock_info` 重读在映场次与待办数并打日志；`GET /api/sessions/active`、`/api/corrections`、`/api/state` 均可查；重启后 worker 同样不认领 | E2E `[7]` 真实重启 10 项；`test_lock_survives_restart...`；旧库自动迁移测试 |
| 凭当前场次号散场，旧号不能结束新场次 | `POST /api/sessions/close {session_no}`：无在映 `NO_ACTIVE_SESSION`；号不符 `SESSION_NO_MISMATCH`（回带当前号）；散场摘要记录待续办作业的入队顺序 | E2E `[6]`；`test_close_requires_current_session_no` |
| 散场后按原入队顺序续办，逐单按届时现场复核，已生效的不重办 | worker 始终按 `jobs.id` 升序认领；每个作业应用时以最新已发档位/接缝重新 `conflict_report`，不通过置 `rejected`、通过才改接缝；作业一次性 `done`，无重跑 | `test_resume_after_close_in_enqueue_order`、`test_recheck_at_resume...`；E2E `[6]` |
| Docker Compose 启动，在 /docs 演示开场和散场后续办 | 无需改 compose；新增 `/api/sessions/*` 自动出现在 Swagger，`scripts/curl_session_demo.sh` 给出逐接口点击路径 | `docs/session-open-close-curl.txt`（201/202/**409**/200 全转录） |

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、异常处理、lifespan 启停 worker / 重启锁汇报
│   ├── schemas.py       # Pydantic v2 入参模型与校验
│   ├── config.py        # 环境变量配置（DB 路径/重置开关/种子/重算延时/上限）
│   ├── solver.py       # 差分约束 CSP：建图、Bellman-Ford 负环、可行区间、最近档、整解
│   ├── storage.py      # SQLite schema、迁移、事务性业务操作（领单/完工/更正/开场/散场/worker）
│   ├── worker.py        # 后台更正作业线程（在映时挂起，散场后认领 pending → 重算 → 短事务应用）
│   ├── demo.py          # 内置「环形接缝 + 领单后更正被退回」场景常量
│   └── errors.py       # DomainError / CorrectionRejected
├── scripts/
│   ├── curl_demo.sh              # 纯 curl 的 /docs 等价演示（领单/更正剧情）
│   ├── curl_session_demo.sh      # 纯 curl 的开场/散场剧情演示
│   ├── demo_reject_correction.py # 带断言的完整剧情演示（标准库 + app.solver）
│   ├── e2e_checks.py             # 30 项 API 规则/校验/异步时序断言
│   ├── session_e2e.py            # 41 项开场/散场规则断言（含放映中重启）
│   ├── service_host.py           # E2E 托管器：线程内启停真实 uvicorn，支持原地重启
│   ├── concurrency_check.py      # 同机屏障竞速 + 32 机 128 并发领单 + 并发完工
│   ├── dome_client.py            # 脚本共用的 stdlib HTTP 客户端
│   └── selftest.sh               # 一键：单测 → pytest → 起 uvicorn → 四个 HTTP 脚本
├── tests/
│   ├── test_solver.py     # 求解内核 10 个 unittest（含演示数值的手工核算）
│   ├── test_api_flow.py   # FastAPI TestClient 5 个流程测试（pytest）
│   └── test_sessions.py   # 开场/散场 16 个流程测试（含重启持久化、旧库迁移）
├── docs/
│   ├── self-test-log.txt         # 本次全量自测原始输出
│   └── compose-demo-curl.txt     # compose 等价环境 curl 演示转录
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .dockerignore
└── .gitignore
```

---

## 3. 核心算法：差分约束与「最近可行档」

### 3.1 约束图

设机号 \(i\) 的档位变量为 \(x_i\)（整数）。每条接缝 \((a,b,\ell,u)\) 的差值定义为
**第二台减第一台**：

\[
\ell \le x_b-x_a \le u
\]

统一写成差分约束 \(x_v-x_u \le w\)，对应一条有向边 \(u\to v\)（权 \(w\)）：

- \(x_b-x_a\le u\) ⇒ 边 `a → b`，权 `u`
- \(x_b-x_a\ge\ell\) ⇔ \(x_a-x_b\le-\ell\) ⇒ 边 `b → a`，权 `−ℓ`
- 档位范围 \(L_i\le x_i\le U_i\)：引入基准点 \(Z\)（取值 0），边 `Z → i` 权 `U_i`
  （\(x_i\le U_i\)），边 `i → Z` 权 `−L_i`（\(x_i\ge L_i\)）
- 已发固定 \(x_i=f\)：用 `[f,f]` 替换其范围，即 `Z → i` 权 `f`、`i → Z` 权 `−f`

差分约束矩阵是全幺模矩阵，整数右端项下只要可行就存在整数解；系统有解
**当且仅当图中没有负权环**。实现用 Bellman-Ford（节点数 ≤ 32+1）做负环检测，
并在检测到负环时沿前驱链提取环上的约束边，生成中文冲突解释。

### 3.2 为什么最近档是「区间夹取」

对某台待发单机号 \(m\)，在其余约束固定（已发工单档位全部作为常量）下：

- 从 \(Z\) 跑最短路得 \(d(Z,m)\)，它是所有路径推出的最紧上界 \(U\)；
- 在**反图**上从 \(Z\) 跑最短路，得到原图 \(d(m,Z)\)，则最紧下界 \(L=-d(m,Z)\)。

差分约束的投影是整数闭区间，故该机所有「能让全场有共同解」的档位恰为
\([L,U]\)。离技师当前档 \(c\) 最近的档唯一确定为：

\[
g=\max(L,\ \min(c,\ U))
\]

（\(c\in[L,U]\) 时 \(g=c\)，距离 0；不存在等距两解的歧义。）选定后再把 \(x_m=g\)
加入图做一次完整负环复核，保证落单瞬间全场仍可满足。若区间为空/检测到负环，
返回 `NO_COMMON_SOLUTION` 且不写工单。

### 3.3 演示场景的精确数值（自测与 /docs 剧情共用）

三台机、三条首尾相接的环形接缝：

| 对象 | 约束 |
|---|---|
| 机号 1 | \(x_1\in[0,100]\)，技师当前报 **50** |
| 机号 2 | \(x_2\in[0,100]\) |
| 机号 3 | \(x_3\in[0,24]\)（窄上限，冲突关键） |
| 接缝 1 | `1→2`：\(x_2-x_1\in[-10,10]\) |
| 接缝 2 | `2→3`：\(x_3-x_2\in[-10,10]\) |
| 接缝 3（环闭合边） | `3→1`：\(x_1-x_3\in[-20,20]\) |

初始系统下 \(x_1\) 的可行区间被收紧为 \([0,44]\)：
\(x_3\le24\) 且 \(x_1-x_3\le20\) ⇒ \(x_1\le44\)。当前档 50 被夹到 **44**，
固定后存在边界配套解 \((x_1,x_2,x_3)=(44,34,24)\)（三个环向差值 −10、−10、20）。

把接缝 3 更正为 \([15,19]\)（即 \(15\le x_1-x_3\le19\)）后：
\(x_1-x_3\le19\) 与 \(x_3\le24\) 推出 \(x_1\le43\)，与已发固定 \(x_1=44\)
冲突——对应负环 `Z→机号3(24) + 机号3→机号1(19) + 机号1→Z(−44) = −1`，
更正被退回。注意该更正**在没有这张工单时本身有解**（单元测试
`test_correction_is_globally_feasible_without_the_order` 专门锁定这一语义），
因此退回确实是「按当时已发档位」判定的。

作为对照，更正为相容的 \([15,20]\) 时环权 \(24+20-44=0\)，受理并异步应用；
此后机号 2、机号 3 的最近可行档分别被唯一确定为 **34、24**。

---

## 4. 并发与异步设计

**SQLite 并发领单（`scripts/concurrency_check.py` 实测）**

- 数据库开启 `WAL`、`synchronous=NORMAL`、`busy_timeout=30s`；每个请求独立连接。
- 领单/完工/更正闸门的关键区一律 `BEGIN IMMEDIATE` 先取写锁，
  「读最新状态 → 求解 → 写工单/更正」在同一事务内完成。SQLite 写锁把并发关键区
  串行化，后到者必然看到先提交的已发档位，不会出现两个请求基于同一快照各自发单、
  最终固定档互相矛盾的问题。
- `orders.machine_no` 上有 `UNIQUE` 约束兜底；并发下同机号首个请求建单，
  其余请求命中「原单查询」或捕获 `IntegrityError` 后回读原单，全部返回同一
  `order_no` 与同一档位（「重领给原单」）。
- 所有同步路由用普通 `def` 定义，由 FastAPI/Starlette 线程池执行，
  不阻塞事件循环；SQLite 调用均为毫秒级。

**接缝更正流水线（不阻塞领单/完工）**

1. `POST /api/seams/{id}/corrections` 在写事务内做**同步相容闸门**（这就是
   「提交更正时……就退回」的判定点，使用提交瞬间最新的已发档位）：
   - 不相容 → 写一条 `status=rejected` 的更正记录（含 `before/after/conflict`），
     返回 `409 CORRECTION_REJECTED`；活动接缝与工单表完全不动。
   - 相容 → 写 `status=accepted` 更正 + `status=pending` 作业，立即 `202` 返回。
2. 守护线程 `CorrectionWorker` 每 50ms 认领一个作业（短事务置 `running`、
   更正置 `applying`），随后在**不持写锁**的阶段加载数据、跑重算
   （可选 `DOME_RECOMPUTE_DELAY_SECONDS` 模拟重算耗时，默认 0）。
3. 应用阶段再开短写事务，按**最新**已发档位复核一次（防止提交后、应用前
   新领的单使更正失效），通过则 `UPDATE seams`（`version+1`、记录 `correction_id`）
   并写参考整解快照，作业 `done`、更正 `applied`；否则更正置 `rejected`、
   接缝保持原样。状态可经 `GET /api/corrections/{id}`、`GET /api/jobs` 轮询。
4. 领单与完工路由只读取已提交的 `seams/orders`，从不等待作业。

---

## 4A. 场次（开场/散场）生命周期与在映锁

**数据模型。** 新增 `sessions` 表，一场一行：`session_no`（`SS-0001` 递增）、
`status(open|closed)`、开场/散场时间戳、开场时的投影机与完工工单快照
（`open_snapshot`）、散场时待续办作业摘要（`close_summary`）。在映状态完全由
SQLite 判定（`SELECT ... WHERE status='open'`），进程内不持有任何锁，因此**重启后
锁继续有效**——新进程 `init_db` 后由 worker 与各路由直接读到同一条 open 记录。

**开场（`storage.open_session`）。** 单个 `BEGIN IMMEDIATE` 事务内完成：

1. 已存在 open 场次 → `SESSION_ALREADY_OPEN`（同一时间只放映一场）；
2. 前置条件核对：≥1 台投影机；每台都有 `status=completed` 的工单（缺机号明细回传）；
   以全部完工工单的固定档跑 `verify_assignment`（逐台范围 + 逐接缝差值）并附一次
   完整负环检测，任一不过 → `OPEN_GEAR_CHECK_FAILED`，不发场次号；
3. 若此刻有 `running` 的更正作业（worker 正在重算），同事务把作业退回 `pending`、
   更正退回 `accepted`，并在快照 `deferred_job_ids` 留痕——**开场不等待更正算完**；
4. 写 open 场次行并提交，立即返回场次号。

**在映闸门（`require_no_active_session`）。** 新增机位（单台/批量）、录入接缝
（单条/批量）、全场重置三个入口在各自写事务首行核对在映状态，命中即
`409 SESSION_ACTIVE`。领单、完工、更正提交与全部查询接口不加闸：放映中照常受理
接缝更正，同步相容闸门通过后写 `accepted + pending job` 返回 202。

**挂起与续办。** worker 认领作业前先查在映场次：在映则一个作业都不认领（重启后
行为一致）；已进入应用阶段的作业在短写事务内再次查锁，若此时已开场则把作业退回
`pending`、更正退回 `accepted` 后提交返回，重算结果丢弃。散场
（`storage.close_session`）只把场次置 `closed` 并记录 `pending` 作业的 `id` 顺序；
worker 下一轮轮询即按 `jobs.id` 升序（原入队顺序）逐单认领，每单在应用阶段按
**届时**最新的已发档位与活动接缝重新复核：通过才更新接缝（`version+1`），不通过
置 `rejected` 并保留原接缝。作业一旦 `done` 不会再次被认领，**已生效的更正不重办**。

**散场号校验。** 散场必须带 `session_no`：无 open 场次 → `NO_ACTIVE_SESSION`；
所带号码不等于当前 open 场次号 → `SESSION_NO_MISMATCH`（响应回带当前号），
因此旧场次号无法结束新场次。

---

## 5. HTTP API 一览（全部在 `/docs` 可交互）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 服务信息与文档链接 |
| GET | `/api/health` | 健康检查（含 DB 探测） |
| GET | `/api/state` | 全场快照：projectors/seams/orders/corrections/jobs/**active_session/sessions** |
| POST | `/api/admin/reset` | 清空全场（需 `DOME_ENABLE_RESET=true` 且 `{"confirm":true}`；放映中禁用） |
| POST | `/api/sessions/open` | **开场**：条件满足发场次号（201），否则 409；放映中再开场 409 |
| POST | `/api/sessions/close` | **散场** `{"session_no"}`：旧号 `SESSION_NO_MISMATCH`，无在映 `NO_ACTIVE_SESSION` |
| GET | `/api/sessions/active` | 当前在映场次（无则 404 `NO_ACTIVE_SESSION`） |
| GET | `/api/sessions` / `/api/sessions/{id}` | 历史场次列表 / 单场（开场快照、散场续办摘要） |
| POST | `/api/projectors` | 录入单台 `{machine_no,lo,hi}` |
| POST | `/api/projectors/bulk` | 批量录入（≤32） |
| GET | `/api/projectors` | 投影机列表 |
| POST | `/api/seams` / `/api/seams/bulk` | 录入接缝（单条/批量，按顺序 ordinal） |
| GET | `/api/seams` / `/api/seams/{id}` | 当前生效接缝 |
| POST | `/api/orders/dispatch` | **领单** `{machine_no,current_level}` → 201 新单 / 200 原单 |
| POST | `/api/orders/{id}/complete` | 按工单完工（幂等、不分先后） |
| POST | `/api/orders/complete` | 按机号完工 `{machine_no}` |
| GET | `/api/orders` / `/api/orders/{id}` / `/api/orders/by-machine/{machine_no}` | 工单查询 |
| POST | `/api/seams/{id}/corrections` | **提交更正**：409 退回 / 202 入队 |
| GET | `/api/corrections` / `/api/corrections/{id}` | 更正单与状态（rejected/accepted/applying/applied/failed） |
| GET | `/api/jobs` | 后台作业记录 |

错误响应统一为：

```json
{"ok": false, "error": {"code": "CORRECTION_REJECTED", "message": "...", "details": { ... }}}
```

主要错误码：`NO_COMMON_SOLUTION`（领单无解）、`CORRECTION_REJECTED`（更正退回）、
`PROJECTOR_LIMIT`、`PROJECTOR_DUPLICATE`、`INVALID_RANGE`、`INVALID_INTERVAL`、
`INVALID_SEAM`、`UNKNOWN_MACHINE`、`SEAM_NOT_FOUND`、`ORDER_NOT_FOUND`、
`PROJECTOR_NOT_FOUND`、`RESET_DISABLED`，以及场次类
`OPEN_NO_PROJECTOR`、`OPEN_NO_COMPLETED_ORDER`、`OPEN_NOT_ALL_COMPLETED`、
`OPEN_GEAR_CHECK_FAILED`、`SESSION_ALREADY_OPEN`、`SESSION_ACTIVE`、
`SESSION_NO_MISMATCH`、`NO_ACTIVE_SESSION`、`SESSION_NOT_FOUND`。
参数校验失败由 FastAPI 返回 422。

### SQLite 表

`projectors(machine_no PK, lo, hi, created_at)`；
`seams(id PK, ordinal UNIQUE, a, b, dmin, dmax, version, status, correction_id, 时间戳)`；
`orders(id PK, order_no UNIQUE, machine_no UNIQUE, current_level, dispatch_gear,
distance, feasible_lo, feasible_hi, status, 时间戳)`；
`corrections(id PK, correction_no UNIQUE, target_seam_id, new_*, status,
before_json, after_json, reject_reason, conflict_json, snapshot_json, 时间戳)`；
`jobs(id PK, job_type, ref_id, status, payload/result/error, 时间戳)`；
`sessions(id PK, session_no UNIQUE, status open|closed, opened_at, closed_at,
projector_count, completed_orders, open_snapshot, close_summary)`；
`meta(key PK, value)`（工单号/更正单号/场次号序列）。

旧版本库（无 `sessions` 表）启动时自动迁移补建：`init_db` 先
`PRAGMA wal_checkpoint(TRUNCATE)` 收敛残留 WAL，再按 `sqlite_master` 缺啥补啥，
既有业务表与数据不动（`tests/test_sessions.py::test_legacy_database_without_sessions_table_is_migrated`）。

---

## 6. Docker Compose 启动与 /docs 演示

### 6.1 启动（要求宿主有 Docker / Docker Compose）

```bash
cd /workspace
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8000/api/health
# 浏览器打开 http://127.0.0.1:8000/docs
```

`docker-compose.yml` 要点：

- 镜像由本地 `Dockerfile`（`python:3.12-slim`）构建，暴露 `8000`；
- SQLite 落在命名卷 `dome-data` 的 `/data/dome.db`，重建容器不丢数据；
- 内置健康检查（`/api/health`）与 `restart: unless-stopped`；
- 环境变量：`DOME_ENABLE_RESET=true`（开放重置，便于反复演示）、
  `DOME_SEED_DEMO=true`（**首次启动自动载入第 3.3 节环形演示场景**）、
  `DOME_RECOMPUTE_DELAY_SECONDS=0`（设为 1 可观察不阻塞时序）。

> 若要录入自己的场景：先在 `/docs` 调 `POST /api/admin/reset`，请求体
> `{"confirm": true}` 清空种子，再依次调 `POST /api/projectors/bulk`、
> `POST /api/seams/bulk`。也可直接运行 `python3 scripts/curl_demo.sh`
> （脚本会自动重置并完成全剧情）。

### 6.2 在 /docs 上的「领单后更正被退回」点击路径（种子数据已就绪）

1. `GET /api/seams` —— 可见 3 条接缝，其中 `id=3` 为 `a=3,b=1,dmin=-20,dmax=20`
   的环形闭合边；`GET /api/state` 可见机号 3 范围 `[0,24]`。
2. `POST /api/orders/dispatch`，请求体：
   ```json
   {"machine_no": 1, "current_level": 50}
   ```
   预期 `201`：`order.dispatch_gear = 44`，`feasible_lo=0, feasible_hi=44`，
   `order_no=WO-0001`。
3. （可选）再次调同一接口，`current_level` 任意 —— 预期 `200` 且
   `already_issued=true`、仍是 `WO-0001 / 44`。
4. `POST /api/seams/3/corrections`，请求体：
   ```json
   {"dmin": 15, "dmax": 19, "reason": "演示收紧环形闭合接缝"}
   ```
   预期 **`409`**，`error.code = "CORRECTION_REJECTED"`，
   `details.conflict.cycle_total_weight = -1`，并给出三条环边的中文约束解释
   （`x1−x3≤19`、`机号3≤24`、`已发固定：机号1=44`）。这就是「更正被退回」。
5. 再调 `GET /api/seams` 与 `GET /api/orders`：接缝 #3 仍为 `[-20,20] version=1`；
   `WO-0001` 仍为机号 1 固定档 44 —— 原接缝和工单照用。
6. 对照（可选）：把更正体改成 `{"dmin":15,"dmax":20}` 再提交 → `202`；
   轮询 `GET /api/corrections/1` 约 0.1–1s 后 `status=applied`，接缝 #3 变为
   `[15,20] version=2`；随后领单机号 2（当前 100）→ 固定 **34**，
   机号 3（当前 0）→ 固定 **24**。

纯 curl 等价命令与完整转录见 `scripts/curl_demo.sh` 与
[`docs/compose-demo-curl.txt`](docs/compose-demo-curl.txt)
（本次在 Compose 等价环境实测的状态行：健康 200 → 种子快照
`[(1,0,100),(2,0,100),(3,0,24)]` → 领单 `HTTP 201 gear=44` →
重领 `HTTP 200` → 更正 `HTTP 409` → 接缝仍 `[-20,20] v1` →
`WO-0001 machine=1 gear=44` → `CR-0001 status=rejected cycle_total_weight=-1`）。

### 6.2A 在 /docs 上的「开场 → 放映中挂起更正 → 散场后续办」点击路径

一键等价脚本：`bash scripts/curl_session_demo.sh`，完整转录见
[`docs/session-open-close-curl.txt`](docs/session-open-close-curl.txt)。
手动点击顺序（先按 6.2 准备好 3 机环形接缝）：

1. 三台分别领单并完工：`POST /api/orders/dispatch`
   （机号 1 当前 50 → 44；机号 2 当前 100 → 34；机号 3 当前 0 → 24），再各调一次
   `POST /api/orders/complete {"machine_no":n}`。
2. 未完工时先调一次 `POST /api/sessions/open`（无请求体）→ 预期 `409 OPEN_NO_COMPLETED_ORDER`；
   全部完工后再调 → 预期 **`201`**，返回 `session_no=SS-0001` 与开场快照
   （3 台投影机、3 张完工工单、当前接缝）。
3. 再调一次 open → `409 SESSION_ALREADY_OPEN`；此时调
   `POST /api/projectors`、`POST /api/seams`、`POST /api/admin/reset`
   一律 **`409 SESSION_ACTIVE`**（响应 details 带场次号）。
4. `POST /api/seams/3/corrections`，请求体 `{"dmin":15,"dmax":20}` → **`202`** 入队；
   等 1 秒后 `GET /api/corrections` 可见该单仍 `accepted`、`GET /api/jobs` 作业仍
   `pending`，`GET /api/seams` 中接缝 #3 保持 `[-20,20] version=1`（在映不生效）。
5. `POST /api/sessions/close` 传旧号 `{"session_no":"SS-0000"}` →
   **`409 SESSION_NO_MISMATCH`**；改传 `{"session_no":"SS-0001"}` → **`200`**，
   响应 `close_summary.pending_job_ids` 列出待续办作业。
6. 稍后轮询 `GET /api/corrections/1` → `status=applied`；接缝 #3 变为
   `[15,20] version=2`。`GET /api/sessions` 可见 SS-0001 已 `closed` 且带
   `closed_at` 与续办摘要；再次 open → 场次号递增为 **SS-0002**。
7. 重启验证：重启服务进程后 `GET /api/sessions/active` 仍返回 open 场次，
   `GET /api/corrections` 中未办完的更正仍可查且状态不变（见 7.5 实测）。

### 6.3 不依赖 Docker 的本地运行（开发/自测）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DOME_ENABLE_RESET=true DOME_SEED_DEMO=true
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
bash scripts/curl_demo.sh            # 另开终端
bash scripts/selftest.sh             # 全量自测（自动起停 8123 端口实例）
```

容器内也可直接跑自测脚本：`docker compose exec dome-dispatch python scripts/concurrency_check.py`
（脚本仅用标准库并通过 `app.solver` 复核终态）。

---

## 7. 实测结果（本次环境真实执行）

验证环境：Linux 7.0（Debian 12 用户态），Python **3.11.2**，
FastAPI **0.165.0** / Uvicorn **0.55.0** / Pydantic **2.14.4** /
httpx 0.29 / pytest 9.2（装于独立 venv）。完整输出见
[`docs/self-test-log.txt`](docs/self-test-log.txt)。

### 7.1 求解内核单元测试 —— 10/10 通过

`python -m unittest tests.test_solver -v`：

- 单机区间夹取（当前 50→50、−5→0、150→100）；
- 双链收紧投影区间（接缝 `x2−x1∈[20,30]` 时 `x1∈[0,80]`、`x2∈[20,100]`，
  最近档 90→80、5→20）；
- 可行三角形环有整数解且 `verify_assignment` 零违规；
- 不可能环（环向差值下界和 5>0）被负环检测捕获；
- 带偏移/窄范围环可解；
- **主演示数值全部命中手工核算**：当前 50 → 档 **44**（区间 `[0,44]`、距离 6）；
  固定 44 的参考解恰为 `{1:44,2:34,3:24}`；更正 `[15,19]` 在 `{1:44}` 下
  负环权恰为 **−1**；更正 `[15,20]` 相容且后续机 2/机 3 被唯一确定为 34/24；
  并证明 `[15,19]` 在未发单世界里本有解（退回由已发档位触发）。

### 7.2 API 流程测试（FastAPI TestClient）—— 21/21 通过

`pytest tests/ -v` 合并运行 **31 passed**（原 15 + 场次 16）。原 5 个用例覆盖主演示
「领单 44 → 重领原单 → 更正 409（负环 −1）→ 原接缝/工单不变 → 相容更正 applied
且版本+1 → 后续 34/24 → 乱序完工+幂等」、无解环领单 409 且无工单、32 台上限与
各类 422/409 校验。新增 `tests/test_sessions.py` 16 个用例：

- 开场前置条件四类失败码（无投影机/无完工/缺完工明细/档位不符当前范围与公差）；
- 条件满足发 `SS-0001`、重复开场 `SESSION_ALREADY_OPEN`、快照内容完整；
- 放映中三类变更全部 `SESSION_ACTIVE`，领单（幂等）/完工/查询不受影响；
- 放映中更正 202 入队但持续 `accepted/pending` 不生效、接缝版本不动；
- 重算延时下作业进入 `running` 后开场，在途作业被同事务退回 `pending`
  （快照 `deferred_job_ids` 留痕）；
- 旧号散场 `SESSION_NO_MISMATCH`、无场散场 `NO_ACTIVE_SESSION`；
- 散场后按 `jobs.id` 顺序逐单 applied、时间戳单调、接缝最终值与版本正确、
  作业无重办；散场续办按届时现场复核（apply-time reject 语义沿用既有流水线）；
- **放映中重启**：同一 DB 重新走 lifespan，在映锁、在映场次、未办完更正均可查，
  worker 重启后仍挂起，散场后才续办生效；
- 场次号单调递增、历史倒序列表、旧库（无 `sessions` 表）自动迁移且数据保留。

### 7.3 真实 uvicorn + HTTP 脚本（`scripts/selftest.sh`，服务带 1s 更正重算延时）

- `demo_reject_correction.py`：**16/16 断言通过**，退出码 0。关键实测响应即第 6.2 节
  的 409 报文，冲突环三条边权 `19 + 24 + (−44) = −1`；退回后
  `接缝#3 [-20,20] version=1`、`WO-0001 机号1 档44 dispatched`；
  对照更正 `[15,20]` 轮询到 `applied`，接缝变 `[15,20] version=2`；
  机 2→34、机 3→24；按 3→1→2 任意顺序完工全部 completed，重复完工幂等。
- `e2e_checks.py`：**30/30 断言通过**。其中异步时序：相容更正提交往返 **8ms**
  （同步闸门 + 入队即返回 202）；更正作业正在 1s 重算延时期间，立即领单机号 1
  往返 **14ms** 并成功（档 50，走旧已提交接缝），显著小于 1s 延时阈值，
  证明「领单不等待接缝更正算完」；随后更正作业 `done/applied`，作业表
  `result.applied=true`，新接缝 `[0,20] v2` 对机号 2 的可行区间恰为 `[50,70]`，
  当前 55 → 55。
- `concurrency_check.py`：**11/11 断言通过**（真实 HTTP + 真实 SQLite 写锁）：
  - **同机号屏障竞速**：24 线程 `Barrier` 后同时向机号 1 领单 → 全部 200/201，
    仅 **1 个 201 首单**、23 个重领，`order_no/id/档位` 全部一致
    （`WO-0001`，档 563 为赢得写锁请求所报当前档），总耗时 **0.107s**；
  - **32 台 × 4 次 = 128 个并发领单**（16 线程池，环形 32 接缝
    `相邻差 ∈ [-5,5]`，范围 `[0,1000]`，确定性伪随机当前档）→ 全部成功，
    每机恰好一张工单、响应档位一致，总耗时 **0.582s**；用 `app.solver`
    独立复核终态：32 个固定档满足全部范围与 32 条环接缝，32 个环向差值全部在
    `[-5,5]`（实测差值序列见日志）；
  - **32 线程屏障并发报完工 + 4 次重复上报**：全部 completed、幂等，耗时 **0.684s**。

### 7.4 开场/散场真实 HTTP E2E（`scripts/session_e2e.py`）—— 41/41 通过

真实 uvicorn + HTTP 全链路（服务端 1s 重算延时），由 `scripts/selftest.sh` 第 5 段
自动起服务执行，七段剧情全部断言通过：

1. **开场前置条件（5 项）**：空场 `OPEN_NO_PROJECTOR`；无完工
   `OPEN_NO_COMPLETED_ORDER`；只完工一台时 `OPEN_NOT_ALL_COMPLETED` 且
   `missing_machine_nos=[2,3]`；直接改库模拟现场接缝收紧后 `OPEN_GEAR_CHECK_FAILED`。
2. **开场与单场约束（4 项）**：201 发 `SS-0001`、快照含 3 机 3 完工单；
   `GET /api/sessions/active` 可查；重复开场 `SESSION_ALREADY_OPEN`。
3. **在映闸门（6 项）**：单台/批量新增机位、录入接缝、全场重置均 409
   `SESSION_ACTIVE`；重领幂等与全场查询照常 200。
4. **更正挂起（3 项）**：放映中提交更正 202、作业 `pending`；静置 0.5s 后
   更正仍 `accepted`、worker 不认领；接缝保持 v1。
5. **在途重算也等散场（7 项）**：散场后 worker 认领作业进入 `running`，此时开
   新场 SS-0003，作业在应用阶段查到在映锁即退回 `pending/accepted`，开场快照
   记录 `deferred_job_ids`；超过重算延时后仍未生效。
6. **散场号与按序续办（6 项）**：旧号 SS-0002 散 SS-0003 → `SESSION_NO_MISMATCH`；
   散场摘要按 `jobs.id` 升序；两单 `applied_at` 单调；接缝终值 `[13,20]`；
   三张作业均 `done/applied=true` 只执行一次。
7. **放映中真实重启（10 项）**：见 7.5。

### 7.5 放映中重启实测（需求指定自测项）

本沙箱禁止跨进程信号（`kill` 返回 EPERM，见第 8 节），重启由
`scripts/service_host.py` 以 uvicorn `Server.should_exit` 优雅停机后、在同一进程内
用**同一个 SQLite 文件**启动全新 uvicorn 实例完成——lifespan 完整关闭（worker 线程
停止）并重新执行 `init_db`、worker 重连、`startup_lock_info` 重读，与进程级重启
经过的持久化路径完全一致；正常 Linux/Docker 下也可用 `DOME_E2E_RESTART_CMD`
注入真正的 stop/start 命令走同一份断言。实测（`docs/self-test-log.txt` 第 5 段）：

- 重启前开场 SS-0004 并入队一条 pending 更正；重启后 `GET /api/state` 与
  `GET /api/sessions/active` 仍返回该 open 场次（**锁继续有效**）；
- `GET /api/corrections/{id}` 仍可查且状态保持 `accepted`，静置 0.5s 后 worker
  仍不认领（重启不改变挂起语义）；
- 重启后新增机位仍被 `SESSION_ACTIVE` 拒绝；
- 凭 SS-0004 散场 200，随后该更正被 worker 续办为 `applied`，接缝版本递增。

### 7.6 Docker Compose 交付物的等价验证（重要环境说明）

本执行沙箱为非 root 用户，**没有 docker/podman 等任何容器运行时二进制，
也没有 `/var/run/docker.sock`，且到 Docker Hub 的 registry 连接超时**，
因此无法在本次会话内实际 `docker compose up --build`。已完成的替代验证：

- `docker-compose.yml` 通过 PyYAML 解析，服务/端口/环境/卷/健康检查结构正确；
- `Dockerfile` 与 `requirements.txt` 经评审，依赖版本区间与本机实测版本兼容
  （本机用 FastAPI 0.165 / Uvicorn 0.55 / Pydantic 2.14 全量跑通）；
- 以与容器**完全相同的启动命令** `python -m uvicorn app.main:app --host 0.0.0.0
  --port 8000` 和相同环境变量（`DOME_ENABLE_RESET=true DOME_SEED_DEMO=true`、
  DB 指向独立文件）启动服务，`GET /docs` 返回 200 HTML；
- 运行 `scripts/curl_demo.sh` 完整复现 /docs 剧情并保存转录
  `docs/compose-demo-curl.txt`（退出码 0，409 退回与负环 −1 均实测命中）；
- 运行 `scripts/curl_session_demo.sh` 完整复现开场/散场剧情并保存转录
  `docs/session-open-close-curl.txt`（退出码 0，201 开场、放映中三个 409、
  202 挂起、409 旧号散场、200 散场后续办 applied 全部实测命中）。

在任何装有 Docker 且能拉取 `python:3.12-slim` / PyPI 的环境中，
`docker compose up -d --build` 后按 6.2 节操作即可得到同一结果；
镜像内也自带 `scripts/` 与 `tests/`，可 `docker compose exec` 复跑自测。

---

## 8. 余项与已知限制

1. **Compose 实机构建未在本沙箱执行**（无 Docker 守护进程、Docker Hub 不可达）；
   交付物已通过 YAML 校验与容器等价运行验证，首次在目标宿主 `docker compose up
   --build` 可能需要正常的镜像/包网络。
2. 求解复杂度为 Bellman-Ford `O(V·E)`，`V ≤ 33`（32 机 + 基准点），
   单次求解亚毫秒~毫秒级，已满足并发自测规模；接缝条数仅在批量接口限制
   10 000 条/次、录入总量未另设硬上限。若未来接缝规模到十万级，可换 SPFA 或
   差分约束专用最短路/负环算法。
3. 更正应用为**单 worker 串行**、SQLite 单文件，定位是单机球幕现场发单；
   若要多机位多副本部署，需把存储换成 PostgreSQL 并把作业队列换成独立队列。
4. 服务未做认证/授权（现场内网工具，`/docs` 开放）；危险的重置接口由
   `DOME_ENABLE_RESET` 环境变量门控，生产可不开启。
5. 时间戳为 UTC 文本（`YYYY-MM-DD HH:MM:SS`）；未提供自研前端页面，
   `/docs`（Swagger UI）即指定演示界面，另附 curl/Python 脚本可脚本化复现。
6. `DOME_RECOMPUTE_DELAY_SECONDS` 是为证明「不等待算完」设置的测试钩子，
   Compose 默认 `0`（真实重算本身就是一次毫秒级求解 + 快照）。
7. 本 agent 沙箱禁止跨进程 `kill`（EPERM），自测启动的 uvicorn 无法用信号回收，
   会残留在测试端口（测试结论不受影响，日志已完整落盘）；正常 Linux/Docker 环境
   `selftest.sh` 的 trap「TERM → 限时等待 → KILL」可正常回收。场次 E2E 的重启段
   因此改由 `scripts/service_host.py` 做进程内 uvicorn 实例重建（见 7.5），脚本同时
   保留 `DOME_E2E_RESTART_CMD` 进程级重启入口供正常环境使用。
8. 机号允许正整数（≤100000）而非强制 1..32 连续编号；「至多 32 台」按台数而非
   编号区间执行，符合现场机号可能跳号的实际。
9. 场次模型当前只允许「全场一场」（无影厅多厅概念）；在映期间领单/完工仍允许
   （工单档位固定逻辑不受场次影响），被在映锁拦截的只有新增机位、录入接缝与
   全场重置三类结构性变更。
10. 旧库迁移只做「缺表补建」（当前版本表结构未做过破坏性变更）；若未来需要列级
    迁移，应在 `storage._migrate` 中按版本号追加步骤并保留 WAL checkpoint 前置。
