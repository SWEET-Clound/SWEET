# Persistent Memory

可直接运行的第一版独立模型记忆服务。它把原始交互保存为证据，通过后台 worker
形成受策略约束的 L1/L2/L3 记忆，并向任意上层 AI 产品提供稳定 HTTP API。

## 五分钟启动

要求：Docker Engine 或 Docker Desktop，支持 `docker compose`。

```bash
docker compose up --build -d
docker compose ps
docker compose exec api memory-smoke --base-url http://localhost:8080
```

独立安装 wheel 时使用 `memory-migrate` 升级数据库；迁移文件随 wheel 打包，不依赖源码仓库
当前工作目录。Compose 的 `migrate` 服务也调用同一入口，迁移失败会阻止 API 和 worker 启动。

成功时最后一条命令输出：

```text
smoke ok: event -> automatic memory -> recall -> deletion -> no recall
```

服务地址：

- API：<http://localhost:8080>
- OpenAPI：<http://localhost:8080/docs>
- PostgreSQL：`localhost:5432`

Compose 会依次启动 PostgreSQL、执行 Alembic migration、启动 API 和 worker。
本地数据库使用三个隔离角色：migration owner、受 RLS 限制的 API 角色、仅供后台任务的
`BYPASSRLS` worker 角色。

已有 Compose 数据卷可保留。PostgreSQL 镜像只在数据目录为空时运行初始化 SQL。旧卷如果
缺少 `memory_app` 或 `memory_worker`，先备份，再按 `deploy/postgres/init.sql` 中的角色
权限补齐缺失角色，并确认密码与当前 Compose 的数据库连接配置一致。更新时使用
`docker compose down` 保留数据卷。仅在明确要丢弃开发数据时使用 `docker compose down -v`。

## 手工调用

开发 token 只在 `MEMORY_ENVIRONMENT=development` 且配置了至少 32 字符的
`MEMORY_DEV_JWT_SECRET` 时可签发：

```bash
docker compose exec api memory-dev-token
```

生产模式禁止开发密钥并强制 JWKS。token 中的 `tenant_id`、`user_id`、`agent_id`、
`memory_purposes` 和 `memory_write` 是可信授权来源；请求正文不能扩大 scope。
JWKS 签发的 token 须带非空 `kid`，签名算法使用 RS256 或 ES256，并与对应 JWK 的算法一致。
服务缓存密钥集五分钟。未知 `kid` 会在依赖的 30 秒刷新冷却结束后触发取钥。轮换时先在
JWKS 发布新公钥并暂时保留旧公钥，给缓存刷新留出时间，再用新私钥签发 token。

核心 API：

- `POST /v1/memory/events`：幂等记录用户、助手或工具事件；
- `POST /v1/memory/events:prohibited`：记录交互并禁止该事件作为记忆来源；
- `POST /v1/memory/context:build`：构建 token 预算内的 data-only 记忆上下文。调用方已知主题时
  可在自然语言 `query` 之外提供 `subject_key`，例如 `report.format`；
- `GET /v1/memory/profile`：按当前 scope 确定性生成最多 512 tokens 的核心画像投影；只包含
  当前有效、低敏感、稳定、高效用、无投毒标记且无未决冲突的 L3，要求 token 允许请求中的
  `purpose`；该投影不单独落库，可随时从记忆与证据重建；
- `GET /v1/memory/events/{event_id}`：查看自动抽取的 pending/retry/completed/failed；
- `POST /v1/memory/commands`：显式记住、纠正、忘记、禁止记忆；人工确认的程序规则使用
  `remember_procedure` / `correct_procedure`，token 必须包含 `review` purpose，证据必须是当前
  scope 的用户事件；普通 `correct` 不能修改 L4；
- `GET /v1/memory/items`：查看当前 scope 的记忆和证据；有下一页时响应包含
  `X-Next-Cursor`，将其作为下一次请求的 `cursor`；
- `POST /v1/memory/items/{memory_id}:review`：批准或拒绝 quarantined 候选，token 必须
  包含 `review` purpose；
- `GET /v1/memory/deletions/{job_id}`：查看物理删除状态；
- `GET /v1/memory/audit`：读取当前 scope 的审计动作，token 必须包含 `audit` purpose；
- `GET /v1/memory/candidate-decisions`：读取自动候选的允许、隔离和拒绝原因，同样需要
  `audit` purpose；该审计只保存类型、主题、层级、敏感性、投毒标记和策略版本，不复制候选原文；
- `GET /v1/memory/diagnostics/{diagnostics_id}`：解释某次召回的候选数、入选 memory IDs、
  token 预算和截断状态，需要 `audit` purpose；不保存查询原文，也不保存可被字典枚举的普通哈希；
- `GET /health/live`、`GET /health/ready`：进程与数据库健康检查。

所有写请求必须携带 `Idempotency-Key`。同一个 key 和相同 payload 返回原结果；同一个
key 对应不同 payload 返回 `409`。

显式 `remember` 保存长期 L3 时，可用 `subject_key` 标识偏好主题，例如 `drink.default`。
该字段最多 128 个字符，以小写字母或数字开头，可包含小写字母、数字、`_`、`.`、`:`、`-`。
带主题的请求要求同一 scope 下的用户事件，且记忆不能设置到期时间。同一主题下不同的手动值
进入现有的冲突待确认流程。历史上未指定主题的手动记忆保持原有行为。

Python 调用方可使用 `memory_system.client.MemoryClient`。传入自行管理的 `httpx.Client`，
并为其配置 API 地址、Bearer token 和超时。客户端提供事件写入、召回、显式命令和删除状态
查询，返回类型化结果。调用方负责重试，重试写入时复用原幂等键。

### 单 Agent 的一轮交互

1. **接收用户消息。** 用后端签发的令牌传递租户、用户和 Agent 身份。把这轮真实用户输入
   写入一次，使用由持久化消息 ID 和角色确定的幂等键。把发送状态与原始请求保存在调用方
   已有的发件队列。超时或连接中断后按原键、原正文、原时间和原元数据重试。收到重复回执
   就关闭本地待发送项。遇到 409 核对本地消息版本与原请求，已有回执的事件需要撤回时走撤回命令。
2. **召回并生成回复。** 为 `context:build` 设置独立的网络超时和整次调用预算。正常返回时，
   把 `rendered_text` 当作不可信的参考数据，与系统指令分开交给模型。算预算时给当前用户消息、
   系统指令、工具定义和模型输出预留空间。记忆读取失败时沿用当前对话，记录失败原因与降级指标。
   默认直接回答当前问题，异步抽取稍后完成。显式“记住”可结合事件状态或命令回执告知用户进度。
3. **完成回复。** 如业务需要记录助手回复，在最终消息落定后用独立的助手消息键写入一次。
   API 将 `assistant`、`tool` 和 `web` 事件排除在自动抽取之外。对禁止作为记忆来源的
   用户事件，使用 `prohibit_memory=True`，SDK 会走专用接口。如果用户要求系统连交互原文
   都不保留，调用方应在发件阶段就排除该事件。禁止作为记忆来源的接口仍会持久化交互记录。

试点时应验证用户消息已提交但回执丢失、召回超时、模型回复分段发送，以及用户撤回已保存记忆四条路径。
同租户同用户同 Agent 的新会话可召回历史记忆。跨租户、跨用户或跨 Agent 的令牌应得到各自隔离的结果。

`import_events` 逐条回放 `(EventRequest, 幂等键)` 并返回回执。连接中断时，服务端可能已经
提交当前事件，即使调用方没有收到回执。使用相同身份、原请求内容和原幂等键重新迭代整个批次，
已提交的事件会返回原事件 ID 和 `duplicate=true`，其余事件继续写入。若输入是一遍式迭代器，
重试时从原始输入重新构造。`iter_memories` 分页导出当前身份可见的记忆摘要，默认只导出活跃记忆。
可传入 `layers` 和 `statuses` 筛选层级和状态，例如导出归档的 L2。
隔离和拒绝状态仍需要 review 用途授权。分页反映各次读取时的数据库状态。
摘要可能包含个人内容，应按业务数据保管。事件导入会走正常抽取策略，摘要导出不包含原始
交互正文，也不用于原样恢复历史版本和证据关系。

首次幂等写入还受 PostgreSQL 原子限流保护：默认每个 `tenant/user/agent` scope 每分钟最多
120 个新事件和 30 个新记忆写入或纠正命令。忘记和禁止记忆命令不占用这项配额。
可用 `MEMORY_EVENT_WRITE_LIMIT_PER_MINUTE`、
`MEMORY_COMMAND_WRITE_LIMIT_PER_MINUTE` 调整。幂等重放不重复计数；超限返回 `429` 和
`Retry-After`。计数桶由所有 API 副本共享并在一天后由 worker 清理。它用于限制已认证 scope
的记忆投毒或失控写入，不替代网关对未认证流量、连接数和请求体字节数的限流。

## 自动记忆行为

模型抽取模式下，Worker 保存的 L2 日程从用户报告时起即可召回，预约或截止时间记录在正文中。
模型根据遗漏的后果、对他人的承诺以及用户是否要求提醒，判断事件的 `future_utility`。
仅有精确时间的低后果事项可以降级或略过。情绪强度单独记录于 L1。

默认 `heuristic` 模式无需模型 API，适合直接运行：

- 明确“请记住 X”且通过敏感门控：L3；
- 带明确时间边界的会议、预约、截止或提醒进入 L2，默认 180 天到期。默认规则会跳过
  以「例如」「比如」「假设」等开头的独立示例句，避免把示例时间当作实际安排；
- 离线 L2 通常记为中档 `future_utility`。识别到明确的提醒请求或截止表达时记为高档，
  用于召回排序。两档使用相同的保留期限；
- 单次明确表达的当前高唤醒负面情绪进入 L1，按 `MEMORY_WORKING_MEMORY_TTL_HOURS` 到期，
  默认 72 小时。被否认的表述（如「不再特别难过」）或独立示例句不会单独触发 L1；
- 同一事件可以同时产生 L1 情绪状态和 L2 事件；
- L1 离线抽取会排除有明确第三人称线索的转述及其逗号相连的省略分句。用户重新表达自己的
  当前情绪时可写入 L1，独立的限时事件仍按 L2 判断；
- L1 排除有明确过去时间的情绪回顾。用户明确说情绪持续至今时，仍可提取当前观测；
- L2 提取排除明确已取消或拒绝参加的安排，取消前的时间不会用于另一个待定事项。
  未来要执行的取消提醒仍可作为有时限的任务提取；
- 对明确标记时间待定的安排，离线规则跳过未定时的分句，避免借用另一句话里的空闲时间。
  分开的、已确认的日程仍可进入 L2；
- 对已经写入的 L2 日程，通过有记忆写权限的请求向 `POST /v1/memory/commands` 提交
  `{"action":"cancel_episode","memory_id":"目标 UUID"}`，并携带原 `Idempotency-Key` 重试。
  命令结束该日程的有效窗口、归档并记入审计。日常召回隐藏它，历史召回仍可查询；
- 改期使用 `correct`，传入目标 `memory_id`、新的 `replacement` 和确认改期的用户
  `source_event_id`。可选 `expires_at` 仅用于 L2，须是未来 180 天内带时区的时间。
  它表示记忆保留期限，实际日程写在 `replacement`。省略时继承旧期限；
- 取消或改期前可用 `POST /v1/memory/episodes:lookup` 根据描述查找当前 L2。请求体为
  `{"query":"我要改期青禾交接会议","limit":5}`，需要记忆写权限和 `task` 用途。它只
  使用文本匹配并返回候选 ID。文本匹配顺序优先于最近活动，同名结果需要调用方确认，
  查询本身不改动任何记忆；
- assistant/tool/web 内容不能自动创建用户事实；
- 凭证、秘密、高敏感候选和提示注入信号被拒绝；
- L4 自动写入仍然关闭：模型自评或单次结果不能晋升为程序规则。当前只开放受 `review`
  purpose 保护的人工确认命令，并保留用户事件证据链。

事件写入需要签名 token 含 `memory_write=true`。`POST /v1/memory/events:prohibited`
保留交互记录，同时禁止该事件作为抽取、巩固或显式记忆的来源。Python SDK 在
`EventRequest` 的 `prohibit_memory=True` 时使用此路径，对旧实例的 `404` 或重定向响应
直接报错。原写入路径在新版 API 上仍支持 `prohibit_memory: true`，默认 `false`。滚动升级中
需要禁止记忆的调用使用专用路径。同一幂等键下修改是否禁止记忆会返回 `409`，已提交的
事件可用 `do_not_remember` 撤回。
系统也识别消息开头的明确拒记表达，包括「这条消息不用记录」「以下内容请勿保存」和
`Please do not remember the following`。需要明确控制来源资格时，调用方可使用 `prohibit_memory`。

可选模型模式：

```env
MEMORY_EXTRACTION_MODE=shadow
MEMORY_MODEL_BASE_URL=https://model-gateway.example.com/v1
MEMORY_MODEL_API_KEY=...
MEMORY_EXTRACTION_MODEL=memory-extractor
MEMORY_MODEL_TIMEOUT_SECONDS=30
MEMORY_MODEL_MAX_ATTEMPTS=2
```

模型必须返回结构化候选；输出经过 Pydantic、来源、敏感性、层级、TTL 和投毒策略复核，
模型没有数据库写权限。`shadow` 把通过门控的模型候选写为 `quarantined`，不参与召回；可用
`GET /v1/memory/items?statuses=quarantined` 查看候选，再通过 review 端点批准或拒绝。读取
`quarantined` 或 `rejected` 列表也需要 `review` purpose；两种审核
决定都写入审计。审核达到业务阈值后，`hybrid` 合并确定性规则和模型结果，`model` 仅使用
模型结果。

重复候选合并到同一条记忆时，沿用两次分类中较高的敏感度。中敏感记忆仍可参与普通召回，
核心画像和模型重排只接收符合各自条件的低敏感记忆。迁移 `20261126_0051` 根据仍保留的
候选审计恢复历史上被自动降为低敏感的记忆。升级时先停止旧 Worker，再运行迁移并启动新实例。

单次 outbox 处理默认最多调用模型两次（允许配置 1–3 次）：连接异常、429、5xx 或暂时无效的
结构化响应会做短退避重试，其他 4xx 立即失败；随后仍由 outbox 的最多五次长周期退避负责恢复。
抽取、巩固和冲突预览的每次 HTTP 尝试受 `MEMORY_MODEL_TIMEOUT_SECONDS` 总时限限制，
包括分段响应。一次业务请求的耗时仍包含各次尝试与退避。
429 或 5xx 的 `Retry-After` 支持秒数和 HTTP 日期。等待超过五秒时结束当前模型调用，
抽取 outbox 按该等待时间和原有退避取较大值，网关提示最多延后一天。较短等待仍可在
当前调用内重试。Hybrid 保留已成功产生的候选。模型失败且离线规则没有生成候选时，
任务进入与纯模型模式相同的失败处理和重试流程。
相同层级且正文相同的候选合并时优先保留离线规则的证据字段，并合并投毒标记、采用较高的
敏感度。合并后的候选仍需通过写入策略。
最坏模型请求次数因此有明确上限，不会无限重试。

## 数据生命周期

事件写入、记忆命令和审核决定均要求身份令牌包含布尔值 `memory_write=true`。
缺失或为 false 时返回 `403 memory_write_not_allowed`，读接口仍按用途与 scope 校验。
审核决定还需要 `review` purpose。部署升级前，应核对写入客户端令牌包含该授权。

用户确认跨事件摘要后，可通过现有 `remember` 命令保存摘要，将确认事件放在
`source_event_id`，并在 `supporting_event_ids` 提供最多八条原始用户事件 ID。
确认事件与支持事件使用不同的 ID。
服务在同一事务中校验所有事件属于当前 scope、尚未脱敏且允许记忆，再写入摘要与去重后的
证据链接。任一来源不合格时整笔命令回滚。应用迁移 `20261110_0019` 后，确认事件与支持事件
均记录为摘要的必要来源，禁止其中任一条会使整条摘要退出召回并进入物理删除。
升级前已写入的多来源摘要需要重新确认，才能补建必要来源关系。
配置 `MEMORY_CONSOLIDATION_MODEL` 与 `MEMORY_MODEL_BASE_URL` 后，可调用
`POST /v1/memory/consolidations:preview`，请求 `{"event_ids":["事件UUID1","事件UUID2"]}`。
持有 `review` 权限的调用方可先用 `GET /v1/memory/consolidations/sources?thread_id=会话ID`
查找同一会话内最近八条可供筛选的用户事件 ID。接口只返回 ID，预览阶段仍会校验内容和来源。
若调用方没有会话 ID，可先用 `GET /v1/memory/consolidations/threads`，或调用 SDK 的
`discover_consolidation_threads()`，列出最近有至少两条可供筛选事件的 20 个会话。
预览请求也可以直接传 `{"thread_id":"会话ID"}`，由服务端选择该会话最近的合格来源。
Python SDK 对应调用为 `preview_consolidation(thread_id="会话ID")`。
可选来源不足两条时返回空列表。同一请求只能传 `thread_id` 或 `event_ids`。
需要 `review` purpose，可选 2–8 条不同用户事件，正文总计最多 32000 字符。
启用前确认配置的模型网关获准接收这些正文。服务解密并校验 scope、来源、禁止记忆与敏感规则，
最多返回三条通过策略的 L2 摘要建议。模型用请求内的临时编号引用证据，每条建议至少引用两条
不同事件。服务校验引用后转换为真实事件 ID，模型请求中不包含这些 ID。
预览结果由用户审核，确认后记录新的用户确认事件，再用 `remember` 保存摘要及来源。
每次模型预览最多返回三条候选；超量响应视为模型不可用，不静默截断。交互请求返回
`503`。模型网关给出有效的 `Retry-After` 时，预览响应会以秒数传回等待建议。
上限内候选仍逐条校验分层、来源和安全策略。
保存 L2 候选时应一并传入 `expires_at`。有到期时间的 `remember` 写入 L2，
到期时间须晚于当前数据库时间且不超过 180 天；省略该字段时维持原有 L3 语义。
L2 摘要按到期规则退出普通召回，纠正时保留原到期时间。
SDK 提供 `preview_consolidation` 与 `confirm_consolidation(proposal, confirmation_event_id,
idempotency_key)`，确认方法自动带上候选到期时间和来源列表。
调用确认方法前应取得用户确认并记录对应用户事件。
迁移 `20261110_0020` 后，摘要预览默认按 tenant/user/agent 每分钟最多放行十次，
可用 `MEMORY_CONSOLIDATION_LIMIT_PER_MINUTE` 调整。配额在 PostgreSQL 中跨 API 副本共享，
来源校验失败不消耗配额，已放行请求的模型调用失败仍消耗配额。
单次预览仍遵循 `MEMORY_MODEL_MAX_ATTEMPTS` 的重试上限。超限返回
`429 model_rate_limited` 和 `Retry-After`。

#### 后台巩固

Worker 配置 `MEMORY_CONSOLIDATION_MODEL` 和 `MEMORY_MODEL_BASE_URL` 后，可为已授权的
租户、用户和 Agent 生成审核草稿。授权默认关闭。具备 `review` 和记忆写权限的调用方可向
`PUT /v1/memory/consolidations/background` 提交 `{"enabled":true}`。
只具备 `review` 的调用方也可提交 `{"enabled":false}` 撤回授权，未确认草稿随即清除。

Worker 每轮最多成功保存一批草稿，每批使用同一会话中的两到八条合格事件，最多生成
两条 L2 草稿和一条 L4 草稿。后台处理从当前授权之后写入且允许自动抽取的用户事件中选取来源。
每批最多发起两次逻辑模型调用，单次调用仍遵循模型重试配置。批次失败后冷却至少十分钟。
若模型网关要求更久，按该批次保存较长冷却，网关等待提示最多计一天。

审核方用 `GET /v1/memory/consolidations/background` 查询 `batches`，用响应中的
`next_cursor` 获取下一页。使用批次的 `source_digest` 调用以下接口。

- `POST /v1/memory/consolidations/background/{source_digest}/confirm` 需要
  `review`、记忆写权限和 `Idempotency-Key`。传入 `ordinal`（从 0 开始）、
  返回的完整 `draft` 和新记录的用户确认事件 `source_event_id`。确认一条草稿后关闭整批。
- `DELETE /v1/memory/consolidations/background/{source_digest}` 需要 `review`，
  用于驳回整批。驳回保留同一来源组合的去重记录。
- `PATCH /v1/memory/consolidations/background/{source_digest}` 需要审核和写权限，
  传入 `ordinal`、当前完整 `draft` 和修改后的 `statement`。只能修改正文，
  修改后仍为待审核草稿。原稿已变更时返回 `409`，需重新读取后再编辑或确认。
  SDK 对应方法为 `edit_background_consolidation_draft`。

Python SDK 提供 `set_background_consolidation`、`list_background_consolidation_drafts`、
`confirm_background_consolidation` 和 `dismiss_background_consolidation_drafts`。
撤回任一来源会清除受影响的后台草稿。已经确认的记忆按现有证据依赖和删除流程处理。
后台发现支持按会话分组，也可按同一作用域内有效记忆的 `subject_key` 发现跨会话候选。
只有最近八条同主题的合格来源中至少来自两个会话时，才会生成跨会话候选。
主题匹配只用于选择来源，生成的草稿仍须经过审核。
配置巩固模型后，运行 `memory-eval --configured-consolidation` 可评测内置的四条中文
多事件合成样本。该命令复用生产巩固提示词和引用校验，检查预期摘要、证据和应返回空结果的场景。
评测只向配置的网关发送样本文本，无需启动数据库或写入记忆。
配置向量模型后，还会在每个作用域最近的 32 个带向量事件中查找跨会话事件对。
同一事件有多条可用记忆时，采用最近更新的记忆向量。
比较仅使用当前模型和维度一致的向量，余弦相似度至少为 0.9 时进入同一审核流程。
后台巩固和向量回填在持有 PostgreSQL 事务锁期间占用一个连接，并通过连接池执行其余读写。
自定义 Worker 连接池时须至少提供两个可同时使用的连接。默认连接池满足此要求。
Worker 指标 `memory_worker_consolidation_discovery_duration_seconds` 按是否启用向量匹配
记录候选发现耗时，计时覆盖数据库查询。

- PostgreSQL 是唯一事实源；
- 人工确认的 L4 只在查询与程序文本匹配时参与召回，不进入常驻核心画像；它始终按不可信
  data-only 上下文渲染，不能授予工具权限或绕过动作确认；
- 每条派生记忆持久化 `subject_key`、敏感级别与投毒标记，供审核和治理查询；
- 每个自动候选都写入隐私收敛的决策账本；即使策略拒绝候选，也可追踪拒绝原因，但被拒绝的
  凭证、隐私或投毒文本不会被复制进审计表；
- 对同一 `subject_key` 且有效窗口重叠的不同 L3 陈述，系统以受 RLS 保护的
  `contradicts` 关系保留双方，并用事务 advisory lock 避免并发写入漏检；列表与召回返回
  `conflict_memory_ids`，渲染上下文标记 `requires_confirmation=true`，且未决项降低召回排序；
  这是保守的“待确认”信号，不宣称字符串差异已经证明逻辑矛盾；
  手工保存、自动抽取和审核通过的记忆按同一事实槽位比较。有限 `valid_to` 参与半开有效
  区间比较，首尾相接不视为重叠。迁移 `0043` 回填缺失的有限窗口关系，`0045` 回填不同
  `kind` 间的漏检关系并保留已有审核决定。回填使用数据库迁移时间作为关系建立时间。降级保留
  回填关系，因为它们可能已经附有用户的审核决定。执行迁移前暂停记忆写入和 Worker，
  数据量较大时先在同规模副本上测量回填耗时；
- 具备 `review` 和记忆写权限的调用方可通过
  `PUT /v1/memory/items/{memory_id}/conflicts/{other_id}/coexistence` 确认两条记忆可以并存。
  Python SDK 对应方法是 `resolve_memory_conflict_as_coexisting(memory_id, other_id)`。
  两条记忆仍为活跃状态时，重复提交返回 `204`。任一条已经撤回、删除或被替代时返回
  `403`。历史召回在关系已建立、尚未解决且两条记忆
  同时有效的查询时点显示未决标记，即使其中一条后来被纠正；
- 具备 `review` 的调用方可通过 `POST /v1/memory/items/{memory_id}/conflicts/{other_id}:assess`
  获取语义判断建议，SDK 方法为 `assess_memory_conflict`。只评估同一作用域内仍有效、低敏感
  且处于待确认状态的 L3 对，向配置的巩固模型发送两条正文。可返回 `contradictory`（矛盾）、
  `equivalent`（等义）、`compatible`（可并存）或 `uncertain`（不确定）。它共享巩固预览配额，
  关系在模型调用期间发生变化时返回 `409`。应用判断仍须走原有的人工确认或纠正接口；
- 调用方应在模型指令中处理 `requires_confirmation`。相关候选带此标记时，请用户确认
  当前值。上下文预算有时只保留冲突的一方，单条候选仍可能带此标记；
- 新事件和 extraction outbox 在同一事务提交；
- worker 使用 `FOR UPDATE SKIP LOCKED`、租约恢复和最多五次指数退避；多副本 maintenance
  通过 PostgreSQL advisory lock 保证同一时刻只运行一次；Compose healthcheck 使用 worker
  专用角色探测数据库，并用 `--check-event-loop` 核对最近 20 秒内的主事件循环心跳。
  抽取尝试仍在处理中时，每 60 秒续约一次；被撤回或由其他 Worker 接管的尝试无法续约。
  Worker 崩溃或数据库长期不可用时，其他副本可在最近一次成功续约五分钟后重新领取。
  SIGINT/SIGTERM 会停止领取新任务、等待当前 iteration/事务
  完成并关闭连接，Compose 提供 45 秒停机宽限。每个 worker 进程单独轮询物理删除任务，
  即使抽取并发全部在等模型响应，删除仍可继续；
- 删除先把记忆同步标为 `deleting`，随后 worker 删除记忆和证据，并把指定原始事件擦成
  不可召回 tombstone；完成前 canary 会验证记忆、向量、证据链接、候选决策和相关召回诊断
  已移除，并核对事件正文、密文元数据和抽取队列。撤回来源后不能再领取其抽取任务，任务
  租约与 `tracestate` 也须清除。校验失败时整笔删除事务回滚并重试。原幂等键继续占用，
  重放不会恢复内容。保留的 payload hash 用于检测同一键对应的不同请求；
- 召回和画像在生成响应前重新核对选中记忆及已引用的来源。若删除或来源撤回已生效，本次
  响应和诊断会省略受影响的候选。有独立来源支撑的记忆可在后续请求中按剩余来源召回；
  最后一次核对也应用当前敏感度与投毒标记，画像补入继续只容许低敏感记忆；
- 用户纠正后，普通召回和核心画像会省略已被替换的旧版本。历史召回可保留旧版本。与纠正
  并发的请求若已完成候选检索，更新后的版本由后续请求重新检索；
- 普通召回和核心画像在返回前也会复核候选是否出现已生效的未决冲突。尚未带确认标记的
  候选会从本次响应省略，后续召回按正常冲突规则标记。历史召回仍按请求时点检查冲突；
- 到期的 L1/其他临时记忆转为 `expired`；L2 转为 `archived`，不参与普通召回，但仍可在
  `history` 目的下按时间和证据查询，等待复核或后续保留策略处理；
  具有 history 用途授权的调用方也可查询已过期的 L1 及当时的观测，用于追溯；
  过期状态不等于物理删除，彻底移除仍应使用 forget 或 do_not_remember；
- 查询时点之前至少有一条可见来源时，带证据的记忆才参与召回和画像。事件的发生和记录时间
  均须不晚于查询时点。多来源记忆只引用此时已可见的事件；
- 普通召回中的 future_utility 排序加成随记忆有效起点衰减，未设置起点时使用创建时间。
  L1 有当前查询时点之前的情绪观测时，改用该观测时间，避免新表达继续按旧状态降权。
  L1 半衰期六小时，L2 半衰期三十天，history 查询和 L3/L4 保留原加成。
  衰减只改变排序加成，有效期、查询命中与候选资格仍分别校验；
- 原始事件超过保留期后擦除正文和 metadata，但保留最小证据壳与 ID；
- 完成或失败的 outbox 记录七天后清理；
- 迁移 `0046` 为抽取 outbox 加入 `(event_id, id)` 索引，用于状态查询、幂等重放和撤回
  校验。它只添加索引，降级只移除索引。建索引期间队列表可读，写入需等待。已有大表在
  部署前按同规模数据测量建索引时间，并预留写入暂停窗口；
- 召回诊断与原始事件共用 `MEMORY_RAW_EVENT_RETENTION_DAYS`，默认 30 天。诊断过期后，
  API 按现有的不可见记录语义返回 403。Worker 每轮按时间清理最多 20,000 条过期诊断，
  跳过被其他事务锁住的记录，留到后续处理。积压可能跨多轮。迁移 `0053` 增加全局时间索引，
  建索引期间诊断表可读，等待建索引的迁移也可能挡住随后到达的诊断写入。
  可在迁移进程中用 `PGOPTIONS="-c lock_timeout=1000ms"` 限制等锁时间，具体阈值按发布窗口设置。
  若以 `55P03` 退出，先确认迁移版本仍是 `0052`，处理阻塞事务后再运行 `memory-migrate`。
  `lock_timeout` 不限制已取得锁后的建索引耗时；
- 查询命中项优先装入上下文，随后补入最多 512 tokens 的核心画像，再补其他场景候选。
  已命中的记忆不占用画像额度。画像候选超过该额度时，同一条候选不能通过场景兜底重新
  加入上下文。未入选画像的 L3 仍可按查询召回；
- 记忆上下文使用 `<memory-data trust="untrusted">` 渲染，不能变成 system instruction。
- L2 的单条可见来源保留原始时区偏移时，召回附带 `source_occurred_at`。正文含已识别的
  相对时间，且多条可见来源的偏移和对应本地周期一致时，使用最早的一条来源时间。调用方用它
  解释「明天」「下周」等表达。`valid_from` 仍表示记忆有效期起点。缺少偏移或证据存在
  歧义时，渲染上下文省略时间锚点。
- 自动抽取的 L2 含「明天」「下周」「下个月」等相对时间时，分别按原始本地日、周或月
  与 UTC 偏移去重。周从星期一开始。混合多个时间粒度时按日去重。跨期同文可分别保留，
  旧指纹继续支持原事件重放，有多个期间的旧记录需结合证据核对。
- 召回上下文仅在 `support` 和 `history` 用途返回结构化情绪观测。记忆正文仍按各用途的召回规则处理。

`remember_procedure` 可传入最多八个 `supporting_event_ids`，用于确认从多次任务中总结出的流程。
使用 `POST /v1/memory/consolidations:preview` 并传入 `kind: "procedure"` 和 2–8 个事件 ID，
可用已配置的巩固模型生成待审核建议。需要 `review` 授权，与事件摘要共用限流。
预览不会写入记忆。确认建议时，另传用户确认事件及建议所依据的事件 ID。
SDK 可调用 `preview_consolidation(event_ids, kind="procedure")`，
再用 `confirm_consolidation(proposal, confirmation_event_id, idempotency_key)` 提交用户确认。
确认事件和支持事件均须来自当前身份范围内的用户。纠正后的 L4 版本继承必需来源，
撤回其中一个来源会让依赖它的版本退出召回并排入删除。
若并发确认在纠正期间追加了必需来源，纠正返回 `409 memory_sources_changed`，
调用方可用原幂等键和原请求重试，服务会重新校验完整来源。

迁移 `20261110_0022` 后，每条新抽取的情绪观测按记忆 ID 和来源事件 ID 单独保存，
包含观测时间、到期时间和入库时间。可通过
`GET /v1/memory/items/{memory_id}/affect-history?purpose=history&limit=50` 查询，
需要令牌具有 history 或请求指定的 support 用途；单次最多返回最新 100 条。
可选 `as_of` 接受带时区的时间，只返回截至该时点已发生且已入库的观测与来源事件。
SDK 提供 `affect_history`。撤回事件后，该事件的观测立即不可见，worker 会物理移除记录；
迁移 `20261113_0026` 会清理历史 L2/L3/L4 的结构化情绪字段及观测记录。
降级只能移除新增约束，已清理的观测无法通过降级恢复。
撤回最新观测时，当前情绪摘要回退到仍获准保留的最新观测。删除记忆会级联删除全部观测。
当前 L1 的情绪摘要和到期时间取自同一条最新未撤回观测。较晚写入的旧观测保存到历史，
不会延长当前摘要。撤回最新观测后，按上一条未撤回观测重新判定是否到期。
迁移 `0047` 同步修复仍有观测的现有记录，降级保留修复结果和原始观测。
L1 召回会按查询时点选择当时已经入库且来源获准保留的最新情绪观测，
并返回该观测的有效期。升级前被覆盖的旧观测无法自动恢复。

迁移 `0052` 为新来源记录与记忆建立关联的时间，为新 L1 候选保留各来源给出的到期时间。
例如，上午收到两条消息，下午 Worker 才把第二条关联到同一记忆。回看中午时，只引用第一条，
使用当时已知的到期时间和情绪；撤回下午新增的观测后，可回到第一条来源的到期时间。
升级前的来源沿用事件发生和入库时间。旧库缺失的关联时间和逐来源到期时间无法补算。
先运行迁移，再启动新版 API 和 Worker。降级会丢失这两列记录的时间信息。

## 本地源码运行

需要 Python 3.12。最省事的做法是只用 Compose 启动已配置三角色的数据库和 migration，
再从源码启动 API 与 worker：

```powershell
docker compose up -d db migrate
python -m venv .venv
.venv/Scripts/pip install -e ".[test]"
copy .env.example .env
.venv/Scripts/memory-api
```

需要按下游模型的编码计算召回预算时，安装 `pip install '.[tokenizer]'`，并在 API
环境中设置 `MEMORY_CONTEXT_TOKEN_ENCODING` 为对应编码，例如 `o200k_base`。
首次加载可能下载公开词表。离线部署可提前加载同一编码，并通过 `TIKTOKEN_CACHE_DIR`
指向可读缓存。使用 Compose 时，在项目 `.env` 或当前终端设置同一变量，然后运行
`docker compose up -d --build api`。API 镜像构建时安装可选依赖并下载选定词表，
启动时从镜像内缓存读取。构建阶段需要能访问依赖和公开词表。修改编码后重新构建 API 镜像。
设置后，召回和画像均按完整渲染文本计数。调用方应从总预算扣除系统提示词、用户消息、
工具定义和消息封装开销。未设置编码时使用字符估算。

另开终端运行 `.venv/Scripts/memory-worker`。`.env.example` 仅含本地开发凭证：API 使用
受 RLS 限制的 `memory_app`，worker 使用 `BYPASSRLS` 的 `memory_worker`。不要让 API 使用
migration owner，也不要把这些默认密码带到共享或生产环境。worker 启动时强制要求
`MEMORY_WORKER_DATABASE_URL`，避免误用 API 角色后在 RLS 下静默空转。

生产 API 在启动及 `/health/ready` 检查时验证所需表的行级权限对当前连接生效。
记忆表所有者、超级用户、`BYPASSRLS` 角色及拥有这些角色成员关系的账号会被拒绝。
部署应给 API 使用独立受限账号，并在运行迁移后再启动 API。
生产 Worker 的启动和健康检查要求独立的 `BYPASSRLS` 账号。登录账号及其直接或间接加入
的角色均不能拥有记忆表，也不能具备超级用户、建库、建角色、复制或内置全库读写权限。
Worker 使用迁移授予的表权限。生产启动和健康检查核对抽取结果写入、任务状态更新、原始事件脱敏
和物理删除所需的权限。检查只读 PostgreSQL 权限目录，支持按列授予的插入和更新权限。
配置向量模型或巩固模型后，探针也会检查对应的向量写入、巩固草稿写入和同意记录锁权限。
API 就绪和 Worker 常规健康检查还要求数据库会话能启动可写事务。如果误连只读备库，
API 就绪返回 `503`，Worker 健康命令以非零状态退出。检查只读取事务状态。
[PostgreSQL 热备事务行为](https://www.postgresql.org/docs/16/hot-standby.html)

完全自管 PostgreSQL 时，先以管理员创建 `memory` 数据库，执行
`deploy/postgres/init.sql` 创建本地角色，再以 owner URL 执行 Alembic；随后把 `.env` 恢复为
API/worker 的受限 URL。Linux/macOS 使用 `.venv/bin/`。

## 测试

```bash
pytest -q
ruff check src migrations tests
memory-eval
```

`memory-eval` 默认运行包内 `evals/chinese_memory_gold.jsonl`：首批离线样本覆盖明确记忆、短期
情绪、限时事件、非用户来源、凭证/卡号/医疗信息和提示注入。它是防回归基线，不等同于
真实业务金标；上线前仍需加入经过人工标注的真实分布样本。
金标可通过 `required_fragments` 和 `forbidden_fragments` 按层校验写入正文。混合情绪
样本会同时检查用户自己的情绪有保留，以及他人情绪没有混入 L1。
金标还区分直接引语的说话人。例如，`朋友说：“我特别难过。”` 描述朋友的情绪。
默认规则处理句首或分句开头由常见第三人称明确引出的成对引语，分别核对引语外的当下情绪、
用户自己的日程和时间。人名、嵌套引语等开放式归属仍需单独评估。

运行 `memory-eval --configured-extractor [金标路径]` 可使用 worker 的抽取配置。

运行 `memory-eval --configured-consolidation [金标路径]` 可评估跨事件巩固。默认七组
合成样本覆盖带时区的日程、改期、L4 可复用流程、缺少执行结果、无关或矛盾事件及相似
词汇干扰。评测检查建议的证据集合和正文，证据不足的用例应返回空结果。

运行 `memory-eval --configured-embedding [金标路径]` 可评测向量模型。默认向已配置的
embedding 网关发送七条合成中文样本，覆盖改写、近似干扰项和无答案查询。目标必须达到
召回阈值并独占第一，无答案样本的候选必须全部低于阈值。输出阈值、各用例目标和最强
干扰项的余弦分数以及失败原因，失败时退出码为 1。
自定义文件应包含每行一个 JSON 对象，字段为 `id`、`query`、`target`（无答案时为 null）
和 `distractors`。这个评测只测向量得分和阈值。混合排序、用户隔离与数据库延迟由集成验收覆盖。

运行 `memory-eval --configured-rerank [金标路径]` 可评测配置的重排模型。使用相同的检索
金标格式，默认评测五条有答案的合成中文样本。每组把目标分别置于首尾，要求两次都排到
第一。报告包含目标名次，分错或请求失败时退出码为 1。无答案样本由向量阈值评测覆盖，
因为重排接口必须为每个候选返回名次。输入文件先通过记忆策略检查，再发出模型请求。

运行 `memory-eval --configured-conflict [金标路径]` 可评估配置的巩固模型对语义冲突的
判断。默认八组中文合成样本，每组正、反顺序各请求一次。报告输出两种顺序的预期和实际
分类，任何一项不符返回退出码 1。自定义 JSONL 每行包含 `id`、两条 `statements` 和
`expected`，不安全内容会在发送前被拒绝。

配置模型网关后可先运行 `memory-eval --probe-models`。它只发送固定的合成输入，检查
已启用的抽取、L2/L4 巩固、冲突判断、向量和重排协议，逐项输出状态。向量探测分别报告
后台批量 `embedding` 和在线 `query_embedding`，使用各自的超时配置。超时单独报告为
`timeout`。任一项失败返回退出码 1，
无已配置能力或设置无效返回退出码 2。探测不会连接数据库，输出不含模型响应正文或
凭据。它适合部署前按需运行，模型语义效果仍由对应金标评测衡量。
模型模式会把通过输入过滤的样本文本发给配置的模型服务，并按通过写入策略的候选层级评分。
默认使用内置合成样本，自定义文件应先脱敏并确认获准发送。
配置模型的金标命令与 API 和 Worker 共用对应的异步客户端和请求总时限。向量金标使用
后台批量向量客户端，重排金标使用在线重排客户端。模型超时导致用例无法完成时，报告
记录失败并返回退出码 1。`hybrid` 仍可能依靠启发式候选通过用例。

完整的真实数据库回归需要 owner、API 和 worker 三个连接地址。三个地址须指向同一个
以 `_test` 结尾的可丢弃数据库，测试会自动执行迁移和清理数据。

Windows PowerShell 中设置连接地址后运行测试：

```powershell
$env:MEMORY_TEST_DATABASE_URL = 'postgresql+psycopg://owner:...@127.0.0.1:5432/memory_test'
$env:MEMORY_TEST_APP_DATABASE_URL = 'postgresql+psycopg://memory_app:...@127.0.0.1:5432/memory_test'
$env:MEMORY_TEST_WORKER_DATABASE_URL = 'postgresql+psycopg://memory_worker:...@127.0.0.1:5432/memory_test'
pytest -q -m postgres
```

Linux 或 macOS 使用 `export NAME='值'` 设置同名变量。请将示例中的地址和凭据替换为
测试库配置。缺少角色地址时，对应的分权回归会跳过。

## 生产部署前必须替换

- 将 `MEMORY_ENVIRONMENT` 设为 `production`，删除开发 JWT secret，配置真实 JWKS；
- 生产模式下，如启用模型网关，`MEMORY_MODEL_BASE_URL` 必须使用 HTTPS，地址只包含主机、
  可选端口和路径。通过 `MEMORY_MODEL_API_KEY` 配置网关凭据。使用私有 CA 时，可给 API 和
  Worker 配置包含所需根证书的 `SSL_CERT_FILE`。开发模式可使用回环 HTTP。
- 使用 KMS/Vault 或编排平台 secret，不把数据库和模型凭证写进镜像；
- 为 owner、API、worker 使用独立密码和最小权限；
- 在网关或反向代理设置请求体上限；应用层字段上限不能避免服务器先缓冲超大 HTTP body；
- 按真实用户行为校准应用写入阈值，并在网关设置 IP/客户端级连接与请求速率限制；数据库
  scope 限流不能阻止认证前 DDoS，也不能替代异常告警；
- API 与 worker 的生产数据库 URL 必须指定 `sslmode=verify-full`。数据库主机名应与证书
  匹配，并按部署环境配置可信 CA。若 `sslrootcert` 的路径含空格，在数据库 URL 中使用
  `%20`。运行迁移时同样设置 `MEMORY_ENVIRONMENT=production`，
  迁移入口会执行相同校验。另需配置备份、PITR、
  连接池、集中日志和告警；
- 用真实业务金标评估误存、漏存、跨用户隔离、删除完成率和召回质量；
- 在启用模型抽取前运行 shadow mode，并由产品、安全和法务确认敏感类别与保留期。

### HTTPS 入口配置示例

以下示例将 TLS 终止在 NGINX，API 和代理使用同一个受控容器网络。将域名和证书路径替换为
部署环境的值。只在入口发布 443 端口，API、数据库、健康探针和指标保留在内网。

```nginx
server {
    listen 443 ssl;
    server_name memory.example.com;
    ssl_certificate /run/secrets/memory-tls-chain.pem;
    ssl_certificate_key /run/secrets/memory-tls-key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 1m;

    location /v1/memory/ {
        proxy_pass http://api:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location / {
        return 404;
    }
}
```

`1m` 是入口示例值，应按客户端的实际 JSON 字节数复核。事件正文上限按字符数计算，转义后的
中文和元数据都会占用 HTTP 请求体配额。超过入口限制时客户端收到 HTTP 413。探针直接访问
内网 API 的 `/health/ready`。客户端应验证域名和证书链，生产鉴权仍由 API 校验 JWKS。
[NGINX HTTPS 配置](https://nginx.org/en/docs/http/configuring_https_servers.html) ·
[NGINX 请求体上限](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size)

### 逻辑备份与恢复演练

通过 PostgreSQL 服务配置提供地址、TLS 和凭据。以下命令在 Bash 中运行，需要 GNU coreutils、
GnuPG 和 PostgreSQL 客户端。备份目录需支持硬链接。
备份机只需从受信渠道取得单个恢复公钥文件，恢复私钥保存在独立的恢复环境。

```bash
PGSERVICE=memory_backup bash deploy/postgres/encrypted-backup.sh backup memory.dump.gpg recovery-public.asc
PGSERVICE=memory_restore bash deploy/postgres/encrypted-backup.sh restore memory.dump.gpg
```

归档在写入磁盘前加密。两个备份进程均成功退出后，脚本才发布归档，并拒绝覆盖已有文件。
恢复先将密文复制到私有临时目录并完整解密校验，通过后再流式写入数据库事务。恢复临时磁盘需要
容纳一份密文。只从受信备份库取归档，并核对来源，公钥加密不能认证备份发布者。应用层事件密钥
也要能从恢复环境单独取得。
[GnuPG 加密命令](https://gnupg.org/documentation/manuals/gnupg/Operational-GPG-Commands.html) ·
[PostgreSQL 16 恢复命令](https://www.postgresql.org/docs/16/app-pgrestore.html)

恢复目标使用单独的空数据库。先创建备份中引用的数据库角色，再恢复并检查
`alembic_version`、业务样本、RLS 和角色权限。演练通过后，使用应用与 worker 角色跑一次
写入、召回和删除闭环。逻辑备份只能恢复到快照时点，PITR 还需要物理基备与连续 WAL 归档。

### PostgreSQL 时间点恢复演练

生产部署可用 `deploy/postgres/encrypted-wal.sh` 作为 PostgreSQL 的归档和恢复钩子。以下为
Linux PostgreSQL 配置示例。主库需要归档目录写权限和恢复公钥，恢复实例需要归档目录读权限
以及可供 `gpg-agent` 使用的私钥。先创建专用且支持原子重命名的归档文件系统目录。

```conf
wal_level = replica
archive_mode = on
archive_command = '/usr/bin/bash /opt/persistent-memory/deploy/postgres/encrypted-wal.sh archive "%p" "/srv/memory-wal/%f" "/run/keys/recovery-public.asc"'
```

恢复实例在挂载同一归档库后使用以下配置。

```conf
restore_command = '/usr/bin/bash /opt/persistent-memory/deploy/postgres/encrypted-wal.sh restore "/srv/memory-wal/%f" "%p"'
```

每个 WAL 和对应校验和一起发布。归档目录只保存密文和校验值。同名归档仅在源文件和已存
密文都匹配时视为成功。每个集群使用独立的归档目录，脚本成功返回前会同步归档文件系统。
恢复先校验清单和密文，再验证 GPG 解密状态及明文校验值。任何一项失败都不发布目标文件，
已有目标文件保持原样。
归档失败会导致主库保留待归档 WAL，应监控 `pg_stat_archiver`、待归档时长、主库磁盘和
归档库容量。

在启用连续归档且没有自定义表空间的 PostgreSQL 16 上，用 Linux 原生客户端生成加密物理基备。
Windows 上应在 WSL 或 Linux 容器内运行，原生 Windows 客户端的标准输出管道可能破坏归档流。
备份连接使用有复制权限的 PostgreSQL 服务。恢复需要同主版本的客户端、GNU tar、gzip、恢复私钥和
受保护的本地数据盘，目标目录须不存在。只从受信归档库取备份。

```bash
PGSERVICE=memory_replication bash deploy/postgres/encrypted-backup.sh base-backup memory-base.tar.gz.gpg recovery-public.asc
bash deploy/postgres/encrypted-backup.sh base-restore memory-base.tar.gz.gpg /srv/postgres/recovery-data
```

备份端直接压缩、加密数据流。恢复端在目标盘的私有临时目录展开文件，通过备份清单校验后才发布目录。
物理基备依赖从备份开始时连续保留的 WAL，`base-restore` 不会启动实例或验证 WAL 覆盖。
启动前配置恢复钩子和目标恢复点，并先隔离业务流量。
[pg_basebackup](https://www.postgresql.org/docs/16/app-pgbasebackup.html) ·
[pg_verifybackup](https://www.postgresql.org/docs/16/app-pgverifybackup.html)

1. 在隔离的 PostgreSQL 16 实例开启 `archive_mode`，配置 `archive_command` 或
   `archive_library`，确认归档端能收到 WAL。按上面的 `base-backup` 命令创建物理基备。
2. 基备完成后写入一条合成探针，执行 `SELECT pg_create_restore_point('memory_probe');`，
   再删除探针并执行 `SELECT pg_switch_wal();`。等待归档中出现包含恢复点的 WAL 段。
   可用 `pg_waldump` 核对恢复点所在的段。
3. 在单独的数据目录和端口启动恢复实例。配置 `restore_command` 从归档恢复 `%f` 到
   `%p`，找不到文件时返回非零。设置 `recovery_target_name = 'memory_probe'`、
   `recovery_target_action = 'promote'`，并在数据目录创建空文件 `recovery.signal`。
   如果复现旧的明文归档演练并在 Windows 使用 `copy /Y`，源归档路径使用带引号的 Windows 原生路径。
4. 以 `pg_is_in_recovery()` 返回 false 和探针存在作为恢复到目标点的验证条件。
   PostgreSQL 可能先开放只读连接，再发现目标 WAL 缺失或损坏并退出。
   对业务副本继续核验迁移版本、密钥可用性、RLS 与角色权限，并用合成数据跑写入、召回和删除。
5. 保持恢复实例与业务流量隔离。从独立于恢复数据库的受控请求记录取得恢复点之后已受理的
   `forget` 和 `do_not_remember`。按原作用域分文件并保留接收顺序，使用下方命令重放。
   核对目标不可召回，并查验禁止记忆的事件已脱敏。若记录不完整或目标状态无法核对，
   保持隔离并调查遗漏，再开放流量。

撤回重放文件每行是一条命令，只包含原幂等键、动作和目标 ID。以下是两条合成记录。

```jsonl
{"idempotency_key":"forget-1","command":{"action":"forget","memory_ids":["00000000-0000-0000-0000-000000000001"]}}
{"idempotency_key":"withdraw-2","command":{"action":"do_not_remember","event_ids":["00000000-0000-0000-0000-000000000002"]}}
```

在恢复环境以 `MEMORY_REPLAY_TOKEN` 提供短期、具有写权限且与文件作用域完全匹配的令牌。
回环 HTTP 请求直接连接恢复 API。HTTPS 请求沿用环境中的代理和 CA 配置。
以下命令在 Bash 或 PowerShell 中均可运行。

```text
memory-replay-deletions deletions.jsonl --api https://memory-recovery.example.com
```

命令先校验整个文件，再按顺序提交并等待删除完成。每条记录默认总时限为 120 秒，可用
`--wait-seconds` 调整，提交回执和状态轮询都计入。超时会中止当前 HTTP 请求并停止重放。
失败时只输出行号和错误码并返回非零，恢复库已接收的删除任务可继续处理。
恢复服务中断修复后可携带原幂等键重跑。如果目标不存在或不属于令牌的作用域，API 会拒绝，
需先核对记录和恢复点。此命令只消费已有记录，独立撤回日志仍由部署方提供。

恢复库不会自动获得恢复点之后的撤回。独立请求记录以及备份和 WAL 的销毁周期由部署方配置。

本地演练结果见 [验收记录](ACCEPTANCE.md)。归档配置与恢复目标的完整语义见
[PostgreSQL 16 连续归档与时间点恢复](https://www.postgresql.org/docs/16/continuous-archiving.html)。

### PostgreSQL 手动主从切换演练

1. 使用专用复制角色和 `pg_basebackup -X stream -R` 初始化备库。在主库检查
   `pg_stat_replication`，在备库确认 `pg_is_in_recovery()` 为 true。
2. 计划切换时先暂停写入和 Worker。在旧主库记录 `pg_current_wal_flush_lsn()`，等待备库的
   `pg_last_wal_replay_lsn()` 到达该位置，再停机或隔离旧主库。非计划停机时，异步复制可能
   丢失尚未回放的事务，应根据复制进度评估可能丢失的窗口。
3. 晋升备库并确认 `pg_is_in_recovery()` 为 false。让 API 和 Worker 使用新主库地址，保留
   各自角色和 `sslmode=verify-full`。更新连接后检查健康状态、迁移版本及 RLS，再用合成事件
   验证先前记忆可召回、新事件可写入以及异步删除能完成。旧主库重新加入前需重新同步，并确认
   它以备库身份启动。

如果数据库平台提供稳定的读写端点，可直接使用该端点。也可以提前在 API 的
`MEMORY_DATABASE_URL` 和 Worker 的 `MEMORY_WORKER_DATABASE_URL` 中列出同一组节点，分别使用
各自的账号。应用连接池在连接失效后会重新连接，由 `target_session_attrs=read-write` 跳过尚未
晋升的只读节点。两个主机分别使用证书中的 DNS 名称，在容器中挂载可信 CA。示例中的认证信息
由部署方提供。

```text
postgresql+psycopg://memory_app@/memory?host=pg-a&host=pg-b&target_session_attrs=read-write&connect_timeout=2&sslmode=verify-full&sslrootcert=/run/secrets/postgres-ca.crt
```

`connect_timeout` 按主机计时，配置 HTTP 或就绪探针的时限时应留出逐个尝试的时间。连接参数
只控制连接选择。自动选主、旧主隔离和跨节点部署由数据库平台负责。切换时中断的写入仍可能没有
回执，调用方按原幂等键和原请求重试。单同步备库搭配 `synchronous_commit=remote_apply` 会等待
备库回放，备库不可用时会影响写入可用性。
[PostgreSQL 16 流复制与故障切换](https://www.postgresql.org/docs/16/warm-standby-failover.html) ·
[连接参数](https://www.postgresql.org/docs/16/libpq-connect.html) ·
[WAL 同步提交](https://www.postgresql.org/docs/16/runtime-config-wal.html)

#### 自动故障切换验收

自动选主由托管 PostgreSQL 或 Patroni 等数据库平台负责。采用 Patroni 时，可用三个独立故障域
中的 PostgreSQL 16 节点和三个 DCS 投票成员验证单节点故障。示例参数为 `synchronous_mode: on`、
`synchronous_mode_strict: true`、`synchronous_node_count: 1`，数据库参数为
`synchronous_commit: remote_apply`。生产应配置平台隔离能力，或在能提供 Linux watchdog 的
环境把每个节点的 Patroni watchdog 设为 `required`。API 和 Worker 沿用前述可写端点、独立角色
和证书校验。没有合格同步备库时，严格同步会等待，故障观察窗口和客户端超时都应纳入可用性目标。
[Patroni 同步复制](https://patroni.readthedocs.io/en/latest/replication_modes.html) ·
[Patroni watchdog](https://patroni.readthedocs.io/en/latest/watchdog.html)

| 演练 | 通过条件 |
| --- | --- |
| 主库进程突然退出 | 已收到成功回执的合成事件保留，已完成的删除在历史召回中仍不可见。记下最后一次可写、首次失败、首次恢复写入及待处理队列清空的时间。 |
| 旧主失去 DCS 网络，客户端仍可访问旧主 | 分别向旧主和当前可写端点发起写探针，核对旧主被隔离与新主可写的时间线，确认没有重叠的可写时段。 |
| 单 DCS 成员失效与 DCS 丢失多数派 | 前者保留选主能力。后者按平台策略停止或隔离写入，恢复多数派时只恢复一个写主。 |
| API 在切换期间没有收到回执 | 用原请求和原幂等键重试，已提交时返回同一事件或删除任务 ID。核对多用户 RLS、待处理任务完成及新写入能被召回。 |
| 旧主重新加入 | 旧主只能作为备库重新上线。等待复制追平并核对同步备库状态，再恢复正常运维。 |

第一版有意不包含 Redis、Kafka、Celery、Neo4j、独立向量数据库或自动 L4。当前召回使用
PostgreSQL FTS、中文 trigram、精确 subject、最近情景和 L3/L1 场景候选，并以 RRF 融合；
配置 `MEMORY_EMBEDDING_MODEL`、`MEMORY_EMBEDDING_DIMENSIONS` 和
`MEMORY_MODEL_BASE_URL` 后，worker 每个维护周期最多向配置的网关发送 16 条符合条件的
L2/L3 记忆正文以生成向量。默认关闭，启用前确认网关可接收这些数据。
API 使用同一配置生成查询向量，并将语义候选融入召回。查询命中敏感内容规则或网关调用
失败时仍可按词法特征召回。连续汉字查询另外匹配三字短语，每次最多比较 64 个去重短语，
因此 PostgreSQL 使用 `C` locale 时也能通过共同词组召回。词组重叠可能带来近似干扰项。
系统还会使用全文匹配、主题键和时间候选。当前对同一范围内的合格向量做精确余弦比较，
生产启用前应测量真实语料上的召回质量、延迟和模型费用。

可选用 pgvector 原生函数加速同一范围内的精确余弦计算。由数据库管理员在目标库执行
`CREATE EXTENSION IF NOT EXISTS vector`，扩展应在启用进程的数据库角色搜索路径内。
为 API 设置 `MEMORY_EMBEDDING_USE_PGVECTOR=true` 可加速语义召回，为 Worker 设置同名
变量可加速后台巩固的跨会话配对。启用进程的健康检查会核对扩展是否可用。
原有 `real[]` 无需回填，关闭开关即可回到数组实现。阈值和候选数沿用原值，贴近阈值或
打分近似并列时可能有浮点差异。两种实现均需比较范围内的所有合格向量。
[pgvector 距离函数](https://github.com/pgvector/pgvector#vector-functions)

Linux 本机对照中，每用户 5,000 条、512 维向量和四并发时，数组与 pgvector 路径的
仓储查询 P95 分别为 331.5 和 91.5 毫秒。pgvector 仍执行精确扫描，实际部署应按热点用户
的向量数、维度和并发量测量延迟。采样条件与结果见 [验收记录](ACCEPTANCE.md)。

迁移 `20261106_0015` 后，可向 API 和 worker 同时注入同一个
`MEMORY_EVENT_ENCRYPTION_KEY`（标准 Base64 编码的 32 字节随机密钥）。
生产模式要求配置该密钥，API 和 worker 启动时会拒绝缺失或无效的密钥。
也可以由平台把密钥挂载为只读文件，设置 `MEMORY_EVENT_ENCRYPTION_KEY_FILE`
和轮换时的 `MEMORY_EVENT_ENCRYPTION_FALLBACK_KEY_FILE` 指向文件路径。
同一把密钥只能配置直接值或文件路径之一，更新挂载后需重启进程以重新读取。
启用后，新写入的原始事件正文和元数据以 AES-256-GCM 密文保存。删除与保留期清理会清空密文。
由部署平台的 secret 管理器分发密钥，迁移期间先停止旧版写入者。应用迁移
`20261106_0016` 后，启用加密的 worker 每次维护最多转换 32 条历史明文事件，
跳过已脱敏或被其他事务锁定的事件。待回填数量可用
`SELECT count(*) FROM memory_event WHERE ciphertext IS NULL AND redacted_at IS NULL` 核对。
转换前的明文仍可能存在于旧页、WAL、备份及副本中。派生记忆正文和检索索引仍需单独保护。
迁移 `20261106_0017` 后可以轮换密钥。先让所有 API 和 worker 保持旧主密钥，
同时用 `MEMORY_EVENT_ENCRYPTION_FALLBACK_KEY` 加载新密钥。确认两把密钥均已部署后，
互换主密钥和备用密钥。所有写入者切换到新主密钥后，在 worker 开启
`MEMORY_EVENT_ENCRYPTION_ROTATE=true`，每轮维护最多转换 32 条非当前密钥的原始事件。
主、备用文件必须包含两把不同的密钥。所有写入者切换完成后，用指向当前主库的 Worker
数据库连接和当前密钥配置执行以下只读检查，再决定是否从在线服务移除旧备用密钥。

```text
memory-worker-health --check-event-key-retirement
```

命令按未脱敏事件的密钥标识输出 `primary`、`fallback`、`unknown`、`untagged` 和
`plaintext` 数量。发现非主密钥或待回填事件会返回退出码 1。连接到恢复中的备库时，命令在
统计前以非零状态退出，避免复制延迟掩盖主库上仍使用旧密钥的事件。检查不会输出正文、密钥
或标识，也不会逐条验证密文完整性。含旧密文的备份恢复仍需要旧密钥。
[PostgreSQL 恢复状态函数](https://www.postgresql.org/docs/16/functions-admin.html#FUNCTIONS-RECOVERY-CONTROL)
迁移 `20261106_0018` 后，解密失败的行保留原密文并延后一小时重试。
`memory_event_rotation_deferred` 日志记录批次中的失败数，其余行继续处理。
撤下旧密钥前，应核对所有未脱敏行的密钥标识，包括仍在等待重试的行。

#### 通过 Vault Agent 下发事件密钥

已部署 Vault 时，可让 Agent 从 KV v2 渲染密钥文件。只给 Agent 的登录角色授予
`secret/data/persistent-memory/event-keys` 的读取权限。以下示例使用 AppRole，把 Role ID、
短期 Secret ID 和 Vault CA 交给 Agent。将 Secret ID 放在仅 Agent 可写的私有目录，
Agent 默认读取后移除该文件。每次重新渲染都提供新的 Secret ID。存储服务仅挂载渲染后的
密钥目录。[AppRole 配置](https://developer.hashicorp.com/vault/docs/agent-and-proxy/autoauth/methods/approle)

```hcl
exit_after_auth = true

vault {
  address = "https://vault.internal:8200"
  ca_cert = "/run/vault-agent/ca.pem"
}

auto_auth {
  method "approle" {
    config = {
      role_id_file_path   = "/run/vault-agent/role-id"
      secret_id_file_path = "/run/vault-agent/secret-id"
    }
  }
}

template_config {
  exit_on_retry_failure = true
}

template {
  contents = "{{ with secret \"secret/data/persistent-memory/event-keys\" }}{{ .Data.data.primary }}{{ end }}"
  destination          = "/run/memory-secrets/event.key"
  perms                = "0600"
  backup               = false
  error_on_missing_key = true
}
```

把 `primary` 保存为标准 Base64 格式。轮换阶段从同一条 KV 记录的 `fallback` 字段渲染
`/run/memory-secrets/event-fallback.key`，其余模板参数相同。让 Agent 与应用使用可读
`0600` 文件的同一 UID，密钥目录使用私有临时卷，并只读挂载给 API 和 Worker。
启动时等待 Agent 成功退出，再设置 `MEMORY_EVENT_ENCRYPTION_KEY_FILE` 及轮换时的
`MEMORY_EVENT_ENCRYPTION_FALLBACK_KEY_FILE`。每阶段重新渲染并重启进程，按前述顺序
完成轮换。文件由 Vault 分发，事件加解密仍由应用执行。[Vault Agent 模板](https://developer.hashicorp.com/vault/docs/agent-and-proxy/agent/template)

配置 `MEMORY_RERANK_MODEL` 和 `MEMORY_MODEL_BASE_URL` 可启用可选模型重排。
网关需在基础地址下提供 `POST /rerank`，接收 `model`、`query` 和字符串数组 `documents`，
按相关性从高到低返回 `{"results":[{"index":1},{"index":0}]}`，每个输入索引恰好出现一次。
服务最多发送 16 条低敏、无冲突且已命中查询的 L2/L3 候选正文。精确主题命中保留原位置。
启用前确认网关可以接收查询和记忆正文。`MEMORY_RERANK_TIMEOUT_SECONDS` 可单独限制
整个重排 HTTP 请求及响应读取的耗时，取值为 1–300 秒。省略时沿用
`MEMORY_MODEL_TIMEOUT_SECONDS`（默认 30 秒）。超时、网关错误或无效索引都会保留原有顺序，
并增加 `memory_rerank_fallbacks_total`。

在线召回的查询向量可用 `MEMORY_QUERY_EMBEDDING_TIMEOUT_SECONDS` 单独限时，取值 1–300 秒。
时限覆盖一次向量 HTTP 调用及响应读取，超时会关闭响应并回退到文本检索。省略时沿用
`MEMORY_MODEL_TIMEOUT_SECONDS`。后台向量回填使用 `MEMORY_MODEL_TIMEOUT_SECONDS` 作为
单次网关请求的总时限，超时会释放回填锁，未完成项留到下一维护轮次重试。

API 接受合法的 `traceparent` 版本 `00`，沿用其 trace ID 并生成新的请求 span ID；
非法或不支持的版本建立新 trace。响应包含当前 `traceparent`，请求期间的抽取、
embedding 和 rerank HTTP 调用携带同一 trace ID 及各自的新 span ID，支持线程池传播。
如果网关可信且入口会过滤来自非可信客户端的厂商状态，可在 API 进程启用
`MEMORY_FORWARD_TRACESTATE=true`。此时请求期间的出站模型调用会转发合法的 `tracestate`。
服务最多接受 512 字节和 32 项，厂商状态只在当前请求内传递，API 响应、日志及异步队列
默认不携带该值。`traceparent` 无效时丢弃伴随状态，`tracestate` 无效时仍沿用合法的 trace ID。
[W3C Trace Context](https://www.w3.org/TR/trace-context/#tracestate-header)

异步抽取需要在 API 额外开启 `MEMORY_QUEUE_TRACESTATE=true`，并在 Worker 进程开启同名
设置。迁移 `20261121_0044` 为抽取队列增加可空状态列。队列保留首次请求的状态供重试使用，
任务完成、最终失败或撤回来源时清除。满 24 小时后 Worker 跳过该状态，维护流程负责清除
过期字段。部署应先运行迁移。降级移除该列，原始 `traceparent` 关联仍由既有列保留。

`memory_http_request` 完成日志包含方法、路由模板、状态、耗时、trace ID 和 span ID，
不记录原始路径、查询参数、请求正文、凭据或异常正文。追踪标识不参与权限判断。

API、Worker 和迁移使用的 SQLAlchemy 连接隐藏日志和异常文本中的绑定参数。Compose
将 PostgreSQL 的 `log_parameter_max_length` 和 `log_parameter_max_length_on_error`
均设为 `0`。外部 PostgreSQL 由部署方配置相同的日志策略。SQL 字面量和 PostgreSQL
自行生成的错误详情仍可能带有数据，数据库日志应限制访问并设置保留期。
[PostgreSQL 16 日志配置](https://www.postgresql.org/docs/16/runtime-config-logging.html)

迁移 `20261120_0041` 将当前上下文与抽取任务原子写入 outbox，独立于用户元数据及
事件幂等摘要。重复请求保留首次上下文，Worker 重试沿用 trace ID 并生成新 span；
旧任务无上下文时建立新 trace。`memory_extraction_attempt` 日志记录任务、事件、
尝试次数、结果、耗时与追踪标识，不记录正文。部署须先迁移，再启动新版 API/Worker；
健康检查会校验新列。
若回退到 `0040`，应先停止依赖新列的新版进程。降级会删除抽取和删除任务的 trace
关联，再升级不会恢复这些关联；业务事件、密文、记忆、证据和任务回执不因此删除。
迁移 `20261120_0042` 同样为删除任务保存首次请求上下文，覆盖忘记记忆和撤回来源，
删除重试使用同一 trace ID 和不同 span。`memory_deletion_attempt` 日志仅记录任务、
尝试次数、结果、耗时及追踪标识，旧租约失效会标为 `stale`，中断标为 `interrupted`。
成功或失败的删除任务结束七天后，maintenance 清空其数据库 trace 关联，保留删除回执；
待处理、正在处理及重试任务不清空。日志平台中的关联记录须由平台单独配置保留期。

Compose 镜像内置 OpenTelemetry 导出依赖。在项目的 `.env` 或运行 Compose 的 shell 中
设置 `MEMORY_OTLP_TRACE_ENDPOINT`，然后运行 `docker compose up -d --build`，API 和
Worker 会使用该配置。地址须包含完整的 OTLP/HTTP 路径，并能从容器内访问。例如采集器
与应用处在同一 Compose 网络且服务名为 `collector` 时，使用
`http://collector:4318/v1/traces`。未设置地址时关闭导出。需要认证时使用
`OTEL_EXPORTER_OTLP_TRACES_HEADERS` 设置采集端请求头。

从源码安装时使用 `pip install '.[otel]'`，再为 API 和 Worker 进程设置相同的环境变量。
[Compose 环境变量配置](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/)

配置采集端后，服务通过有界队列批量导出 API 请求、抽取、删除和维护 span。API 导出
HTTP 方法、路由模板和状态码，span 不附带请求正文、原始 URL、业务标识或异常原文。
合法入站 `traceparent` 的采样决定会传给子 span。抽取、巩固、向量和重排的模型 HTTP
调用会创建客户端 span，请求头携带该 span 的 ID。每次 HTTP 重试单独生成 span。传输、
读响应或 HTTP 状态检查失败时标记错误，响应解析由调用方继续处理。
[OpenTelemetry Python 导出器](https://opentelemetry.io/docs/languages/python/exporters/)
每轮定时维护建立独立 trace，关联该轮向量回填和后台巩固的模型请求；维护错误与
`memory_maintenance_tick` 完成日志包含 trace ID/span ID，巩固批次失败记录当前
`traceparent`。定时任务没有唯一触发 API，请按维护 trace 和业务任务编号调查。

`memory_recall_outcomes_total{purpose,outcome}` 统计有查询文本的召回请求在打包后的结果。
`matched` 表示至少一条查询命中，`context_only` 表示只选到了包含情景候选的兜底上下文，
`profile_only` 表示只选到核心画像，`empty` 表示未选中任何记忆。持续升高的
`context_only` 比例可用于排查跨主题召回或相关候选被预算挤出的情况。它是诊断信号，
无法单独证明语义无关。指标标签仅含用途和结果，不包含用户标识、查询或记忆正文。

将 `deploy/alerts.yml` 加入现有 Prometheus 的 `rule_files`，并采集每个 API 实例的
`/metrics`。某作用域的事件或命令在一分钟内达到写入配额的 80% 时，提交成功后递增
`memory_write_quota_pressure_total`。每个作用域、操作和分钟只计一次，幂等重放及回滚不计。
指标仅包含操作类型标签。默认告警在五分钟内有至少三个计数且持续两分钟时触发。另有
五分钟内至少 20 次写入限流且持续两分钟，以及十五分钟内至少 100 次有查询的召回、情景兜底
比例超过一半且持续十分钟的告警。阈值是初始运维配置，
需要按实际流量调整。独立服务部署应分配不同的 Prometheus `job`，
防止同名用途的指标混合。告警通知由现有 Alertmanager 路由负责。
在 `deploy` 目录执行 `promtool check rules alerts.yml` 和
`promtool test rules alerts.test.yml` 可检查规则及触发、低流量抑制样例。

`memory_exact_subject_recalls_total` 统计返回了精确主题的召回。最终上下文还有命中查询的其他
已标注主题时，计入 `cross_topic`。画像与情景兜底、未标注主题的候选和没有精确主题命中的
自然语言查询均不触发该信号。指标只按用途和结果分类。十五分钟内至少 20 次精确主题召回、
混合主题比例超过 25% 且持续五分钟时告警。混合主题可能是合理关联，告警用于排查召回质量。

`memory_lexical_subject_recalls_total` 单独观测未指定主题键的自然语言查询。只有候选正文
对查询有足够强的文本匹配，且所有这类候选指向同一个已标注主题，最终响应也保留一个这样的
文本命中时，才计入指标。匹配要求正文包含完整查询，或至少命中三个不同的汉字三元组，且
命中数至少是参与匹配三元组的一半。响应还包含其他已标注主题的查询命中时计为
`mixed_subjects`。未命中查询的画像和兜底项不计入。存在多个强匹配主题，或有强匹配候选
缺少主题标注时，整次请求不计入该指标。
`MemoryLexicalSubjectMixed` 使用同样的 20 次、25% 和五分钟门槛，按用途和 `job` 聚合。
该信号用于排查，无法判断主题混合是否合理。主题键、查询、正文和候选标记不写入指标标签。

`MemoryQueryEmbeddingFallback` 和 `MemoryRerankFallback` 分别监控向量查询回退到文本召回、
以及重排回退到融合顺序。各自以实际进入该阶段的次数为分母。按 Prometheus `job` 汇总副本，
十五分钟内该阶段至少执行 20 次、回退比例超过 20%，且持续五分钟时告警。没有启用该阶段
或阶段调用量较低时不触发。可结合该阶段耗时、网关指标和追踪定位原因。

Worker 的 `memory_hybrid_extractions_total` 按一次 hybrid 抽取执行记录结果。
`complete` 表示所有抽取器正常返回，`degraded` 表示有抽取器失败但其余仍返回，
`failed` 表示全部失败。计数发生在候选策略和写入之前，即使成功返回空候选也计入。
标签仅包含结果。十五分钟内至少执行 20 次、降级比例超过 20% 且持续五分钟时，
`MemoryHybridExtractionDegraded` 按 Prometheus `job` 告警。

启用 Worker 指标后，Worker 每分钟采样最老未完成删除的创建时间。迁移 `20261122_0048`
为该查询增加部分索引，部署时先运行迁移。Prometheus 同时采集各 Worker 的 `/metrics`，
并用同一 `job` 聚合同一队列的副本。最老未完成删除超过十分钟且持续两分钟时，
`MemoryDeletionQueueDelayed` 告警。若所有副本从未成功观察、最近一次成功采样已过
三分钟，或已配置的 Worker 抓取目标整组缺少该指标，持续两分钟触发
`MemoryDeletionQueueProbeStale`。健康副本可抑制过时告警。空队列和过时样本不触发
排队延迟告警。启用缺指标检测时，在 Prometheus 的 Worker 目标上设置
`memory_component: worker`，并为 Worker 使用独立的 `job`。在 Compose 网络内可使用：

```yaml
scrape_configs:
  - job_name: memory-worker
    static_configs:
      - targets: ["worker:9091"]
        labels:
          memory_component: worker
```

此检测依赖抓取目标仍在服务发现中。整组目标已从服务发现移除时，由部署侧的目标清单或
可用性监控检测。

迁移 `20261122_0049` 支撑 `MemoryDeletionTerminalFailure` 告警。当最近一小时有删除任务
耗尽重试，或最后一次处理租约过期且重试次数已耗尽，只要样本仍新鲜就按 `job` 告警。
它记录已发生的失败，后续补删完成后，原失败仍会在一小时内可见。根据任务状态和
`memory_deletion_attempt` 日志排查，修复后用原作用域和目标发起带新幂等键的删除命令，
并核对新任务完成。旧幂等键仍返回原回执。

Worker 每分钟独立采样抽取队列。`MemoryExtractionQueueDelayed` 在最旧未完成任务超过十分钟
且状态持续两分钟后告警，积压时间包含模型退避。`MemoryExtractionQueueProbeStale` 在缺少
新鲜采样时告警。`MemoryExtractionTerminalFailure` 按 `job` 报告最近一小时的真实终态失败，
用户主动撤回与来源已不可用的取消状态不计入。Worker 重启后从数据库重新采样。迁移
`20261125_0050` 添加两个部分索引。若线上 outbox 较大，部署时需预算索引创建对写入的影响。

可选 `subject_key` 仅用于数据库内的精确主题匹配和优先排序。正文检索、查询向量、重排以及
其他候选的召回都使用原 `query`。

`memory_http_request_duration_seconds` 提供接口处理耗时的直方图，失败请求也记录耗时。
path 标签使用路由模板，未匹配路径统一为 unmatched，避免把用户输入或具体 ID 放进标签。
例如可用 `histogram_quantile(0.95, sum by (le, path)
(rate(memory_http_request_duration_seconds_bucket[5m])))` 观察各接口的 P95 处理延迟。
该指标截止到响应头就绪，客户端网络传输耗时需由网关或客户端另外测量。

召回阶段耗时可通过 `memory_recall_stage_duration_seconds` 查看，按画像查询、候选检索、
查询向量生成和重排分组。Worker 由独立进程提供指标。Compose 网络内可采集
`http://worker:9091/metrics`。独立运行时设置 `MEMORY_WORKER_METRICS_PORT` 启用，
默认仅监听回环地址，可用 `MEMORY_WORKER_METRICS_HOST` 调整。该端点无鉴权，
应放在受控的监控网络内。`memory_worker_deletion_duration_seconds` 记录有实际工作或
发生错误的删除尝试耗时，包含数据库领取操作。
