# 使用指南

## 使用指引

部署及升级步骤见[运维手册](operations.md)。

- **任务中心**：筛选状态、项目、任务名称；手动提交、取消、失败重试（项目已准备基线时须先人工确认远端状态）、审查、续接、成果下载与按需日志。页面统计当天已报告的 token / 积分，未知并不等于 0。
- **执行器**：刷新账户模型（Worker 短时启动官方 ACP `initialize` / `session/new`，只读模型信息，不发推理，不启动常驻网关）。等待状态成功后刷新页面，勾选许可模型、设置默认模型并启用强制白名单。账号返回的倍率是参考，不代表剩余余额。Auto / Fast 等别名内部路由由 CLI 控制；若需固定模型，请勾选具体模型 ID。模型供应、执行参数以实际账户返回为准。旧版曾验证真实账户模型目录；当前候选的真实 CLI、账户及管理 Skill 发现须单独验收。最小调用测试可能消耗积分。CLI 登录仍通过官方交互（见下），后台不会收集账号密码。
- **设置**：可选上下文窗口 `default/auto/max/64k/128k` 等（明确枚举的模型窗口会提前校验，未知能力仍由 CLI 执行）、最大回合数（默认 20）、推理强度（按模型能力）、并发、超时、每日任务数、日志保留与暂停。项目可以覆盖全局参数，任务可以覆盖项目参数；提交时锁定执行参数，领取时若模型被禁用或消失则拒绝，不自动改用其他模型。回合数、窗口不是积分硬上限。
- **项目**：按仓库/基线分支登记，填写项目级 PAT、规则、Hindsight 库及默认执行参数；可停用和进行仓库/分支只读授权检查。读检查不保证 PR 写权限。若更换仓库或基线分支，请新增项目避免串用历史。
- **上下文**：默认精简项目上下文，最多近 3 条同项目已验收摘要（每条 1200 字符，总手递上下文最多 6000 字符），可选项目 Hindsight 只读搜索。独立模式跳过这些自动历史和 Hindsight；项目规则仍生效。明确续接时带前序摘要、上次输入及选择的成果，并继承父任务已保存的模型、窗口、回合数、推理强度和上下文模式（无旧参数记录时采用适用默认值）；该续接接口不单独切换模型。非项目任务省略 artifact_ids 仍会继承全部父输出（兼容旧调用），传 [] 则无父输出，传具体 ID 则仅带所选；新建 CLI 会话；不自动重放整段聊天或原生 CLI session 恢复。跨项目成果引用禁止。
- **草稿 PR 续接**：v0.2 新创建且有已记录交付 commit 的 draft PR，可以追加同分支提交。每次准备、发布前验证 PR 仍开放、草稿、仓库及基线一致、head 未变；不强推、不自动合并。外部修改或旧 PR 缺少交付记录时拒绝续接，请人工审查后新建任务。
- **MCP 接入**：调用 `list_models`、`get_usage`；`submit_task` 可选 model/context_window/max_turns/effort/context_mode 参数，旧调用兼容。接入页可查看并撤销已注册客户端，撤销后须重新授权。MCP Events 与 Codex 仍预留，不启用常驻服务。

每次执行采用官方 CLI `stream-json`，仅解析最终结果明确报告的用量；无最终快照、未报告积分/用量和未上报的实际模型保持未知。`get_usage` 汇总北京时间当日开始的任务，覆盖率按各计数器单独报告。已报告的积分为 0 只表示该记录实际报告零积分，未知不能算作零，部分积分不是完整账单。ChatGPT 的 token 与免费积分余额无法通过本项目直接查询。建议通过官方账户页面核对实际扣费，并以任务耗时、审查成本及 ChatGPT 用量变化判断节省效果。

## WorkBuddy 登录与真实积分核对（仅在明确需要、本人授权时）

本项目安装腾讯官方 npm 包 `@tencent-ai/codebuddy-code`，调用官方 CLI 打印模式，不逆向私有 API、不绕过账号计费。默认使用 CLI 自己的模型配置；不自动切换付费 API 或购买积分。

```bash
cd /opt/b2k-agent-hub
docker compose ps
docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy --version
docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy
```

根据 CLI 的交互提示登录自己的 WorkBuddy/WorkBuddy Code 账号（若需要浏览器，按 CLI 给出的官方登录链接操作）。退出交互后，确认账号页面当前可用免费积分并记录数值；然后运行最小非交互验证：

```bash
docker compose exec -T --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy -p "只回复 OK" --output-format json
```

**验收要求**：命令退出 0、返回有效 JSON、回复 OK；回到官方账号页面确认是否扣减免费积分、是否存在付费使用。免费赠送规则、区域可用性及 CLI 版本可能变化。自动回归使用离线替身，不重复付费冒烟；真实账户扣费与 CLI 登录态恢复应在专门测试授权时核对。若登录失败或 CLI 不支持当前账号，先解决账号登录；不要尝试以 API Key 反代规避限制。

登录成功后在 Web 后台新建工作区任务：`在成果目录写入 hello.txt，内容 B2K_OK，简述检查结果`。等待任务成功，再下载成果核对。明确的 CLI 登录/额度错误只暂停领取；处理账号后，在运行设置取消暂停并保存。若另有独立健康锁（含旧版未分类故障），须先按原恢复证据处理，不能将历史错误文字视为解除依据。其他错误也应检查日志再重新派发，不会自动重试。

## 接入 ChatGPT / 主控

在支持自定义远程 MCP 的 ChatGPT 工作区添加 `https://你的域名/mcp`（Streamable HTTP），使用 OAuth 按页面提示输入管理员密码。工作区需要允许自定义 MCP 和写操作；具体入口以客户端版本为准。其他客户端需要自行支持 OAuth DCR/PKCE。新注册未完成授权时 24 小时后可回收，合法在途授权、已授权和历史记录保留；旧注册不自动猜测是否废弃。容量不足时在「接入」确认并撤销不再使用的客户端。额外 OAuth 回调地址通过 `OAUTH_REDIRECT_ALLOWLIST` 显式配置（精确地址，用空格分隔），不开放任意回调。连接不同客户端前先确认授权范围。可参考 [主控委派规则](../skill/SKILL.md)，由主控自主选择合适任务。

更新 MCP 工具元数据后无需改换服务器地址或重复执行模型来检验。若客户端提供连接／工具刷新入口，先刷新；核对 13 个工具（旧12和新增 `manage_workbuddy`，尤其 `list_models`、`get_usage`）及 `submit_task` 的可选 `model` 参数。可使用无计费的模型列表和用量查询验证。模型 ID 始终以账户发现及已启用名单为准，不写死在 MCP 参数枚举中；强制模型策略在提交和领取时都校验。ChatGPT 可能缓存已审核的工具和输入快照，具体刷新入口与生效时间由客户端及工作区控制，并非 Hub 能强制即时刷新。若仍旧，尝试新的客户端会话核对；必要时重新连接／添加（会重新授权）。不需要为刷新而公开发布私有插件。

| MCP 工具 | 用途 |
|---|---|
| submit_task | 排队，传目标、限制、验收标准，可选 request_id 防重，立即返回 task ID |
| get_task / wait_task / list_tasks | 紧凑状态与摘要；短等待最多 20 秒 |
| get_artifact | 按字符（`text` / `utf8` / `utf-8`）或字节（`base64`）分页读取成果，默认 `text`；使用 `next_offset` 继续 |
| cancel_task | 取消排队或执行中任务 |
| review_task / follow_up | 审查记录、新会话续接及符合条件的草稿 PR 续接 |
| list_projects | 已授权项目列表（不含令牌） |
| get_worker_status | Hub 版本、队列、运行上限、Worker 与 CLI 版本 |
| list_models / get_usage | 已勾选模型及默认策略、当日已报告的用量 |
| manage_workbuddy | 独立授权的管理操作；无管理授权时仅可按条件提交无副作用提议 |

### 任务模式

- text：短分析、整理、转换；返回摘要。
- workspace：输入文件或已有 artifact ID，输出写入 prompt 指定的成果目录；MCP 输入用 base64，每文件 8 MiB、合计 16 MiB、最多 32 个文件。大文件使用独立授权存储或 GitHub，而非把完整内容塞进聊天。
- project：项目 GitHub 快照、本地工作副本、差异回传；Hub 负责建独立分支和草稿 PR，默认从登记的目标分支固定基线开始，不自动合并。没有代码变化就不建 PR。v0.2 可安全续接本版本生成且未改变的开放草稿 PR；v0.1 交付的旧 PR 不自动续写。

### GitHub 授权

在 GitHub 创建 fine-grained PAT，**只选择一个允许委派的仓库**，权限 Contents: Read and write、Pull requests: Read and write（Metadata read 自动授予），设置到期时间。后台项目页输入 owner/repo、目标分支、Token 和项目规则。不同仓库分别授权。保护主分支，草稿 PR 的 CI 行为由仓库控制。

Hub 固定源 commit、下载 GitHub 存档并交给 Worker，不把 GitHub Token 传给 CLI。Worker 返回差异，Hub 校验路径并用 Git Data API 提交到 `agent-hub/<task-id>`。禁止修改工作流、Git 配置、子模块配置、常见密钥配置；不支持 symlink/submodule/special file 快照。仓库压缩包不超过 16 MiB、解包不超过 80 MiB、每个文件不超过 8 MiB、最多 6000 条目；每任务最多 32 个变更、16 MiB。适合小型项目。发布失败可能留下独立分支，后台错误提示检查草稿分支，先审查再手动修复；不会自动重复创建 PR。

### Hindsight 项目知识（可选）

在 `.env` 配置 `HINDSIGHT_MCP_URL=https://...`（Streamable HTTP MCP 完整 endpoint）与 `HINDSIGHT_TOKEN`（如需 Bearer）。在项目页绑定知识库 ID，明确禁止 `personal`。Hub 仅在精简项目上下文模式下根据任务 brief 调用 **search_knowledge_bank**，固定项目 bank_id、低预算、最多 1500 token，向 Worker 注入有限参考资料。没有写入、任意工具调用或主动访问其他库的能力。该版本为任务开始时一次只读检索，并非 Worker 持续查询 MCP；实际 Hindsight 服务联调待验证。优先使用仅具备该文档库读取权限的服务凭据。检索失败降级到仓库上下文。

## WorkBuddy 管理（仅 HTTPS）

原 12 个 MCP 工具名称、schema、说明和注解保持不变，第 13 个工具为 `manage_workbuddy`。仍是同一个 Hub / Worker 双容器，不增加常驻服务。普通任务不能伪装管理命令，也不能从任务附件安装 Skill。

1. 在「管理」页核对 CLI 2.192.0、Hub/Worker 兼容状态，输入管理员密码开启远程管理。全局开关不自动提升任何连接。
2. 让需要授权的现有 MCP 连接调用 `manage_workbuddy(operation="status")`。尚未配对且具备有效 OAuth family 的连接返回 3 分钟有效的配对码和连接 ID，不返回管理状态或 revision。在「管理」页输入配对码，核对客户端与连接 ID，输入管理员密码确认（默认全部权限组、30 天，按需指定组及 1 / 7 / 30 天）。仅当前连接获得管理权限；同名客户端甚至同一 client ID 的其他连接不继承。配对不改变 OAuth scope，正常凭据刷新保留已授权限和原有效期。支持原 OAuth `worker.manage` 请求的客户端也可按原授权页直接授权。过旧、无 family 的旧令牌必须先正常重新授权一次，才能识别具体连接。
   已配对的连接再次调用 `status` 可读取当前 revision（需有状态读取组）。撤销管理权限、关闭总开关、过期、恢复或升级不会复活旧授权；原任务权限继续有效，管理需重新配对。Hub 不控制 ChatGPT 自身的工具确认。
3. 未配对的有效 jobs family 仅能提交无副作用提议，须由 owner 核对实际差异后批准。新/扩大模型、可能增费的设置、清理、解除健康锁仍须精确确认。每日任务数不是金额上限，目录倍率不是账单。
4. 只允许两个内置批准包：`tdd` 与 `verification-before-completion`。安装、启停、经审核版本更新、可恢复移除和回滚受固定 manifest、digest、generation 校验；固定保护卷由 root supervisor 管理，UID10001 只读。禁用仅影响托管版本，不删除用户或项目同名 Skill。验证分别记录文件字节完整性、特定 ACP 会话的发现/来源证据及调用状态；仅文件存在、同名或模型自述不能证明选中准确来源。无可信发现或没有账号时报告 unknown/失败，不等同于真实调用。固定 CLI 下的原生加载及真实目标客户端验收仍以[验收记录](acceptance.md)为准。**本版没有 required Skill profile，不保证自动/实际调用，不将 ACP 发现推广为所有普通 `-p` 任务。** 安装时不会自动提交任务、模型调用或登录。

MCP 管理写提供 `request_id`（同内容重试沿用，主动再做换新键）；使用当前 `expected_revision`（紧急暂停与 jobs-only 提议例外）。Skill 写另提供 `expected_generation` 与精确已审核包 digest，读取 `skills.list` 获取托管清单。操作状态用 `operation.status` 查询，`queued` 和 `running` 不是生效。维护/故障/待对账状态不会自动 resume。管理 API 不提供 shell、宿主机、Docker、凭据读取、任意 URL、外部脚本或未审核包安装。

固定包 SHA-256：

| Skill | 批准 package digest |
|---|---|
| tdd | `5927bdd61678c882ae3969ea63a251c2b552908313c939e8a8f8b65c36bc54d9` |
| verification-before-completion | `913d733c2c5b7b5ddd7065e812c775c31d4d980dcb12f374a729d614b30d5008` |

### 管理操作与参数

| 类别 | operation |
| --- | --- |
| 状态与审计 | `status`、`operation.status`、`operation.cancel`、`audit.list` |
| Skill | `skills.list`、`skills.verify`、`skills.install`、`skills.update`、`skills.disable`、`skills.remove`、`skills.rollback` |
| 模型 | `models.refresh`、`models.configure` |
| 执行设置 | `settings.get`、`settings.update` |
| 队列 | `queue.pause`、`queue.resume`、`queue.configure`、`queue.clear_health` |
| 存储 | `storage.inspect`、`cache.cleanup` |

先调用 `status` 或 `skills.list` 获取当前 revision 和 generation，再发起精确操作。管理查询所需权限因 operation 而异；`skills.verify`、`storage.inspect` 等虽是检查，也需要专用 Worker 作业，提供 `request_id` 和当前 `expected_revision`。其他写操作须携带当前 `expected_revision`（紧急暂停、jobs-only 提议等按接口规则例外）；安装、更新、回滚须提供 `skill_id`、`package_digest`、`expected_generation`，禁用和移除须提供 `skill_id`、`expected_generation`。查看操作状态或取消使用 `operation_id`；取消只允许未生效的状态。

`committed_confirmed` 表示已核对生效；`failed_no_effect`、`rolled_back_confirmed`、`expired_unapplied`、`cancelled_unapplied` 是有明确证据的终态。遇到 `needs_recovery`，保留原操作及回执并人工核对，不重复派发。高风险变更必须按后台显示的实际差异确认。

### 设计参考与扩展

- [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk)：直接使用 FastMCP Streamable HTTP、OAuth 注册和 PKCE，不自制协议。
- [WorkBuddy Code CLI 官方参考](https://www.codebuddy.cn/docs/cli/cli-reference)：使用官方安装、账号登录、ACP 模型发现及 print stream-json。
- [GitHub Git 数据 API](https://docs.github.com/rest/git)：固定基线、独立 branch、draft PR，类似成熟 coding-agent PR 交付流程。
- SQLite WAL、短事务、心跳租约与可靠状态机；无需 Redis。超时和失联进入状态机及回执对账，不自动重复执行已知任务。
- `Executor` 接口与 `Codex` 占位类为未来 Codex CLI；当前拒绝非 WorkBuddy executor。
- `events` outbox 持久化 seq/event/task_id/payload；后续适配 MCP Events/A2A 通知，不宣称当前客户端支持推送。当前使用短等待或查询。
