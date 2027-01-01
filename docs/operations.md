# 部署与运维

新站从下方安装步骤开始，公开访问使用外部 HTTPS 反代，后台端口只监听本机。已有安装请按场景选择：[原地升级](#v040-正常原地升级) · [旧版迁移](#运维与迁移) · [冷备份](#普通备份及手工最终升级快照) · [恢复历史快照](#历史快照恢复不是原地普通升级)。恢复历史快照不是日常升级。

## 一键部署（Debian / Ubuntu + Docker Compose v2）

准备 Docker、Compose v2、Git、OpenSSL、可信本机 Python 3。推荐 1 核 2 GiB、30 GB；默认并发 1。准备有效的 HTTPS 域名与外部反代。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/BzKuro/b2k-Agent-Hub/main/install.sh)
```

安装器询问公开 HTTPS 地址并生成随机密码，启动 Hub / Worker，默认目录 `/opt/b2k-agent-hub`。需要 root 或可管理 Docker 及目录权限的用户。不要把输出中的管理员密码发给模型。

在 1Panel / Nginx 等反代中配置 HTTPS 证书，仅将 TLS 入口代理到 `http://127.0.0.1:8765`（后台端口可修改）。公开 HTTP 端口关闭或仅重定向 HTTPS，不向 Hub 转发请求。保留原始 Host **及端口**（Nginx `proxy_set_header Host $http_host;`），禁止外部访问 `/worker/*`，请求体上限建议 48 MiB、超时至少 60 秒。Hub 不信任任意代理头来判断 TLS；TLS 终止由外部反代负责。Hub 与 Worker 的内部 HTTP、自检及回环代理无需额外证书。

非交互安装：

```bash
HUB_BASE_URL=https://hub.example.com HUB_PORT=8765 bash install.sh
```

打开域名并使用安装器输出的随机密码登录后台。健康检查：`curl -fsS https://你的域名/healthz`。

首次安装若在创建容器前中断（例如镜像构建失败），可直接重试安装器；它只在本次私有安装标记、源码、配置摘要均一致，且不存在容器、数据库或非空历史卷时继续，保留已生成密码。若已有容器、真实数据库、旧安装缺数据库或配置不匹配，停止并检查现场，不会重新初始化。不要手工删除标记或数据以强行重试。

## 运维与迁移

冷维护使用可信的版本匹配源码。固定审核包 `worker/managed_skills/` 及其中目录、文件的所有者必须与执行冷校验的可信 UID 一致，且不可被组或其他用户写入（普通 root 安装即 root 所有）。宿主冷校验还要求托管数据目录及其祖先受到 root 保护（禁止非可信用户替换路径，例如默认 `/opt/b2k-agent-hub/data/managed`）。普通用户 checkout 后使用 sudo 或自定义安装路径时，请先确认可信源码和数据路径；必要时取得同提交的独立 root 管理副本。不要放宽包权限或绕过校验；并非整个项目所有文件都必须 root 所有。

**重要：暂停队列不等于冻结全部写入口。** 升级 / 回滚 / 恢复必须先关闭所有外部和本机入站写（包括直接端口、反代、其它 MCP 客户端），核对执行中/发布中/目录刷新、普通回执 outbox 和管理 journal；不要删除待核对内容。

### v0.3.4 等旧版本迁移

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

安装器核对归档的每个文件、实际停止的旧镜像 ID、SQLite；不允许普通 `bash install.sh` 重建已有数据库。旧版本手工升级只在恢复态验证，管理默认禁用，不自动解除栅栏。新服务启动后核对实际版本/digest、任务、成果、模型与旧 jobs token；使用下方本机放行办法。CLI override 未核验则远程管理关闭。

### v0.4.0+ 正常原地升级

先由 owner 关闭所有外部及本机绕行入口（1Panel/Nginx、直接端口及其他 MCP 客户端）。在原安装目录：

```bash
cd /opt/b2k-agent-hub
git pull --ff-only
bash install.sh --upgrade-auto --confirm-ingress-blocked
```

在同一本机维护锁下检查归档目标空间、冻结写入、排空并密封冷快照（私有 `.agent-hub-backup.<epoch>.tar.gz`），重建 Hub/Worker，核对当前源码、实际镜像、CLI、SQLite、Worker 身份与持久管理证据。只有本次原地升级的持久绑定通过核验才自动解除维护栅栏，保留操作员暂停和独立健康锁。外部入口由 owner 核对实际新服务后恢复。管理开关、旧管理授权和待配对码在升级后失效；现有 jobs 授权保留，可按使用指南重新配对。

需要在 HTTPS 域名不变时修改后台反代端口，可执行 `HUB_PORT=18888 bash install.sh --upgrade-auto --confirm-ingress-blocked`，然后更新 1Panel/Nginx 反代到新端口。HTTPS URL 的公开端口与容器后台端口独立。部署参数在冻结前解析并校验。

失败时保持外部入口关闭；检查错误，使用同一源码重试；安装器复用已记录的最终地址、端口、监听和 CLI 选择，不再要求重复输入，若显式提供不同配置则拒绝。若有不匹配的维护栅栏、源身份、归档或故障证据，停止并按手工恢复流程处理。不要删除数据库、重建空实例或用旧快照覆盖当前数据。

升级时若存在遗留标记，新安装器先按原归档、实际镜像、配置及已提交维护记录核验已完成事务；合法新参数才开启新的事务，旧归档保留。若原事务未完成，继续使用原版本及原参数；关键证据缺失或不一致时，保持入口关闭，不手动删除标记或修改数据库。可依据下方已审查的冷备份/恢复流程独立核对当前数据后恢复。

### 旧公网 HTTP 或内置 Caddy 安装（v0.4.4 及以前）

- **已有 HTTP 工作区**：先准备外部 HTTPS 并隔离全部入口。保留原数据库，显式设置新地址执行 `HUB_BASE_URL=https://hub.example.com bash install.sh --upgrade-auto --confirm-ingress-blocked`。管理员密码将轮换，原 HTTP 会话失效；任务、成果和 Worker 数据保留。中断重试以当前私有 `.env` 密码为准，不要沿用旧密码。历史 HTTP 归档按隔离恢复流程办理，同样在 `--recover` 时显式提供 HTTPS 地址。
- **曾启用内置 Caddy**：先配置外部 HTTPS 反代，在可信旧源码上完成真正未完成的旧事务；隔离外部入口，用旧 Compose 的 `docker compose --profile tls ps -a caddy` 确认旧服务，必要时由本人执行 `docker compose --profile tls stop caddy`。若已拉取新版，使用 Docker 查看实际旧容器的 Compose 项目、服务和安装目录标签，确认后仅停止该旧容器，无需为了已完成的升级切回旧源码。新版在维护前及放行前检查本安装的旧服务必须已停止，不自动停删容器或证书数据。核实外部反代已准备好后，在正常升级命令后加 `--confirm-external-https`；旧容器可以保留为停止状态（此后仍需明确确认，或自行删除已核实的旧容器，保留证书数据）。已完成且证据充足的旧升级标记由新版核验退休，无需切回旧源码重做。
- **正常的外部 HTTPS 部署**（包括 1Panel）：沿用上文正常升级命令，无需任何额外确认参数。

### 普通备份及手工最终升级快照

```bash
cd /opt/b2k-agent-hub
# 普通备份：先冻结→排空→密封→物理停机→归档→成功后才重启/解除
bash scripts/backup.sh /root/agent-hub-backup.tar.gz

# 升级/回滚前最终快照：关闭所有外部/本机入口，备份后保持密封且两端停止
bash scripts/backup.sh --leave-stopped /root/agent-hub-final.tar.gz
# 仅在选定、已验证的候选提交上进行安装；不要先打开入口
bash install.sh --upgrade /root/agent-hub-final.tar.gz --confirm-ingress-blocked
```

冻结期间拒绝新任务、管理及 OAuth 等入站写；已有合法回执按专用对账路径处理。可信本机可通过维护命令执行紧急暂停和撤权（见下节）；外部接口在冻结期间也拒绝暂停/撤权请求。密封及物理停机后不做业务写。若未排空/备份或启动失败，保持冻结/密封，检查原因后以相同 epoch 重试（`--resume-epoch EPOCH`）；绝不因脚本退出自动放行不确定结果。

### 冻结状态下的本机止损

只有在可信本机已确认当前维护 epoch、操作范围和目标时使用。不解除冻结或恢复栅栏，也不重新执行此前任务：

```bash
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance state
# 将 EPOCH 和 CLIENT_ID 替换为刚核对的维护 epoch、真实 OAuth 客户端 ID。
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance local-stop EPOCH
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance local-revoke-client EPOCH --client CLIENT_ID
```

`local-revoke-client` 是完整客户端授权撤销，不是仅撤销管理权限。若只需要撤销管理授权，请在正常开放状态使用后台的管理撤销入口。密封后不可执行上述业务止损命令。

### 历史快照恢复（不是原地普通升级）

保存当前数据；仅在**独立、未存在的新目录**离线验证并恢复经过密封的私有归档：

```bash
bash scripts/restore.sh --confirm-isolated-offline /root/agent-hub-final.tar.gz /绝对路径/新隔离目录
```

恢复工具核对归档清单、哈希、SQLite、托管数据与日志，重新产生管理员密码和内部 Worker Token、恢复 epoch 与 Worker 身份，旧 OAuth access/refresh/code、网页 session、nonce 和管理 grant 失效。原 GitHub/WorkBuddy 等外部凭据是否仍有效必须人工确认：本应用不能保证撤销外部服务凭据。确认只有指定恢复实例可运行，按源码与该隔离目录部署，使用 `bash install.sh --recover --confirm-ingress-blocked --confirm-external-credentials`，在实际镜像/账号、任务和结果验收前保持恢复栅栏。

历史恢复与手工升级必须在可信本机检查证据，确认上游凭据及结果无未决后，才可明确放行：

```bash
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance state
# 读取上一步返回 recovery EPOCH
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.maintenance release-recovery EPOCH --confirm-reviewed --confirm-restored
```

放行不会解除独立健康锁/操作者暂停。确认放行成功、实际 TLS 入口正常后，由 owner 恢复外部反代。若恢复未决或无法确定原操作生效，保留保护门，不重做、不手工编辑回执、不自动回滚未知效果。回退版本必须以最新已确认写的密封快照为基础，不能将早期快照直接覆盖新数据；旧镜像不得在新版恢复态直接开放写入口。

**归档含 SQLite、.env、WorkBuddy 登录、回传及托管日志，是敏感凭据资料。** 私自保存、不上传仓库、不并行运行旧账号副本。Hub 和 Worker 各自的专用控制写余量与磁盘/台账预算会阻止低空间时的新工作；确需释放专用 reserve 的止损/对账后，冷维护核对，恢复空间与专用保留文件后再放行。普通任务的大成果回传不使用止损或管理回执保留空间；低空间时返回可重试错误，Worker 保留原回传证据。预留组一旦消耗，新管理/任务写入停止，直到冷维护恢复。不可手工清理 journal、receipt/guard 或未知文件。仅在双端已物理停止、全入口关闭、无未决证据且已有验证快照时，可信本机可重新武装专属控制预留：

```bash
# Hub 两组各 16 MiB 非稀疏 + 32 inode 预留（总 32 MiB、64 inode）
docker compose run -T --rm --no-deps --pull never --entrypoint python hub -m hub.control_space /data/hub.sqlite3 --rearm-offline --confirm-reviewed
# Worker 专用非稀疏 8 MiB + 32 inode 预留（root，本地素材/日志严格校验）
python3 -c 'from worker.admin_store import rearm_control_reserve; print(rearm_control_reserve("/opt/b2k-agent-hub/data/managed"))'
```

若文件系统不支持实际预分配、专用文件损坏、仍有未知状态或冷核对失败，保持关闭；不能用稀疏文件、删 marker 或跳过证据充当恢复。实际目录以安装路径为准。

结果回传目录最多 256 MiB / 16 条记录，领取前预留一份最大结果（48 MiB）。v0.3.2 在新结果的 pending 路径出现前先持久化同任务 `.guard`，仅在结果文件与目录项确认落盘后解除标记。带 `.guard` 的 pending 及未解决文件均计入待核对，另一个槽或进程重启也不会自动发送；孤立标记同样保留供检查。升级前仍需核对旧版本已有的回传记录，不可凭新标记规则追溯确认旧记录。容量不足或持久化失败时 Worker 停止继续领取。执行器页显示待回传/未解决数量；可在宿主机仅列出文件名和大小核对。短暂断线且原租约仍有效会自动补传；更长断线、Hub 发布阶段崩溃、租约过期或冲突会留存未解决记录。此时检查原任务状态、远端分支/PR 与私有结果文件，确认完成或另行审查，再归档相应记录；**不要直接重跑推理，也不要手工编辑回执或解除租约。** 未解决记录及对应 guard 无自动 TTL 删除；确认内容及原任务状态后将关联记录与标记一并移至私有归档，避免为释放空间丢失唯一成果或误解除回传门控。若 Worker 存储失败，保留当前工作区供处理；停止容器可能丢失该临时工作区。

新装默认 auto，按可见运存选择资源档：低于 1536 MiB 使用轻量档，其余标准档。可用 `--resource-profile light` 或 `--resource-profile standard`（也可在首次安装时设置 RESOURCE_PROFILE）；可见内存不足 1536 MiB 时拒绝标准档，低于 1 GiB 时提示容量风险。中断重试保持原选档。两档均为 Hub 256 MiB、新装本地槽位 2、默认有效并发 1。轻量 Worker 640 MiB / 工作区 192 MiB，标准 Worker 896 MiB / 工作区 256 MiB；这些是容器上限，不是实测占用。原地升级保留原 .env 的设置；安装器不继承 Shell 的四个资源配额覆写，以免与保存的配置不符。可停机并在安全升级窗口中直接编辑 .env 的资源值。Web「设置」显示部署配置和有效并发；实际并发为后台设置与本地 .env WORKER_SLOTS 的较小值（1–4）。并发>1 共享 WorkBuddy 登录 HOME 与 UID，仅适合信任的同一用户项目，不是多租户沙箱，低配主机建议先保持 1。临时工作区为有界 tmpfs，领取后预估输入、仓库、Git 对象和成果空间，实际容量不够则在 CLI 启动前结束该任务；真实 I/O 或清理故障仍触发独立健康保护。重启会丢失未持久化工作区，已落盘的结果继续通过原 Worker outbox 对账。大型回传使用内部二进制数据流与普通磁盘匿名临时区，保留原结果摘要校验及旧 JSON 接口，永不借用紧急控制预留。Hub 日志默认 14 天清理；输入文件、成果和事件长期保存，设置页给出 SQLite/WAL 与附件统计，定期备份并留意整机磁盘。WorkBuddy 自身生成的历史/日志位于其 Home，请按需手动清理，勿删除登录状态。

### 安全边界

单用户系统，jobs OAuth 客户端只有原 Hub 任务权限；远程管理须独立的明确 owner 授权（当前 jobs family 配对或显式非默认 OAuth scope），普通任务不具备管理权限。管理员密码、worker 密钥和项目 token 用于独立权限边界；数据库和备份是私有敏感数据（项目 token 在 SQLite 中明文，靠文件权限保护）。Worker 容器运行非特权 CLI，允许联网、普通用户 Shell；无 Docker socket、无通用宿主机文件挂载；持久化 Worker Home、监督进程专用结果目录（0700）和受保护托管目录（公开技能只读，管理私有 journal 0700）。不要传生产凭据、公司机密或未经允许的代码。Worker 可访问其自身 WorkBuddy 账号授权数据，宿主机与其他容器的隔离不是网络防火墙；应使用无生产服务的专用 VPS 或独立网络。并发任务也不相互隔离。不要设置 CLI 全权限沙箱环境变量（本 Worker 允许网络）；官方 CLI 仍可能拒绝高危命令，无人值守时将按错误/超时处理。

### 手动找回未发布的改动

实际执行失败或超时的项目任务，若已安全收集到部分改动，也会留下私有待处理记录。不是每次失败都有可恢复改动；检查原失败原因与结果，不自动重试或发布。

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
