# B2K Agent Hub

**v0.4.0 · 单用户、自托管、云端 AI 任务委派。**

ChatGPT / Codex 等主控通过 MCP 派发任务；WorkBuddy Code CLI 在非特权容器内执行。主控保留架构设计、风险判断与最终验收。无需本地 Codex、Redis、PostgreSQL、前端构建链或模型 API 转发。

```text
ChatGPT / Dot / future Codex
        │ HTTPS + OAuth + MCP
        ▼
Hub (Python + official MCP SDK + SQLite)
        ├─ Web 管理后台 / 任务 / 成果 / 事件 outbox
        ├─ GitHub 项目授权 → 独立分支 → Draft PR
        ├─ Hindsight 项目文档库（可选，只读检索）
        └─ Worker 私有协议 → WorkBuddy Code CLI → Shell / 文件
                           ↳ 私有持久结果目录 → Hub 事务回执
```

[项目需求、验收标准与本轮实测记录](docs/acceptance.md)

## 一键部署（Debian / Ubuntu + Docker Compose v2）

准备 Docker、Compose v2、Git、OpenSSL、可信本机 Python 3。推荐 1 核 2 GiB、30 GB；默认并发 1。初次测试无需域名。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh)
```

安装器提供两个模式，生成随机密码并启动 Hub / Worker，默认目录 `/opt/b2k-agent-hub`。源码不含账号、令牌或用户配置。需要 root 或可管理 Docker 及目录权限的用户。不要把输出中的管理员密码发给模型。

### 1. IP + 端口（临时测试，默认）

安装时选 **1**，输入 VPS IPv4 和后台端口（默认 8765），完成后直接访问 `http://VPS_IP:8765`。无需配置 1Panel 反代、域名或 TLS。可正常在后台新建文本/工作区任务、验证 CLI 登录和免费积分、查看结果及下载成果。此模式不注册 MCP/OAuth 端点，也禁用 GitHub 项目、凭据配置和远程 WorkBuddy 管理。

**HTTP 不加密**：建议先在云防火墙或宿主机防火墙限制该 TCP 端口仅允许自己的来源 IP（Docker 发布端口要结合其防火墙规则），仅处理测试数据。若能使用 SSH 隧道，安装时填写 `127.0.0.1`，v0.2.1 会自动绑定回环地址。已有安装修改绑定地址也需要先完成下文的冻结/冷备份流程，再重建并核对端口映射。不要在公网 HTTP 模式中提交秘密、个人资料或生产任务；测试结束后及时切换 HTTPS。HTTP 后台的密码不会继续作为 HTTPS 管理员密码。

非交互安装示例（将示例地址替换为实际 VPS IPv4）：

```bash
HUB_BASE_URL=http://203.0.113.10:8765 bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh) --setup
```

### 2. HTTPS 域名（正式 MCP 接入）

安装时选 **2**，输入 HTTPS 域名。已有 IP 测试部署切换 HTTPS 时，先关闭所有外部及本机绕行入口，按照[运维与迁移](#运维与迁移)执行最终密封冷备份，再在升级命令增加 `--https`，明确 HTTPS 域名。保留已有 SQLite、任务成果及 WorkBuddy 登录目录；从 HTTP 切换会生成新管理员密码，原 HTTP 会话不能继续用于管理。不得把已有正式 HTTPS 安装降级为 HTTP 测试模式。

- **已有 1Panel / Nginx**：在面板建站，反代 `http://127.0.0.1:8765`（如果安装时修改了端口，使用该端口），保留原始 Host 头、启用 HTTPS、禁止外部访问 `/worker/*`，请求体上限建议 48 MiB、超时至少 60 秒。不需要另起反代。
- **空白 VPS**：80/443 无占用且 DNS 已生效，可使用内置 Caddy 自动 TLS。安装时：
  ```bash
  ENABLE_CADDY=1 bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh) --https
  ```
  从已安装测试模式切换时必须先完成密封冷备份，并在 `--upgrade ... --confirm-ingress-blocked --https` 命令前添加 `ENABLE_CADDY=1`。

打开域名并使用安装器输出的随机密码登录后台。健康检查：`curl -fsS https://你的域名/healthz`。

以下为旧版历史修复记录，旧部署命令不适用于 v0.4.0 迁移。请以本 README 当前「运维与迁移」为准。

**从 v0.1.1 修复容器启动权限错误**（`PermissionError: /app/hub/__init__.py`）：

```bash
cd /opt/b2k-agent-hub
git pull --ff-only
docker compose build hub worker
docker compose up -d
docker compose ps
```

无需重新安装或删除数据；不要使用 `--no-cache`。v0.1.2 镜像在构建阶段规范化源码权限，并使用实际非 root UID 测试导入，保留 .env、SQLite 和 WorkBuddy 登录目录的私有权限。

**v0.1.3 浏览器登录 / MCP 授权修复**：安全响应头使用 `strict-origin`，避免浏览器表单 POST 把 Origin 变成 null，同时保留严格同源校验。已有安装只须更新并重建 Hub：

```bash
cd /opt/b2k-agent-hub
git pull --ff-only
docker compose build hub
docker compose up -d --no-deps hub
```

无需重新安装 Worker 或重新登录 WorkBuddy。

v0.1.4 修复 OAuth 确认后回跳：授权 POST 返回单独的成功页，由正常浏览器导航返回回调地址，保留可点击链接，不受表单 CSP 跨域重定向影响。五分钟内重复确认返回同一个尚未兑换的授权码，不再消费新的授权请求；已兑换的授权码仍不可重复使用。升级后从 ChatGPT 重新发起一次连接（升级前失效的请求无法恢复）。

## v0.2.1 修复

- 领取前复核模型策略，执行前检查取消和租约。模型目录发生变化时仍可暂停队列。Hub 启动时和运行期间独立清理失联任务。
- 只从最终事件取结果与计量。新任务日志只保留运行诊断，历史日志按原保留期限处理。修复长中文标题续接、文件路径冲突及审查选项回显。
- 发布草稿期间禁止取消或重复完成。发布结果、文件和任务状态一起落库。项目任务的 `repo-review.patch` 留给自动差异收集器，实际变更以 GitHub diff 为准。
- 同时更新 Hub 与 Worker，执行器页分别显示两个服务和 CLI 版本。备份会先检查归档，再生成目标文件，只恢复原本运行的服务。

## v0.3.0 可靠性更新

- **提交请求键**：MCP `submit_task` / `follow_up` 可选 `request_id`（1–128 个字母、数字、点、下划线、冒号或短横线）。单用户全局作用域，同一键与同一内容返回原任务 ID；内容不同则拒绝。重试一次丢失响应时保留原键；主动重做用新键。未设置时保持旧调用行为。后台生成任务、续接、测试及手动重试也使用表单请求键。
- **持久结果回传**：执行完成先将结果原子写入 `data/outbox`（仅 Worker 监督进程可读），再清理工作区。Hub 终态事务一并写入回执。回包丢失时先查回执；仍合法运行的租约可以补传同一份结果或续租，不重新执行模型；发布中等待回执，不重复创建草稿 PR。过期或不匹配的回执保留为 `.unresolved` 供人工检查，不改写终态。
- **积分及模型**：兼容 CLI 旧 `sessionCost` 和 [终态 turnUsage 快照](https://www.workbuddy.ai/docs/cli/stream-json-turn-usage)，不叠加两种协议。区分积分完整、部分、未知和显式零；实际模型仅使用 CLI 上报字段。统计已报告覆盖率，不把每日任务数、参考倍率或 token 当成实际余额。
- **小内存与运维**：二进制成果读取数据库范围；文本按块校验并读取对应字符，保留原 offset 协议。CLI 默认固定 2.192.0，仍支持显式其他版本。备份前原子锁住新任务及模型领取，忙时拒绝备份而不强制中断。设置页显示 SQLite/WAL 与附件大小。

只使用离线替身进行本版自动回归，不为验证而派发真实计费/生产任务。主控 GPT 节省的 token 是第一 KPI，Worker token/积分是第二；优先短摘要、成果索引、精确分片和有效任务拆分，不能把 Worker token 或工具返回字节直接当作主控节省。真实 A/B 按本人安排另行核验。本版未扩大 Codex 或改变双容器架构。

## v0.3.1 部署修复

- Worker 镜像包含用量解析模块。构建时以 UID 10001 在镜像内执行一次离线任务，检查结果、用量、文件收集和回传记录。安装器会核对当前 Hub、Worker、CLI 的版本及 SQLite 快速检查结果。普通升级保留管理员密码，终端仅在新建或重置密码时显示它。
- 修正备份和恢复解锁命令的 Compose 参数。模型刷新超过租约后，即使 Worker 已离线，Hub 和备份脚本也能清理过期状态。
- 领取含附件或项目快照的任务时，Hub 分块发送 JSON。接口与文件大小上限保持不变。
- 执行器页显示最近连接时间、回传目录占用、待回传和待核对数量。发生异常后显示错误类别和最近重试时间。错误类别和重试时间随 Worker 进程重启清空，待处理文件保留。
- 回执查询或结果上传收到 HTTP 400、413、422 时保留原文件为 `.unresolved`。损坏记录也会单独保留。短时网络异常先查回执，只有落盘后 60 秒内且原租约有效时才允许为补传续租。后续仍可在有效租约内补传，过期后转人工核对。原任务由 Hub 超时清理，期间可能暂占并发名额。不会自动重跑模型或重新发布 PR。

若 v0.3.0 任务出现 `No module named 'hub.usage'`，CLI 可能已经执行，升级不能恢复未收集的成果。请先核对任务日志、账户扣费和草稿分支，避免重复执行。

## v0.3.2 MCP 与运行可靠性补丁

- 保留现有 12 个 MCP 工具及原有参数。7 个纯查询工具声明只读；提交、续接、取消、审查和具有过期记录清理副作用的状态查询仍按非只读处理。成果编码明确为 `text`（UTF-8，兼容 `utf8` / `utf-8`）或 `base64`。短等待按剩余时间睡眠，终态立即返回。
- 新任务及账户模型刷新只交给版本与 Hub 一致的 Worker。旧版本或未报告版本仍可上报状态、完成已有合法租约中的结果和对账，不会因升级期间版本短暂不一致而领取新任务。请同时重建两个服务。
- 工作区初始化（含子目录）或存储异常会尝试持久化失败结果并暂停队列。并发领取返回及 CLI 启动前再次核对 Worker 停止状态，避免故障发现后启动新的 CLI；仅工作区故障时，已领取但未执行的任务会记录可靠失败并继续对账。若回传目录也不可写或落盘未确认，则硬停并保留记录／诊断，不伪造回执，未确认任务可能需等租约过期后进入中断状态。核对任务、工作区及回传记录，修复存储后重启 Worker，再按需恢复队列。
- 登录和 OAuth 授权表单总量上限 16 KiB，管理后台操作表单 256 KiB；超限、异常长度、畸形或非 UTF-8 编码和未完整关闭／关闭后附加数据的 multipart 表单明确拒绝，正常中文及无文件的完整 multipart 文本表单仍可提交。不改变 MCP 附件及 Worker 私有协议上限。

## v0.3.3 交付与运行修复

- 项目包含代码改动时，只有 Hub 确认成功并返回 PR 地址，Worker 才删除对应回传记录。发布失败、取消或回执不完整时保留私有副本，即使普通成果已满、补丁过大或首个确认包丢失。续接在最后一次远端读取后重新确认发布租约，剩余时间不超过 20 秒时停止新的分支或 PR 写入。在途请求仍需人工对账。
- 读取成果子目录出错时任务失败，已收集的有效文件仍可检查。超出文件系统单段 255 字节限制的仓库路径只影响本单。Git 报告空间、配额或存储故障时会暂停领取。心跳等待期间仍监管 CLI 截止时间，合法 Unicode 行分隔符不再打断终态和用量解析。
- 执行器页可以一次保存模型、白名单、上下文窗口和推理强度。模型下架后可保留强制白名单，选新模型并把窗口恢复为 `default`、推理强度恢复为 CLI 默认。已排队的参数保持原值，领取时仍校验。
- `list_models` 的 `enabled` 为账户列表和勾选项的交集。原设置见 `configured_enabled` 和 `configured_default`。若 `default_available=false`，`default` 为空并附带 `warning`，请先检查模型策略。值为 `null` 表示 CLI 默认或能力未确认。不会擅自切换模型。
- 单个 Hub 进程内，达到 1 MiB 的 MCP 请求体串行处理，分块请求按累计字节判断。小查询、Worker 心跳和原有附件上限保持不变。建议保留默认 256 MiB Hub 配额，勿同时大量传输文件与仓库快照。

### 手动找回未发布的改动

先从任务详情取得 32 位任务 ID，检查 GitHub 任务分支、提交及草稿 PR。若已发生远端写入，请先核对差异，避免重复提交。对 Worker 的 `data/outbox/<任务ID>.unresolved`，可在安装目录用下列命令只读导出。需要本机 Docker 管理权限，实际文件应私下保存。

```bash
cd /opt/b2k-agent-hub
(
  set -eu
  umask 077
  read -r -p '任务 ID: ' id
  [[ "$id" =~ ^[0-9a-f]{32}$ ]] || exit 1
  dest=$(mktemp -d)
  docker compose exec -T worker python3 -m worker.recovery "$id" > "$dest/changes.tar"
  tar -tf "$dest/changes.tar"
  printf '私有恢复文件 %s\n' "$dest/changes.tar"
)
```

归档内 `files/` 保存新内容，`manifest.json` 记录原路径、删除项、Git 模式和内容 SHA-256（删除项无内容）。导出文件权限为 0600，执行位按清单人工恢复。命令不会发布、重新执行、移除原记录或导出租约及诊断日志。代码本身可能含敏感数据。请在独立目录核对，确认恢复完成后再将对应记录移到私有归档。没有改动、仍有 guard 或文件损坏时不会导出。旧版本已经删除的副本无法补回。

## v0.3.4 注册、响应与项目交付修复

- OAuth 动态客户端注册的请求体上限为 16 KiB。Hub 在解析 JSON 前累计实际字节，分块发送或省略 `Content-Length` 时同样生效。超限返回 HTTP 413，冲突或不一致的长度返回 400。原有登录表单和 MCP 上传限制保持不变。
- Worker 先收集普通成果，再检查 Git 变更。变更超过 32 项、路径不安全或文件超限时，任务失败且不发起 PR，已收集的合规报告仍可从任务详情或 `get_artifact` 取回。
- Worker 接口、管理后台、OAuth 和 MCP 工具的同步数据库操作移到后台线程。等待 SQLite 写锁的请求仍需排队，`/healthz` 可以继续响应。任务并发设置、事务和租约规则保持不变。
- 审查补丁和候选提交取自同一份 Git 暂存快照。遇到 `.gitattributes` 换行转换时，上传内容按 Git 暂存后的字节确定，保留二进制内容和可执行位。工作区文件和暂存对象都要满足原有体积限制。Worker 会用源提交的 Git 树核对基线。若归档因 `export-ignore` 等规则缺少内容，无法重建相同基线，Worker 会省略可选的 `repo-review.patch`，请在草稿 PR 中核对变更。

这是 v0.3.4 的历史记录；v0.4.0 升级/权限与备份规则见当前章节。

## 使用指引

v0.4.0 迁移必须使用下面的冻结、最终密封快照、实际镜像核验及显式放行流程。原地普通升级保留兼容的 jobs 授权与数据；管理权限默认关闭，需要新的明确授权；恢复历史快照必须重新授权。禁止直接 `git pull && bash install.sh` 覆盖运行中的现有实例。

- **任务中心**：筛选状态、项目、任务名称；手动提交、取消、失败重试（项目已准备基线时须先人工确认远端状态）、审查、续接、成果下载与按需日志。页面统计当天已报告的 token / 积分，未知并不等于 0。
- **执行器**：刷新账户模型（Worker 短时启动官方 ACP `initialize` / `session/new`，只读模型信息，不发推理，不启动常驻网关）。等待状态成功后刷新页面，勾选许可模型、设置默认模型并启用强制白名单。账号返回的倍率是参考，不代表剩余余额。Auto / Fast 等别名内部路由由 CLI 控制；若需固定模型，请勾选具体模型 ID。真实账号探测验证 CLI 2.192.0 的 ACP 接口返回 26 个模型及执行参数；模型供应以实际账户为准。点击最小调用测试将消耗积分。CLI 登录仍通过官方交互（见下），后台不会收集账号密码。
- **设置**：可选上下文窗口 `default/auto/max/64k/128k` 等（明确枚举的模型窗口会提前校验，未知能力仍由 CLI 执行）、最大回合数（默认 20）、推理强度（按模型能力）、并发、超时、每日任务数、日志保留与暂停。项目可以覆盖全局参数，任务可以覆盖项目参数；提交时锁定执行参数，领取时若模型被禁用或消失则拒绝，不自动改用其他模型。回合数、窗口不是积分硬上限。
- **项目**：按仓库/基线分支登记，填写项目级 PAT、规则、Hindsight 库及默认执行参数；可停用和进行仓库/分支只读授权检查。读检查不保证 PR 写权限。若更换仓库或基线分支，请新增项目避免串用历史。
- **上下文**：默认精简项目上下文，最多近 3 条同项目已验收摘要（每条 1200 字符，总手递上下文最多 6000 字符），可选项目 Hindsight 只读搜索。独立模式跳过这些自动历史和 Hindsight；项目规则仍生效。明确续接时带前序摘要、上次输入及选择的成果，并继承父任务已保存的模型、窗口、回合数、推理强度和上下文模式（无旧参数记录时采用适用默认值）；该续接接口不单独切换模型。非项目任务省略 artifact_ids 仍会继承全部父输出（兼容旧调用），传 [] 则无父输出，传具体 ID 则仅带所选；新建 CLI 会话；不自动重放整段聊天或原生 CLI session 恢复。跨项目成果引用禁止。
- **草稿 PR 续接**：v0.2 新创建且有已记录交付 commit 的 draft PR，可以追加同分支提交。每次准备、发布前验证 PR 仍开放、草稿、仓库及基线一致、head 未变；不强推、不自动合并。外部修改或旧 PR 缺少交付记录时拒绝续接，请人工审查后新建任务。
- **MCP 接入**：新增 `list_models`、`get_usage`；`submit_task` 可选 model/context_window/max_turns/effort/context_mode 参数，旧调用兼容。接入页可查看并撤销已注册客户端，撤销后须重新授权。MCP Events 与 Codex 仍预留，不启用常驻服务。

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

**验收要求**：命令退出 0、返回有效 JSON、回复 OK；回到官方账号页面确认是否扣减免费积分、是否存在付费使用。免费赠送规则、区域可用性及 CLI 版本可能变化。本版只做离线回归，不重复付费冒烟；真实账户扣费与 CLI 登录态恢复应在专门测试授权时核对。若登录失败或 CLI 不支持当前账号，先解决账号登录；不要尝试以 API Key 反代规避限制。

登录成功后在 Web 后台新建工作区任务：`在成果目录写入 hello.txt，内容 B2K_OK，简述检查结果`。等待任务成功，再下载成果核对。若识别到登录/额度错误，队列自动暂停；修复后在设置恢复。其他错误也应检查日志再重新派发，不会自动重试。

## 接入 ChatGPT / 主控

在支持自定义远程 MCP 的 ChatGPT 工作区添加 `https://你的域名/mcp`（Streamable HTTP），使用 OAuth 按页面提示输入管理员密码。工作区需要允许自定义 MCP 和写操作；具体入口以客户端版本为准。其他客户端需要自行支持 OAuth DCR/PKCE；额外 OAuth 回调地址通过 `OAUTH_REDIRECT_ALLOWLIST` 显式配置（精确地址，用空格分隔），不开放任意回调。连接不同客户端前先确认授权范围。可参考 [主控委派规则](skill/SKILL.md)，由主控自主选择合适任务。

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

### 任务模式

- text：短分析、整理、转换；返回摘要。
- workspace：输入文件或已有 artifact ID，输出写入 prompt 指定的成果目录；MCP 输入用 base64，每文件 8 MiB、合计 16 MiB、最多 32 个文件。大文件使用独立授权存储或 GitHub，而非把完整内容塞进聊天。
- project：项目 GitHub 快照、本地工作副本、差异回传；Hub 负责建独立分支和草稿 PR，默认从登记的目标分支固定基线开始，不自动合并。没有代码变化就不建 PR。v0.2 可安全续接本版本生成且未改变的开放草稿 PR；v0.1 交付的旧 PR 不自动续写。

### GitHub 授权

在 GitHub 创建 fine-grained PAT，**只选择一个允许委派的仓库**，权限 Contents: Read and write、Pull requests: Read and write（Metadata read 自动授予），设置到期时间。后台项目页输入 owner/repo、目标分支、Token 和项目规则。不同仓库分别授权。保护主分支，草稿 PR 的 CI 行为由仓库控制。

Hub 固定源 commit、下载 GitHub 存档并交给 Worker，不把 GitHub Token 传给 CLI。Worker 返回差异，Hub 校验路径并用 Git Data API 提交到 `agent-hub/<task-id>`。禁止修改工作流、Git 配置、子模块配置、常见密钥配置；不支持 symlink/submodule/special file 快照。仓库压缩包不超过 16 MiB、解包不超过 80 MiB、每个文件不超过 8 MiB、最多 6000 条目；每任务最多 32 个变更、16 MiB。适合小型项目。发布失败可能留下独立分支，后台错误提示检查草稿分支，先审查再手动修复；不会自动重复创建 PR。

### Hindsight 项目知识（可选）

在 `.env` 配置 `HINDSIGHT_MCP_URL=https://...`（Streamable HTTP MCP 完整 endpoint）与 `HINDSIGHT_TOKEN`（如需 Bearer）。在项目页绑定知识库 ID，明确禁止 `personal`。Hub 仅在精简项目上下文模式下根据任务 brief 调用 **search_knowledge_bank**，固定项目 bank_id、低预算、最多 1500 token，向 Worker 注入有限参考资料。没有写入、任意工具调用或主动访问其他库的能力。该版本为任务开始时一次只读检索，并非 Worker 持续查询 MCP；实际 Hindsight 服务联调待验证。优先使用仅具备该文档库读取权限的服务凭据。检索失败降级到仓库上下文。

## v0.4.0 WorkBuddy 管理（仅 HTTPS）

原 12 个 MCP 工具名称、schema、说明和注解保持不变，第 13 个工具为 `manage_workbuddy`。仍是同一个 Hub / Worker 双容器，不增加常驻服务。普通任务不能伪装管理命令，也不能从任务附件安装 Skill。

1. 在「管理」页核对固定 CLI 2.192.0、Hub/Worker 实际镜像 ID 和兼容状态。默认 **仅任务，管理已关闭**。确认后输入管理员密码开启管理。页面显示 **后台允许，MCP 需一次重新授权**。
2. 对所需 MCP 连接重新授权一次，客户端明确请求 `worker.manage`，授权页自行勾选 WorkBuddy 管理（30 天；其他连接不提升权限）。页面显示 **管理已激活**，正常的已审核 Skill 变更、读取/验证、暂停等按授权直接执行。撤销特定管理权限或关闭总开关会永久降权为 jobs-only，不需要作废原 12 工具，重新开启也不会复活旧管理授权。Hub 不控制 ChatGPT 自己的工具确认。
3. 如果目标客户端不支持新 scope，则不授管理权。新 jobs-only family 可提交无副作用提议，owner 核对实际差异并明确审批后才执行；旧 legacy token 仍可用原工具但不能自动识别为新提议身份。新/扩大模型、可能增费的设置、清理、解除健康锁须精确确认。每日任务数不是金额上限，目录倍率不是账单。
4. 只允许两个内置批准包：`tdd` 与 `verification-before-completion`。安装、启停、同版更新、可恢复移除和回滚受固定 manifest、digest、generation 校验；固定保护卷由 root supervisor 管理，UID10001 只读。禁用仅影响托管版本，不删除用户或项目同名 Skill。验证分别报告文件字节与**该次真实 ACP 会话**的发现。碰撞时 qualified 名可能独立出现；无可信发现则报告 unknown。**本版没有 required Skill profile，不保证自动/实际调用，不将 ACP 发现推广为所有普通 `-p` 任务。** 安装时不会自动提交任务、模型调用或登录。

MCP 管理写提供 `request_id`（同内容重试沿用，主动再做换新键）；使用当前 `expected_revision`（紧急暂停与 jobs-only 提议例外）。Skill 写另提供 `expected_generation` 与精确已审核包 digest，读取 `skills.list` 获取托管清单。操作状态用 `operation.status` 查询，`queued` 和 `running` 不是生效。维护/故障/待对账状态不会自动 resume。管理 API 无 shell、宿主机、Docker、凭据读取、任意 URL、外部脚本或非审核包入口。

固定包 SHA-256：

| Skill | 批准 package digest |
|---|---|
| tdd | `5927bdd61678c882ae3969ea63a251c2b552908313c939e8a8f8b65c36bc54d9` |
| verification-before-completion | `913d733c2c5b7b5ddd7065e812c775c31d4d980dcb12f374a729d614b30d5008` |

## 运维与迁移

**重要：暂停队列不等于冻结全部写入口。** 升级 / 回滚 / 恢复必须先关闭所有外部和本机入站写（包括直接端口、反代、其它 MCP 客户端），核对执行中/发布中/目录刷新、普通回执 outbox 和管理 journal；不要删除待核对内容。

### 已运行 v0.3.4 等旧版本 → v0.4.0

旧版本没有新版全写栅栏，最终快照前必须在外部停止**全部**入口，新旧服务不可并行写。先完成旧任务/发布/回执对账，停止 Hub 与 Worker，再取新版安装文件（勿先启动新版）：

```bash
cd /opt/b2k-agent-hub
# 确认所有外部和本机入口均关闭，核对所有旧任务/PR/目录与回传。
docker compose stop worker hub
git pull --ff-only
# 0.3.4 必须与实际停止镜像内 VERSION 一致；不同旧版替换实际版本。
bash scripts/backup.sh --legacy-cold --confirm-ingress-blocked --confirm-reconciled 0.3.4 /root/agent-hub-final.tar.gz
bash install.sh --upgrade /root/agent-hub-final.tar.gz --confirm-ingress-blocked
```

安装器核对归档的每个文件、实际停止的旧镜像 ID、SQLite；不允许普通 `bash install.sh` 重建已有数据库。原地升级只在恢复态验证，管理默认禁用，不自动解除栅栏。新服务启动后核对实际版本/digest、任务、成果、模型与旧 jobs token；使用下方本机放行办法。CLI override 未核验则远程管理关闭。

### v0.4.0 起普通备份和后续最终升级快照

```bash
cd /opt/b2k-agent-hub
# 普通备份：先冻结→排空→密封→物理停机→归档→成功后才重启/解除
bash scripts/backup.sh /root/agent-hub-backup.tar.gz

# 升级/回滚前最终快照：关闭所有外部/本机入口，备份后保持密封且两端停止
bash scripts/backup.sh --leave-stopped /root/agent-hub-final.tar.gz
# 仅在选定、已验证的候选提交上进行安装；不要先打开入口
bash install.sh --upgrade /root/agent-hub-final.tar.gz --confirm-ingress-blocked
```

冻结期间拒绝新入站写，已有合法回执可对账；受控本机紧急暂停和撤权保留，密封物理停机后不做业务写。若未排空/备份或启动失败，保持冻结/密封，检查原因后以相同 epoch 重试（`--resume-epoch EPOCH`）；绝不因脚本退出自动放行不确定结果。

### 历史快照恢复（不是原地普通升级）

保存当前数据；仅在**独立、未存在的新目录**离线验证并恢复经过密封的私有归档：

```bash
bash scripts/restore.sh --confirm-isolated-offline /root/agent-hub-final.tar.gz /绝对路径/新隔离目录
```

恢复工具核对归档清单、哈希、SQLite、托管数据与日志，重新产生管理员密码和内部 Worker Token、恢复 epoch 与 Worker 身份，旧 OAuth access/refresh/code、网页 session、nonce 和管理 grant 失效。原 GitHub/WorkBuddy 等外部凭据是否仍有效必须人工确认：本应用不能保证撤销外部服务凭据。确认只有指定恢复实例可运行，按源码与该隔离目录部署，使用 `bash install.sh --recover --confirm-ingress-blocked --confirm-external-credentials`，在实际镜像/账号、任务和结果验收前保持恢复栅栏。

在可信本机检查证据，确认上游凭据及结果无未决后，才可明确放行：

```bash
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance state
# 读取上一步返回 recovery EPOCH
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance release-recovery EPOCH --confirm-reviewed --confirm-restored
```

放行不会解除独立健康锁/操作者暂停。若恢复未决或无法确定原操作生效，保留保护门，不重做、不手工编辑回执、不自动回滚未知效果。回退版本必须以最新已确认写的密封快照为基础，不能将早期快照直接覆盖新数据；旧镜像不得在新版恢复态直接开放写入口。

**归档含 SQLite、.env、WorkBuddy 登录、回传及托管日志，是敏感凭据资料。** 私自保存、不上传仓库、不并行运行旧账号副本。Hub 和 Worker 各自的专用控制写余量与磁盘/台账预算会阻止低空间时的新工作；确需释放专用 reserve 的止损/对账后，冷维护核对，恢复空间与专用保留文件后再放行。不可手工清理 journal、receipt/guard 或未知文件。 仅在双端已物理停止、全入口关闭、无未决证据且已有验证快照时，可信本机可重新武装专属控制预留：


```bash
# Hub 专用非稀疏 32 MiB 预留（Hub 自身 UID 和数据卷）
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.control_space /data/hub.sqlite3 --rearm-offline --confirm-reviewed
# Worker 专用非稀疏 8 MiB 预留（root，本地素材/日志严格校验）
python3 -c 'from worker.admin_store import rearm_control_reserve; print(rearm_control_reserve("/opt/b2k-agent-hub/data/managed"))'
```

若文件系统不支持实际预分配、专用文件损坏、仍有未知状态或冷核对失败，保持关闭；不能用稀疏文件、删 marker 或跳过证据充当恢复。实际目录以安装路径为准。

结果回传目录最多 256 MiB / 16 条记录，领取前预留一份最大结果（48 MiB）。v0.3.2 在新结果的 pending 路径出现前先持久化同任务 `.guard`，仅在结果文件与目录项确认落盘后解除标记。带 `.guard` 的 pending 及未解决文件均计入待核对，另一个槽或进程重启也不会自动发送；孤立标记同样保留供检查。升级前仍需核对旧版本已有的回传记录，不可凭新标记规则追溯确认旧记录。容量不足或持久化失败时 Worker 停止继续领取。执行器页显示待回传/未解决数量；可在宿主机仅列出文件名和大小核对。短暂断线且原租约仍有效会自动补传；更长断线、Hub 发布阶段崩溃、租约过期或冲突会留存未解决记录。此时检查原任务状态、远端分支/PR 与私有结果文件，确认完成或另行审查，再归档相应记录；**不要直接重跑推理，也不要手工编辑回执或解除租约。** 未解决记录及对应 guard 无自动 TTL 删除；确认内容及原任务状态后将关联记录与标记一并移至私有归档，避免为释放空间丢失唯一成果或误解除回传门控。若 Worker 存储失败，保留当前工作区供处理；停止容器可能丢失该临时工作区。

2G 默认 Hub 256 MiB / Worker 896 MiB，上限非实测占用；1G 机器仅建议在隔离环境先试 `HUB_MEMORY=256m`、`WORKER_MEMORY=640m`、`WORKSPACE_SIZE=96m`、`WORKER_SLOTS=1`，需要足够系统余量；CLI、依赖安装与构建可能 OOM，不保证所有任务都能运行。UI 内并发与 .env WORKER_SLOTS 上限均为 1–4，实际取两者较小值；并发>1 同 Worker 共享用于登录的 HOME 与 UID，仅适合信任的同一用户项目，不是多租户沙箱，1 核建议保持 1。任务临时工作目录在有限大小的 tmpfs 中，正常结束即清理，重启自动消失；Hub 日志默认 14 天清理；输入文件、成果和事件长期保存，设置页给出 SQLite/WAL 与附件统计，定期备份并留意整机磁盘。WorkBuddy 自身生成的历史/日志位于其 Home，请按需手动清理，勿删除登录状态。

### 安全边界

单用户系统，jobs OAuth 客户端只有原 Hub 任务权限；远程管理独立非默认 scope 和明确 owner 授权，普通任务不具备管理权限。管理员密码、worker 密钥和项目 token 用于独立权限边界；数据库和备份是私有敏感数据（项目 token 在 SQLite 中明文，靠文件权限保护）。Worker 容器运行非特权 CLI，允许联网、普通用户 Shell；无 Docker socket、无通用宿主机文件挂载；持久化 Worker Home、监督进程专用结果目录（0700）和受保护托管目录（公开技能只读，管理私有 journal 0700）。不要传生产凭据、公司机密或未经允许的代码。Worker 可访问其自身 WorkBuddy 账号授权数据，宿主机与其他容器的隔离不是网络防火墙；应使用无生产服务的专用 VPS 或独立网络。并发任务也不相互隔离。不要设置 CLI 全权限沙箱环境变量（本 Worker 允许网络）；官方 CLI 仍可能拒绝高危命令，无人值守时将按错误/超时处理。

### 设计参考与扩展

- [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk)：直接使用 FastMCP Streamable HTTP、OAuth 注册和 PKCE，不自制协议。
- [WorkBuddy Code CLI 官方参考](https://www.codebuddy.cn/docs/cli/cli-reference)：使用官方安装、账号登录、ACP 模型发现及 print stream-json。
- [GitHub Git 数据 API](https://docs.github.com/rest/git)：固定基线、独立 branch、draft PR，类似成熟 coding-agent PR 交付流程。
- SQLite WAL、短事务、心跳租约与可靠状态机；无需 Redis。超时和掉线停止/中断，不重复扣积分执行。
- `Executor` 接口与 `Codex` 占位类为未来 Codex CLI；当前拒绝非 WorkBuddy executor。
- `events` outbox 持久化 seq/event/task_id/payload；后续适配 MCP Events/A2A 通知，不宣称当前客户端支持推送。当前使用短等待或查询。

## 开发环境验证

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

本地测试覆盖 OAuth、MCP、调度、取消、成果校验、模型策略、用量解析、Git 工作副本、模拟草稿 PR 与续接、数据迁移、备份恢复和部署模式切换。使用替身的测试不消耗 WorkBuddy 积分。实际部署核对项目见[验收记录](docs/acceptance.md)。

许可证：MIT。
