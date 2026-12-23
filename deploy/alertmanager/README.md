# Alertmanager（DutyFlow M2 告警链路）

`alertmanager.yml` 是 Alertmanager 配置：`HighLatency` 告警按 `alertname` + `service` 分组，经 compose 内 Nginx（`http://nginx/api/v1/webhooks/alertmanager`）转发到 DutyFlow webhook，开启 `send_resolved: true`，并以 `Authorization: Bearer <token>` 鉴权；本文件与仓库中不包含任何真实 token。

## webhook_token 的生成与挂载

- `webhook_token` 由部署脚本 `scripts/m2_prepare.sh` 从项目根 `.env` 的 `WEBHOOK_TOKEN` 生成：本目录下的 `webhook_token` 文件内容为去掉换行的纯 token 字符串，并执行 `chmod 600`；该文件不应提交到版本库（需在 `.gitignore` 中忽略 `deploy/alertmanager/webhook_token`）。
- `docker compose` 会把 `./deploy/alertmanager` 只读挂载到容器内 `/etc/alertmanager`，因此 `alertmanager.yml` 与 `webhook_token` 分别对应 `/etc/alertmanager/alertmanager.yml`、`/etc/alertmanager/webhook_token`；`credentials_file` 即指向后者。
- 修改 `.env` 的 `WEBHOOK_TOKEN` 后，重新执行 `bash scripts/m2_prepare.sh`，再重启 alertmanager（`docker compose restart alertmanager`）使新 token 生效。

## 权限提示（与 docker-compose.yml 相关）

官方 `prom/alertmanager` 镜像默认以 `nobody`（uid 65534）运行；宿主机上 `chmod 600` 的 `webhook_token` 通常属于生成它的用户或 root，容器内 `nobody` 可能读不到，表现为 Alertmanager 启动时报 `credentials_file` 权限错误。若遇到该问题，请与 `docker-compose.yml` 中 alertmanager 服务的 `user` 设置协调（例如让该服务以可读该文件的用户运行），不要通过提交 token 或把 token 写入配置文件来绕过。
