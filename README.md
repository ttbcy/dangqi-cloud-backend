# 荡骑机车工作室 · 云同步后端

FastAPI + SQLite 后端，给「荡骑机车工作室」App 做云备份（目标 A：备份防丢为主，
手机是主力，服务器是保险柜）。按 API 契约 v1 实现，契约见
`~/workspace/goals/motorcycle-client-records-app/hidden_files/cloud-sync/api-contract.md`。

## 本地跑

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

打开 http://127.0.0.1:8000/ 是手册上传页，http://127.0.0.1:8000/health 应返回
`{"status": "ok"}`。

首次使用：调 `POST /auth/set-password` 设店主密码（≥6 位，只能设一次），
再用 `POST /auth/login` 拿 token，之后所有接口（除 `/health`、`/auth/set-password`、`/`）
都要带 `Authorization: Bearer <token>`。

## 接口列表

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| GET | /health | 免 | `{"status": "ok"}`，供健康检查 |
| POST | /auth/set-password | 免 | 首次设密码，`{"password": "..."}`（≥6 位）；已设置返回 409 |
| POST | /auth/change-password | Bearer | `{"oldPassword", "newPassword"}`；成功后吊销全部旧 token |
| POST | /auth/login | 免 | `{"password"}` → `{"token", "expiresAt"}`（token 30 天有效）；密码错 401 |
| GET | /sync/pull?since=ISO8601 | Bearer | 拉取 `updatedAt > since` 的对象；不带 since = 全量 |
| POST | /sync/push | Bearer | `{"customers","records","parts"}`，按 syncId upsert，后改的赢 |
| GET | /backup | Bearer | 整库全量 JSON |
| GET | /manuals/list | Bearer | 手册列表，按上传时间倒序 |
| POST | /manuals/upload | Bearer | multipart：`file`（PDF，≤50MB）、`model`、`year`、`title` |
| GET | /manuals/{id}/download | Bearer | 返回 PDF 文件 |
| GET | / | 免 | 手册上传网页（密码 + 车型 + 年份 + 标题 + 选 PDF，页内 JS 先登录再上传） |

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | `8000` | 监听端口（Altare 会注入，Procfile 里用 `$PORT`） |
| `DATA_DIR` | `.`（代码所在目录） | 数据目录：`sync.db`、`manuals.db`、`manuals/`、`backups/` 都放这里 |

没有其它密钥类环境变量。密码只存 bcrypt 哈希（在 `sync.db` 的 `meta` 表），
token 是随机不透明字符串（存 `tokens` 表），代码里不写任何真实密码、token、密钥。

## 存储

- `sync.db`：`customers` / `records` / `parts`（`sync_id` + `updated_at` + `data` JSON 原文，
  后端不解析字段，只按 syncId + updatedAt 做 upsert）；`meta`（密码哈希）；`tokens`。
- `manuals.db`：单独文件，与备份数据分开；`manuals` 表存手册元数据，PDF 存 `manuals/` 目录。
- `backups/`：每天凌晨 3:00（UTC）APScheduler 把两个库导出成 JSON 快照，保留 7 天；
  启动时也会先做一份快照。

## 部署（Altare）

仓库推到 GitHub 后，在 Altare 控制台建应用：New app → 选 GitHub 仓库
`ttbcy/dangqi-cloud-backend` → Connect GitHub 授权 → 运行时 Python、分支 main、
根目录 `/`、启动命令 `uvicorn main:app --host 0.0.0.0 --port $PORT`
（或直接用仓库里的 Procfile）→ 健康检查路径 `/health`。
部署后把真实地址填进 App 设置里的“服务器地址”，再调 `/auth/set-password` 设密码。
