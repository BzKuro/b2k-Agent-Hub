# B2K Agent Hub

单用户、自托管的 AI 任务委派服务。ChatGPT 等 MCP 客户端通过 Hub 将任务交给 WorkBuddy Code CLI，读取执行结果、管理队列和审核后的 Skill。项目代码通过 GitHub 草稿 PR 交付，不自动合并。

## 功能

- MCP：任务提交、查询、取消、续接、成果下载与用量统计。
- Web 控制台：适配手机与桌面的任务、项目、模型、授权和 Worker 管理。
- GitHub：固定源提交、本地工作副本、独立分支与草稿 PR。
- WorkBuddy：管理审核后的 Skill、模型策略、执行设置、队列与存储。
- SQLite 和持久化回传队列：处理超时、断线及结果对账。

## 架构

```text
MCP client / Web
      │ HTTPS + OAuth
      ▼
Hub (Python · FastMCP · SQLite)
      │ Private HTTP
      ▼
Worker (WorkBuddy Code CLI)
```

仅需 Docker Compose，使用现有 HTTPS 反向代理，支持 Hindsight 项目知识库。无需 Redis 或 PostgreSQL。

## 快速开始

要求：Debian / Ubuntu、Docker Engine、Compose v2、Git、OpenSSL、Python 3。推荐 1 核 / 2 GiB RAM / 30 GB 磁盘；新装按内存选择轻量或标准资源档，默认单并发。

新安装：

```bash
git clone https://github.com/BzKuro/b2k-Agent-Hub.git
cd b2k-Agent-Hub
bash install.sh
```

安装时填写 HTTPS 域名；需要指定资源档时，可用 `bash install.sh --resource-profile light`（默认 auto）。通过 1Panel / Nginx 等反向代理接入。Hub 后台端口仅绑定本机回环。反代、旧安装迁移及备份见[部署与运维](docs/operations.md)。管理员密码由安装器生成。

在安装目录使用官方 CLI 登录 WorkBuddy：

```bash
docker compose exec --user 10001:10001 -e HOME=/home/buddy worker env -u WORKER_TOKEN -u HUB_INTERNAL_URL codebuddy
```

登录后可在 Web 后台刷新模型，创建测试任务。真实调用可能消耗账号积分。

## MCP 接入

在支持远程 MCP 的客户端中添加：

```text
https://YOUR_DOMAIN/mcp
```

按 OAuth 页面完成授权。原 12 个任务工具保持兼容，v0.4.0 增加一个 `manage_workbuddy` 管理工具。

| 类别 | 工具 |
| --- | --- |
| 任务 | `submit_task`、`get_task`、`list_tasks`、`wait_task`、`cancel_task` |
| 交付 | `get_artifact`、`review_task`、`follow_up`、`list_projects` |
| 状态 | `get_worker_status`、`list_models`、`get_usage` |
| 管理 | `manage_workbuddy` |

远程管理默认关闭。在 HTTPS 后台开启后，现有 MCP 连接可通过 `manage_workbuddy(status)` 返回的配对码单独授权，无需重新连接。未授予管理权限的连接仍只能处理普通任务；托管 Skill 只读，管理工具不提供任意 Shell、宿主机或凭据访问。详细操作见[使用指南](docs/usage.md)。

## 升级与备份

已有 v0.4.0+ 部署：先关闭 1Panel/Nginx 等所有外部及本机绕行写入口，再执行：

```bash
git pull --ff-only
bash install.sh --upgrade-auto --confirm-ingress-blocked
```

自动完成冻结、最终密封备份、双端重建与核验，仅在核验成功后解除本次维护栅栏。确认新版本后恢复外部入口。旧版本迁移、历史恢复及故障处理见[部署与运维](docs/operations.md#运维与迁移)。

## 文档

- [部署与运维](docs/operations.md)：安装、反向代理、升级、备份、恢复和安全边界
- [使用指南](docs/usage.md)：MCP、WorkBuddy 管理、项目及成果
- [主控委派规则](skill/SKILL.md)

## 开发

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

自动回归使用离线替身，不消耗模型积分。存储压力专项仅在隔离环境按[测试夹具](tests/control_pressure_fixture.py)的说明执行。

## 许可证

[MIT](LICENSE)
