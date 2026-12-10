"""荡骑机车工作室 App 上云后端（FastAPI + SQLite）。

按 ~/workspace/goals/motorcycle-client-records-app/hidden_files/cloud-sync/api-contract.md
（API 契约 v1）实现。目标 A：备份防丢为主，手机是主力，服务器是保险柜。

存储：
- sync.db：customers / records / parts 三张表（sync_id + updated_at + data JSON 原文），
  另 meta 表存密码哈希，tokens 表存登录 token。
- manuals.db：单独文件，与备份数据分开；manuals 表存手册元数据，PDF 存 manuals/ 目录。
- backups/：每天凌晨 APScheduler 把两个库导出成 JSON 快照，保留 7 天。

认证：密码只存 bcrypt 哈希；登录发不透明随机 token，30 天有效；
改密码后吊销全部旧 token。不要在代码里写任何真实密码、token、密钥。
"""

import json
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

# ---------------------------------------------------------------- 配置

DATA_DIR = Path(os.environ.get("DATA_DIR", ".")).resolve()
SYNC_DB = DATA_DIR / "sync.db"
MANUALS_DB = DATA_DIR / "manuals.db"
MANUALS_DIR = DATA_DIR / "manuals"
BACKUPS_DIR = DATA_DIR / "backups"

TOKEN_TTL_DAYS = 30
MAX_PDF_BYTES = 50 * 1024 * 1024  # 50MB，契约上限
SNAPSHOT_KEEP_DAYS = 7

SYNC_TABLES = ("customers", "records", "parts")

app = FastAPI(title="荡骑机车工作室云同步后端", version="1.0.0")
scheduler = BackgroundScheduler(timezone="UTC")


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):
    # 契约里的错误体是 {"error": "<code>"}，不是 FastAPI 默认的 {"detail": ...}
    if isinstance(exc.detail, str):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# ---------------------------------------------------------------- 工具

def now_iso() -> str:
    """当前 UTC 时间，ISO 8601，如 2026-12-10T03:00:00Z。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """解析 ISO 8601（接受末尾 Z 或 +00:00）。解析失败返回最小时间。"""
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def sync_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(SYNC_DB)
    conn.row_factory = sqlite3.Row
    return conn


def manuals_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(MANUALS_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_dbs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MANUALS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    with sync_conn() as conn:
        for table in SYNC_TABLES:
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS {table} (
                    sync_id TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    data TEXT NOT NULL
                )"""
            )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS tokens (
                token TEXT PRIMARY KEY,
                expires_at TEXT NOT NULL
            )"""
        )
    with manuals_conn() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS manuals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model TEXT NOT NULL,
                year TEXT NOT NULL,
                title TEXT NOT NULL,
                filename TEXT NOT NULL,
                size INTEGER NOT NULL,
                uploaded_at TEXT NOT NULL
            )"""
        )


# ---------------------------------------------------------------- 认证

def get_password_hash() -> str | None:
    with sync_conn() as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'password_hash'"
        ).fetchone()
    return row["value"] if row else None


def set_password_hash(password: str) -> None:
    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode()
    with sync_conn() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('password_hash', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (hashed,),
        )


def verify_password(password: str) -> bool:
    stored = get_password_hash()
    if stored is None:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), stored.encode("utf-8"))
    except ValueError:
        return False


def create_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    with sync_conn() as conn:
        conn.execute(
            "INSERT INTO tokens (token, expires_at) VALUES (?, ?)",
            (token, expires_at),
        )
    return token, expires_at


def revoke_all_tokens() -> None:
    with sync_conn() as conn:
        conn.execute("DELETE FROM tokens")


def validate_token(token: str) -> bool:
    with sync_conn() as conn:
        row = conn.execute(
            "SELECT expires_at FROM tokens WHERE token = ?", (token,)
        ).fetchone()
    if row is None:
        return False
    if parse_iso(row["expires_at"]) <= datetime.now(timezone.utc):
        with sync_conn() as conn:
            conn.execute("DELETE FROM tokens WHERE token = ?", (token,))
        return False
    return True


async def require_auth(authorization: str | None = Header(default=None)) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="unauthorized")
    if not validate_token(authorization[len("Bearer "):].strip()):
        raise HTTPException(status_code=401, detail="unauthorized")


# ---------------------------------------------------------------- 同步读写

def upsert_object(table: str, obj: dict) -> bool:
    """按 syncId upsert：只有 incoming updatedAt >= 库里的才覆盖（后改的赢）。
    缺 syncId / updatedAt 的对象跳过。返回是否写入。"""
    sync_id = obj.get("syncId")
    updated_at = obj.get("updatedAt")
    if not isinstance(sync_id, str) or not sync_id:
        return False
    if not isinstance(updated_at, str) or not updated_at:
        return False
    with sync_conn() as conn:
        row = conn.execute(
            f"SELECT updated_at FROM {table} WHERE sync_id = ?", (sync_id,)
        ).fetchone()
        if row is not None and parse_iso(updated_at) < parse_iso(row["updated_at"]):
            return False  # 库里的更新，旧推送不覆盖
        conn.execute(
            f"""INSERT INTO {table} (sync_id, updated_at, data) VALUES (?, ?, ?)
                ON CONFLICT(sync_id) DO UPDATE
                SET updated_at = excluded.updated_at, data = excluded.data""",
            (sync_id, updated_at, json.dumps(obj, ensure_ascii=False)),
        )
    return True


def read_all(table: str, since: str | None = None) -> list[dict]:
    with sync_conn() as conn:
        rows = conn.execute(
            f"SELECT data, updated_at FROM {table} ORDER BY updated_at ASC"
        ).fetchall()
    out = []
    since_dt = parse_iso(since) if since else None
    for row in rows:
        if since_dt is not None and parse_iso(row["updated_at"]) <= since_dt:
            continue
        out.append(json.loads(row["data"]))
    return out


def full_dump() -> dict:
    return {table: read_all(table) for table in SYNC_TABLES}


# ---------------------------------------------------------------- 快照备份

def export_snapshots() -> None:
    """把两个库导出成 JSON 快照存 backups/，保留 7 天。"""
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    sync_path = BACKUPS_DIR / f"sync-{stamp}.json"
    sync_path.write_text(
        json.dumps(
            {**full_dump(), "exportedAt": now_iso()},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    with manuals_conn() as conn:
        rows = conn.execute("SELECT * FROM manuals ORDER BY id ASC").fetchall()
    manuals_path = BACKUPS_DIR / f"manuals-{stamp}.json"
    manuals_path.write_text(
        json.dumps(
            {
                "manuals": [dict(r) for r in rows],
                "exportedAt": now_iso(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # 保留 7 天：删掉旧快照
    cutoff = datetime.now(timezone.utc) - timedelta(days=SNAPSHOT_KEEP_DAYS)
    for path in BACKUPS_DIR.glob("*.json"):
        try:
            if datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) < cutoff:
                path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 生命周期

@app.on_event("startup")
def on_startup() -> None:
    init_dbs()
    export_snapshots()  # 启动时先做一份快照
    scheduler.add_job(export_snapshots, "cron", hour=3, minute=0, id="daily-snapshot")
    scheduler.start()


@app.on_event("shutdown")
def on_shutdown() -> None:
    scheduler.shutdown(wait=False)


# ---------------------------------------------------------------- 接口

@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/set-password")
def set_password(body: dict):
    password = body.get("password")
    if not isinstance(password, str) or len(password) < 6:
        raise HTTPException(status_code=400, detail="password_too_short")
    if get_password_hash() is not None:
        raise HTTPException(status_code=409, detail="password_already_set")
    set_password_hash(password)
    return {"ok": True}


@app.post("/auth/change-password")
def change_password(body: dict, _auth: None = Depends(require_auth)):
    old = body.get("oldPassword")
    new = body.get("newPassword")
    if not isinstance(new, str) or len(new) < 6:
        raise HTTPException(status_code=400, detail="password_too_short")
    if not isinstance(old, str) or not verify_password(old):
        raise HTTPException(status_code=401, detail="invalid_password")
    set_password_hash(new)
    revoke_all_tokens()  # 改密码后吊销全部旧 token
    return {"ok": True}


@app.post("/auth/login")
def login(body: dict):
    password = body.get("password")
    if not isinstance(password, str) or not verify_password(password):
        raise HTTPException(status_code=401, detail="invalid_password")
    token, expires_at = create_token()
    return {"token": token, "expiresAt": expires_at}


@app.get("/sync/pull")
def sync_pull(since: str | None = None, _auth: None = Depends(require_auth)):
    return {
        **{table: read_all(table, since) for table in SYNC_TABLES},
        "serverTime": now_iso(),
    }


@app.post("/sync/push")
def sync_push(body: dict, _auth: None = Depends(require_auth)):
    accepted = {}
    for table in SYNC_TABLES:
        items = body.get(table)
        if not isinstance(items, list):
            items = []
        accepted[table] = sum(1 for obj in items if isinstance(obj, dict) and upsert_object(table, obj))
    return {"ok": True, "accepted": accepted}


@app.get("/backup")
def backup(_auth: None = Depends(require_auth)):
    return {**full_dump(), "exportedAt": now_iso()}


def manual_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "model": row["model"],
        "year": row["year"],
        "title": row["title"],
        "filename": row["filename"],
        "size": row["size"],
        "uploadedAt": row["uploaded_at"],
    }


@app.get("/manuals/list")
def manuals_list(_auth: None = Depends(require_auth)):
    with manuals_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM manuals ORDER BY uploaded_at DESC, id DESC"
        ).fetchall()
    return {"manuals": [manual_to_dict(r) for r in rows]}


@app.post("/manuals/upload")
async def manuals_upload(
    file: UploadFile = File(...),
    model: str = Form(...),
    year: str = Form(...),
    title: str = Form(...),
    _auth: None = Depends(require_auth),
):
    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="not_a_pdf")
    # 分块读，超 50MB 拒绝；同时校验 PDF 魔数
    chunks: list[bytes] = []
    total = 0
    first = True
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        if first:
            if not chunk.startswith(b"%PDF-"):
                raise HTTPException(status_code=400, detail="not_a_pdf")
            first = False
        total += len(chunk)
        if total > MAX_PDF_BYTES:
            raise HTTPException(status_code=400, detail="file_too_large")
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail="not_a_pdf")
    data = b"".join(chunks)

    safe_name = re.sub(r"[^A-Za-z0-9._\-]", "_", filename)
    stored_name = f"{uuid.uuid4().hex[:12]}-{safe_name}"
    MANUALS_DIR.mkdir(parents=True, exist_ok=True)
    (MANUALS_DIR / stored_name).write_bytes(data)

    uploaded_at = now_iso()
    with manuals_conn() as conn:
        cur = conn.execute(
            "INSERT INTO manuals (model, year, title, filename, size, uploaded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (model, year, title, stored_name, total, uploaded_at),
        )
        manual_id = cur.lastrowid
        row = conn.execute(
            "SELECT * FROM manuals WHERE id = ?", (manual_id,)
        ).fetchone()
    return manual_to_dict(row)


@app.get("/manuals/{manual_id}/download")
def manuals_download(manual_id: int, _auth: None = Depends(require_auth)):
    with manuals_conn() as conn:
        row = conn.execute(
            "SELECT * FROM manuals WHERE id = ?", (manual_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="manual_not_found")
    path = MANUALS_DIR / row["filename"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file_not_found")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=row["filename"],
    )


UPLOAD_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>荡骑机车工作室 · 维修手册上传</title>
<style>
body { font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  max-width: 480px; margin: 40px auto; padding: 0 16px; color: #222; }
h1 { font-size: 20px; }
label { display: block; margin: 14px 0 4px; font-size: 14px; }
input { width: 100%; box-sizing: border-box; padding: 10px; font-size: 15px;
  border: 1px solid #ccc; border-radius: 6px; }
button { margin-top: 20px; width: 100%; padding: 12px; font-size: 16px;
  background: #e8590c; color: #fff; border: none; border-radius: 6px; }
#msg { margin-top: 16px; font-size: 14px; white-space: pre-wrap; }
</style>
</head>
<body>
<h1>上传维修手册（PDF）</h1>
<form id="form">
  <label>店主密码</label>
  <input type="password" id="password" required minlength="6" autocomplete="current-password">
  <label>车型（如：春风 450SR）</label>
  <input type="text" id="model" required>
  <label>年份（如：2024）</label>
  <input type="text" id="year" required>
  <label>标题（如：450SR 维修手册）</label>
  <input type="text" id="title" required>
  <label>PDF 文件（≤50MB）</label>
  <input type="file" id="file" accept="application/pdf,.pdf" required>
  <button type="submit">上传</button>
</form>
<p id="msg"></p>
<script>
document.getElementById('form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = document.getElementById('msg');
  msg.textContent = '正在登录…';
  try {
    const loginRes = await fetch('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: document.getElementById('password').value })
    });
    if (!loginRes.ok) { msg.textContent = '登录失败：密码不对或尚未设置密码。'; return; }
    const { token } = await loginRes.json();
    msg.textContent = '正在上传…';
    const fd = new FormData();
    fd.append('file', document.getElementById('file').files[0]);
    fd.append('model', document.getElementById('model').value);
    fd.append('year', document.getElementById('year').value);
    fd.append('title', document.getElementById('title').value);
    const upRes = await fetch('/manuals/upload', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token },
      body: fd
    });
    const data = await upRes.json();
    msg.textContent = upRes.ok
      ? '上传成功：' + data.title + '（' + data.model + ' ' + data.year + '）'
      : '上传失败：' + JSON.stringify(data);
  } catch (err) {
    msg.textContent = '出错：' + err;
  }
});
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def upload_page():
    return UPLOAD_PAGE_HTML
