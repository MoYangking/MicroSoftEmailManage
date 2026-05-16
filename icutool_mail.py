import os
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from database import Base, SessionLocal, engine, get_sqlite_database_path
from mail_service import MailServiceError, load_account_mails
from models import MailAccount, TokenRefreshLog
from token_refresh_service import (
    ALLOWED_PAGE_SIZES,
    TokenRefreshTaskRunningError,
    serialize_token_refresh_log,
    start_token_refresh_job_async,
    start_token_refresh_scheduler,
    stop_token_refresh_scheduler,
)


APP_DIR = Path(__file__).resolve().parent
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
APP_PORT = int(os.getenv("APP_PORT", os.getenv("PORT", "7860")))


def configure_runtime_timezone() -> None:
    if os.getenv("TZ") and hasattr(time, "tzset"):
        time.tzset()


configure_runtime_timezone()

Base.metadata.create_all(bind=engine)


class LoginBody(BaseModel):
    password: str


class ImportBody(BaseModel):
    text: str


class TagsBody(BaseModel):
    tags: str


class RemarkBody(BaseModel):
    remark: str


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def cleanup_temp_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def copy_sqlite_database(source_path: Path, target_path: Path) -> None:
    with sqlite3.connect(str(source_path), timeout=30) as source_conn:
        with sqlite3.connect(str(target_path), timeout=30) as target_conn:
            source_conn.backup(target_conn)


def validate_uploaded_database(upload_path: Path) -> None:
    with upload_path.open("rb") as file_obj:
        header = file_obj.read(16)

    if header != b"SQLite format 3\x00":
        raise HTTPException(status_code=400, detail="上传文件不是有效的 SQLite 数据库")

    try:
        with sqlite3.connect(str(upload_path), timeout=30) as upload_conn:
            integrity_row = upload_conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity_row or str(integrity_row[0]).lower() != "ok":
                raise HTTPException(status_code=400, detail="上传的数据库文件已损坏")

            table_names = {
                str(row[0])
                for row in upload_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
    except sqlite3.Error as exc:
        raise HTTPException(status_code=400, detail=f"读取上传数据库失败：{exc}") from exc

    if "mail_account" not in table_names:
        raise HTTPException(status_code=400, detail="上传的数据库不是当前系统可识别的 mail.db")


def require_token(x_token: Optional[str] = Header(default=None)):
    if x_token != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="unauthorized")


def require_preview_token(token: Optional[str] = Query(default=None)):
    if token != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="unauthorized")


def normalize_tags(tags: str) -> str:
    seen = []
    for item in tags.replace("\uff0c", ",").split(","):
        value = item.strip()
        if value and value not in seen:
            seen.append(value)
    return ",".join(seen)


def normalize_remark(remark: str) -> str:
    return (remark or "").strip()


def ensure_mail_account_schema() -> None:
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(mail_account)").fetchall()}
        if "remark" not in columns:
            conn.exec_driver_sql("ALTER TABLE mail_account ADD COLUMN remark TEXT NOT NULL DEFAULT ''")


def ensure_token_refresh_log_schema() -> None:
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(token_refresh_log)").fetchall()}
        if "html_content" not in columns:
            conn.exec_driver_sql("ALTER TABLE token_refresh_log ADD COLUMN html_content TEXT NOT NULL DEFAULT ''")


ensure_mail_account_schema()
ensure_token_refresh_log_schema()


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_token_refresh_scheduler()
    try:
        yield
    finally:
        stop_token_refresh_scheduler()


app = FastAPI(title="Hotmail Mail Manager", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


@app.get("/", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html", context={})


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.post("/login")
def login(body: LoginBody):
    if body.password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="password error")
    return {"token": ADMIN_PASSWORD}


@app.get("/api/accounts", dependencies=[Depends(require_token)])
def list_accounts(
    q: str = Query(default=""),
    tag: str = Query(default=""),
    db: Session = Depends(get_db),
):
    query = db.query(MailAccount)
    if q:
        like_text = f"%{q.strip()}%"
        query = query.filter(MailAccount.email.like(like_text))
    if tag:
        tag_text = tag.strip()
        if tag_text == "__NO_TAG__":
            query = query.filter(or_(MailAccount.tags.is_(None), MailAccount.tags == ""))
        else:
            query = query.filter(MailAccount.tags.like(f"%{tag_text}%"))

    accounts = query.order_by(MailAccount.id.desc()).all()
    return {
        "items": [
            {
                "id": account.id,
                "email": account.email,
                "tags": normalize_tags(account.tags or ""),
                "remark": normalize_remark(account.remark or ""),
                "created_at": account.created_at,
            }
            for account in accounts
        ]
    }


@app.post("/api/accounts/import", dependencies=[Depends(require_token)])
def import_accounts(body: ImportBody, db: Session = Depends(get_db)):
    lines = body.text.splitlines()
    inserted = 0
    updated = 0
    skipped = 0

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        parts = [part.strip() for part in line.split("----")]
        if len(parts) != 4:
            skipped += 1
            continue

        email_value, password, client_id, refresh_token = parts
        account = db.query(MailAccount).filter(MailAccount.email == email_value).first()
        now = int(time.time())

        if account is None:
            account = MailAccount(
                email=email_value,
                password=password,
                client_id=client_id,
                refresh_token=refresh_token,
                cached_access_token="",
                access_token_expire_time=0,
                tags="",
                remark="",
                created_at=now,
            )
            db.add(account)
            inserted += 1
        else:
            account.password = password
            account.client_id = client_id
            account.refresh_token = refresh_token
            updated += 1

    db.commit()
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


@app.post("/api/accounts/{account_id}/tags", dependencies=[Depends(require_token)])
def update_tags(account_id: int, body: TagsBody, db: Session = Depends(get_db)):
    account = db.query(MailAccount).filter(MailAccount.id == account_id).first()
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")

    account.tags = normalize_tags(body.tags)
    db.commit()
    return {"ok": True, "tags": account.tags}


@app.post("/api/accounts/{account_id}/remark", dependencies=[Depends(require_token)])
def update_remark(account_id: int, body: RemarkBody, db: Session = Depends(get_db)):
    account = db.query(MailAccount).filter(MailAccount.id == account_id).first()
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")

    account.remark = normalize_remark(body.remark)
    db.commit()
    return {"ok": True, "remark": account.remark}


@app.get("/api/accounts/{account_id}/mails", dependencies=[Depends(require_token)])
def get_account_mails(
    account_id: int,
    folder: str = Query(default="inbox"),
    db: Session = Depends(get_db),
):
    account = db.query(MailAccount).filter(MailAccount.id == account_id).first()
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")

    try:
        items = load_account_mails(account, db, folder=folder, limit=20)
        return {"items": items}
    except MailServiceError as exc:
        raise HTTPException(status_code=400, detail=exc.message)


@app.get("/api/token-refresh-logs", dependencies=[Depends(require_token)])
def list_token_refresh_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    if page_size not in ALLOWED_PAGE_SIZES:
        raise HTTPException(status_code=400, detail="每页条数仅支持 10、30、50")

    query = db.query(TokenRefreshLog)
    total = query.count()
    total_pages = max((total + page_size - 1) // page_size, 1)
    items = (
        query.order_by(TokenRefreshLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return {
        "items": [serialize_token_refresh_log(item) for item in items],
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    }


@app.get("/api/database/download", dependencies=[Depends(require_token)])
def download_database():
    try:
        source_path = get_sqlite_database_path()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if not source_path.exists():
        raise HTTPException(status_code=404, detail="数据库文件不存在")

    backup_file = tempfile.NamedTemporaryFile(prefix="mail-manager-", suffix=".db", delete=False)
    backup_path = Path(backup_file.name)
    backup_file.close()

    try:
        copy_sqlite_database(source_path, backup_path)
    except sqlite3.Error as exc:
        cleanup_temp_file(backup_path)
        raise HTTPException(status_code=500, detail=f"导出数据库失败：{exc}") from exc

    return FileResponse(
        path=str(backup_path),
        media_type="application/octet-stream",
        filename="mail.db",
        background=BackgroundTask(cleanup_temp_file, backup_path),
    )


@app.post("/api/database/upload", dependencies=[Depends(require_token)])
async def upload_database(request: Request):
    try:
        target_path = get_sqlite_database_path()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    upload_temp_file = tempfile.NamedTemporaryFile(prefix="mail-manager-upload-", suffix=".db", delete=False)
    upload_temp_path = Path(upload_temp_file.name)
    upload_temp_file.close()

    rollback_temp_file = tempfile.NamedTemporaryFile(prefix="mail-manager-rollback-", suffix=".db", delete=False)
    rollback_temp_path = Path(rollback_temp_file.name)
    rollback_temp_file.close()

    database_replaced = False

    try:
        with upload_temp_path.open("wb") as file_obj:
            async for chunk in request.stream():
                if chunk:
                    file_obj.write(chunk)

        if upload_temp_path.stat().st_size == 0:
            raise HTTPException(status_code=400, detail="上传文件不能为空")

        validate_uploaded_database(upload_temp_path)

        target_path.parent.mkdir(parents=True, exist_ok=True)
        stop_token_refresh_scheduler()
        engine.dispose()

        if target_path.exists():
            copy_sqlite_database(target_path, rollback_temp_path)

        copy_sqlite_database(upload_temp_path, target_path)
        database_replaced = True

        engine.dispose()
        Base.metadata.create_all(bind=engine)
        ensure_mail_account_schema()
        ensure_token_refresh_log_schema()
    except HTTPException:
        if database_replaced and rollback_temp_path.exists() and rollback_temp_path.stat().st_size > 0:
            engine.dispose()
            copy_sqlite_database(rollback_temp_path, target_path)
            engine.dispose()
        raise
    except Exception as exc:
        if database_replaced and rollback_temp_path.exists() and rollback_temp_path.stat().st_size > 0:
            try:
                engine.dispose()
                copy_sqlite_database(rollback_temp_path, target_path)
                engine.dispose()
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=f"上传数据库失败：{exc}") from exc
    finally:
        cleanup_temp_file(upload_temp_path)
        cleanup_temp_file(rollback_temp_path)
        start_token_refresh_scheduler()

    return {
        "ok": True,
        "message": "数据库上传成功",
    }


@app.get("/token-refresh-logs/{log_id}/preview", response_class=HTMLResponse)
def preview_token_refresh_log_html(
    log_id: int,
    _: None = Depends(require_preview_token),
    db: Session = Depends(get_db),
):
    log = db.query(TokenRefreshLog).filter(TokenRefreshLog.id == log_id).first()
    if log is None:
        raise HTTPException(status_code=404, detail="log not found")
    if not (log.html_content or "").strip():
        raise HTTPException(status_code=404, detail="html not found")
    return HTMLResponse(content=log.html_content)


@app.post("/api/token-refresh-logs/trigger", dependencies=[Depends(require_token)])
def trigger_token_refresh_task():
    try:
        start_token_refresh_job_async(trigger_type="manual")
    except TokenRefreshTaskRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        "ok": True,
        "message": "刷新任务已开始，正在后台执行",
    }


@app.get("/health")
def health():
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=APP_PORT)
