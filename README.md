# B2K Agent Hub

**v0.2.1 · 单用户、自托管、云端 AI 任务委派。**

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
```

[项目需求、验收标准与本轮实测记录](docs/acceptance.md)

## 一键部署（Debian / Ubuntu + Docker Compose v2）

准备 Docker、Compose v2、Git、OpenSSL。推荐 1 核 2 GiB、30 GB；默认并发 1。初次测试无需域名。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh)
```

安装器提供两个模式，生成随机密码并启动 Hub / Worker，默认目录 `/opt/b2k-agent-hub`。源码不含账号、令牌或用户配置。需要 root 或可管理 Docker 及目录权限的用户。不要把输出中的管理员密码发给模型。

### 1. IP + 端口（临时测试，默认）

安装时选 **1**，输入 VPS IPv4 和后台端口（默认 8765），完成后直接访问 `http://VPS_IP:8765`。无需配置 1Panel 反代、域名或 TLS。可正常在后台新建文本/工作区任务、验证 CLI 登录和免费积分、查看结果及下载成果。此模式不注册 MCP/OAuth 端点，也禁用 GitHub 项目及凭据配置。

**HTTP 不加密**：建议先在云防火墙或宿主机防火墙限制该 TCP 端口仅允许自己的来源 IP（Docker 发布端口要结合其防火墙规则），仅处理测试数据。若能使用 SSH 隧道，安装时填写 `127.0.0.1`，v0.2.1 会自动绑定回环地址。已有回环安装若仍绑定 `0.0.0.0`，请重新运行 `bash install.sh --setup` 并核对端口映射。不要在公网 HTTP 模式中提交秘密、个人资料或生产任务；测试结束后及时切换 HTTPS。HTTP 后台的密码不会继续作为 HTTPS 管理员密码。

非交互安装示例（将示例地址替换为实际 VPS IPv4）：

```bash
HUB_BASE_URL=http://203.0.113.10:8765 bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh) --setup
```

### 2. HTTPS 域名（正式 MCP 接入）

安装时选 **2**，输入 HTTPS 域名。已有 IP 测试部署可无损切换：先在后台暂停队列、确保没有正在执行的任务，准备域名与 HTTPS 反代，然后执行：

```bash
cd /opt/b2k-agent-hub
git pull --ff-only
bash install.sh --https
```

保留原有 SQLite、任务成果、WorkBuddy 登录目录和 Worker Token；自动重新生成管理员密码，正式模式只绑定本机端口，原 HTTP 会话失效。用新密码登录并接入 MCP，确认无误后在后台恢复队列。出于安全考虑，不允许将已有 HTTPS 安装通过安装器降级为 HTTP 测试模式。

- **已有 1Panel / Nginx**：在面板建站，反代 `http://127.0.0.1:8765`（如果安装时修改了端口，使用该端口），保留原始 Host 头、启用 HTTPS、禁止外部访问 `/worker/*`，请求体上限建议 48 MiB、超时至少 60 秒。不需要另起反代。
- **空白 VPS**：80/443 无占用且 DNS 已生效，可使用内置 Caddy 自动 TLS。安装时：
  ```bash
  ENABLE_CADDY=1 bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh) --https
  ```
  从测试模式切换时也可以执行 `ENABLE_CADDY=1 bash install.sh --https`。

打开域名并使用安装器输出的随机密码登录后台。健康检查：`curl -fsS https://你的域名/healthz`。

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

## v0.2 使用指引

升级前在设置中暂停领取新任务，等待执行中 / 发布中的任务结束。建议做一次私有备份。安装目录执行 `git pull --ff-only` 与 `docker compose up -d --build`；不需要重装、重设密码或删除数据。SQLite 增量迁移保留任务、成果、项目、OAuth、CLI 登录目录；旧任务的执行参数和用量没有记录时保持未知。旧版本 CLI 的容器构建层可复用。

- **任务中心**：筛选状态、项目、任务名称；手动提交、取消、失败重试（项目已准备基线时须先人工确认远端状态）、审查、续接、成果下载与按需日志。页面统计当天已报告的 token / 积分，未知并不等于 0。
- **执行器**：刷新账户模型（Worker 短时启动官方 ACP `initialize` / `session/new`，只读模型信息，不发推理，不启动常驻网关）。等待状态成功后刷新页面，勾选许可模型、设置默认模型并启用强制白名单。账号返回的倍率是参考，不代表剩余余额。Auto / Fast 等别名内部路由由 CLI 控制；若需固定模型，请勾选具体模型 ID。真实账号探测验证 CLI 2.192.0 的 ACP 接口返回 26 个模型及执行参数；模型供应以实际账户为准。点击最小调用测试将消耗积分。CLI 登录仍通过官方交互（见下），后台不会收集账号密码。
- **设置**：可选上下文窗口 `default/auto/max/64k/128k` 等（具体模型限制由 CLI 执行）、最大回合数（默认 20）、推理强度（按模型能力）、并发、超时、每日任务数、日志保留与暂停。项目可以覆盖全局参数，任务可以覆盖项目参数；提交时锁定执行参数，领取时若模型被禁用或消失则拒绝，不自动改用其他模型。回合数、窗口不是积分硬上限。
- **项目**：按仓库/基线分支登记，填写项目级 PAT、规则、Hindsight 库及默认执行参数；可停用和进行仓库/分支只读授权检查。读检查不保证 PR 写权限。若更换仓库或基线分支，请新增项目避免串用历史。
- **上下文**：默认精简项目上下文，最多近 3 条同项目已验收摘要（每条 1200 字符，总手递上下文最多 6000 字符），可选项目 Hindsight 只读搜索。独立模式跳过这些自动历史和 Hindsight；项目规则仍生效。明确续接时仅带前序摘要、选择的成果和必要输入，新建 CLI 会话；不自动重放整段聊天或原生 CLI session 恢复。跨项目成果引用禁止。
- **草稿 PR 续接**：v0.2 新创建且有已记录交付 commit 的 draft PR，可以追加同分支提交。每次准备、发布前验证 PR 仍开放、草稿、仓库及基线一致、head 未变；不强推、不自动合并。外部修改或旧 PR 缺少交付记录时拒绝续接，请人工审查后新建任务。
- **MCP 接入**：新增 `list_models`、`get_usage`；`submit_task` 可选 model/context_window/max_turns/effort/context_mode 参数，旧调用兼容。接入页可查看并撤销已注册客户端，撤销后须重新授权。MCP Events 与 Codex 仍预留，不启用常驻服务。

每次执行采用官方 CLI `stream-json`，只取最终结果的用量字段和显式积分数字；未报告的积分/用量不推算。ChatGPT 的 token 与免费积分余额无法通过本项目直接查询。建议通过官方账户页面核对实际扣费，并以任务耗时、审查成本及 ChatGPT 用量变化判断节省效果。

## WorkBuddy 登录与真实免费积分验收（必须完成一次）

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

**验收要求**：命令退出 0、返回有效 JSON、回复 OK；回到官方账号页面确认是否扣减免费积分、是否存在付费使用。免费赠送规则、区域可用性及 CLI 版本可能变化。源码开发环境没有该账号和 Docker，尚未验证真实免费积分扣减。若登录失败或 CLI 不支持当前账号，先解决账号登录；不要尝试以 API Key 反代规避限制。

登录成功后在 Web 后台新建工作区任务：`在成果目录写入 hello.txt，内容 B2K_OK，简述检查结果`。等待任务成功，再下载成果核对。若识别到登录/额度错误，队列自动暂停；修复后在设置恢复。其他错误也应检查日志再重新派发，不会自动重试。

## 接入 ChatGPT / 主控

在支持自定义远程 MCP 的 ChatGPT 工作区添加 `https://你的域名/mcp`（Streamable HTTP），使用 OAuth 按页面提示输入管理员密码。工作区需要允许自定义 MCP 和写操作；具体入口以客户端版本为准。其他客户端需要自行支持 OAuth DCR/PKCE；额外 OAuth 回调地址通过 `OAUTH_REDIRECT_ALLOWLIST` 显式配置（精确地址，用空格分隔），不开放任意回调。连接不同客户端前先确认授权范围。可参考 [主控委派规则](skill/SKILL.md)，由主控自主选择合适任务。

| MCP 工具 | 用途 |
|---|---|
| submit_task | 排队，传目标、限制、验收标准，立即返回 task ID |
| get_task / wait_task / list_tasks | 紧凑状态与摘要；短等待最多 20 秒 |
| get_artifact | 按字符/字节分页读取成果（不自动返回全部源代码） |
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

## 运维与迁移

```bash
cd /opt/b2k-agent-hub
docker compose logs --tail=80 hub worker
docker compose ps
# 停止新任务、等待运行任务结束后升级
git pull --ff-only
docker compose up -d --build
# 私有备份：先暂停任务并确保执行完毕
bash scripts/backup.sh /root/agent-hub-backup.tar.gz
```

备份包含 SQLite（成果、任务、项目、事件、OAuth）、.env 和 WorkBuddy 登录目录，**含凭据，不公开、不上传仓库**。迁移：目标 VPS 克隆本仓库，停止旧 VPS 服务，在新机器安装目录解压受信任的自有备份（`tar -xzf /root/agent-hub-backup.tar.gz`），修改 .env 域名/端口与 DNS，运行 `bash install.sh`，按需登录 CLI / 重新授权 MCP；不要同时运行同一备份的两个实例。生成的时间戳用 Asia/Shanghai。

2G 默认 Hub 256 MiB / Worker 896 MiB，上限非实测占用；1G 建议先尝试 `HUB_MEMORY=192m`、`WORKER_MEMORY=640m`、`WORKSPACE_SIZE=96m`、`WORKER_SLOTS=1`，需要足够系统余量；CLI、依赖安装与构建可能 OOM，不保证所有任务都能运行。UI 内并发与 .env WORKER_SLOTS 上限均为 1–4，实际取两者较小值；并发>1 同 Worker 共享用于登录的 HOME 与 UID，仅适合信任的同一用户项目，不是多租户沙箱，1 核建议保持 1。任务临时工作目录在有限大小的 tmpfs 中，正常结束即清理，重启自动消失；Hub 日志默认 14 天清理；输入文件、成果和事件长期保存，定期备份并留意磁盘。WorkBuddy 自身生成的历史/日志位于其 Home，请按需手动清理，勿删除登录状态。

### 安全边界

单用户系统，OAuth 客户端具有全 Hub 任务权限。管理员密码、worker 密钥和项目 token 用于独立权限边界；数据库和备份是私有敏感数据（项目 token 在 SQLite 中明文，靠文件权限保护）。Worker 容器运行非特权 CLI，允许联网、普通用户 Shell；无 Docker socket、无宿主机文件挂载，只持久化 Worker 自己的 Home。不要传生产凭据、公司机密或未经允许的代码。Worker 可访问其自身 WorkBuddy 账号授权数据，宿主机与其他容器的隔离不是网络防火墙；应使用无生产服务的专用 VPS 或独立网络。并发任务也不相互隔离。不要设置 CLI 全权限沙箱环境变量（本 Worker 允许网络）；官方 CLI 仍可能拒绝高危命令，无人值守时将按错误/超时处理。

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
