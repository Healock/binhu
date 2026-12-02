from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from config import settings
from database import db_manager
from deps import require_permission
from services.audit import record_admin_audit, request_audit_fields
from services.custom_qr_forms import FormSchema, json_text, validate_answers
from services.permissions import VENUE_MANAGE, VENUE_VIEW
from services.qmf_config import decrypt_secret, encrypt_secret

admin_router = APIRouter(prefix="/api/custom-qr-forms", tags=["二维码管理"])
router = APIRouter(prefix="/api/public/custom-form", tags=["公开二维码表单"])
_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "custom_qr_form"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_BODY = 768 * 1024
_NO_CACHE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_rate: dict[tuple, tuple[float, int]] = {}
_EDIT_ROW = "id,draft_json,revision,published_version,enabled"


async def form_db():
    try:
        pool = db_manager.get_pool("registry")
        conn = await asyncio.wait_for(pool.acquire(), timeout=settings.MYSQL_POOL_ACQUIRE_TIMEOUT_SECONDS)
    except (ValueError, TimeoutError):
        raise HTTPException(503, "custom_form_unavailable") from None
    try:
        yield conn
    finally:
        pool.release(conn)


class DraftEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    draft: FormSchema


class StateChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)


def _digest(token: str) -> str:
    message = f"custom-form:{settings.APP_ENVIRONMENT}:{token}".encode()
    return hmac.new(settings.registry_hmac_key.encode(), message, hashlib.sha256).hexdigest()


def _public_url(token: str) -> str:
    base = settings.PUBLIC_WEB_BASE_URL.strip().rstrip("/")
    env = settings.APP_ENVIRONMENT
    prefix = {"production": "", "staging": "/staging", "development": "/dev"}.get(env)
    try:
        parsed = urlsplit(base)
        local = env == "development" and parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if prefix is None or not parsed.hostname or any(ch.isspace() or ch == "\\" for ch in base) or (parsed.scheme != "https" and not local) or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in {"", prefix}:
            raise ValueError
    except ValueError:
        raise HTTPException(503, "平台公开地址未配置或与当前环境不符，暂不能发布二维码") from None
    # A fragment reaches the browser but is never sent in access logs or HTTP Referer.
    # Staging and Production may share an HTTPS origin; the environment fixes the route.
    return f"{parsed.scheme}://{parsed.netloc}{prefix}/api/public/custom-form#{token}"


def _form(row) -> dict:
    return {"id": row[0], "draft": json.loads(row[1]), "revision": row[2], "published_version": row[3], "enabled": bool(row[4])}


async def _read_form(cur, form_id: int, *, lock=False):
    await cur.execute(f"SELECT {_EDIT_ROW} FROM _custom_qr_forms WHERE id=%s" + (" FOR UPDATE" if lock else ""), (form_id,))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "表单不存在")
    return row


async def _audit(user, request, verb, form_id, version):
    await record_admin_audit(user, f"custom_qr_form.{verb}", target_type="custom_qr_form", target_name=str(form_id), detail={"version": version}, **request_audit_fields(request))


@admin_router.get("")
async def list_forms(page: int = Query(1, ge=1, le=10000), user=Depends(require_permission(VENUE_VIEW)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("SELECT COUNT(*) FROM _custom_qr_forms")
        total = (await cur.fetchone())[0]
        await cur.execute("SELECT id,title,revision,published_version,enabled FROM _custom_qr_forms ORDER BY id DESC LIMIT 20 OFFSET %s", ((page-1)*20,))
        rows = await cur.fetchall()
    return {"data": [{"id": row[0], "title": row[1], "revision": row[2], "published_version": row[3], "enabled": bool(row[4])} for row in rows], "total": total}


@admin_router.post("", status_code=201)
async def create_form(draft: FormSchema, request: Request, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    token = secrets.token_urlsafe(32)
    async with conn.cursor() as cur:
        await cur.execute("INSERT INTO _custom_qr_forms (title,draft_json,token_hmac,encrypted_token,created_by) VALUES (%s,%s,%s,%s,%s)", (draft.title, json_text(draft.model_dump()), _digest(token), encrypt_secret(token), user["id"]))
        form_id = cur.lastrowid
    await _audit(user, request, "create", form_id, 1)
    return _form((form_id, json_text(draft.model_dump()), 1, None, False))


@admin_router.get("/{form_id}")
async def get_form(form_id: int, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        return _form(await _read_form(cur, form_id))


@admin_router.put("/{form_id}")
async def edit_form(form_id: int, data: DraftEdit, request: Request, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    draft_json = json_text(data.draft.model_dump())
    async with conn.cursor() as cur:
        await cur.execute("UPDATE _custom_qr_forms SET title=%s,draft_json=%s,revision=revision+1 WHERE id=%s AND revision=%s", (data.draft.title, draft_json, form_id, data.revision))
        if not cur.rowcount:
            await _read_form(cur, form_id)
            raise HTTPException(409, "表单已变更，请重新打开后操作")
    await _audit(user, request, "edit", form_id, data.revision+1)
    return {"revision": data.revision+1}


@admin_router.post("/{form_id}/publish")
async def publish_form(form_id: int, data: StateChange, request: Request, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    _public_url("")
    await conn.begin()
    try:
        async with conn.cursor() as cur:
            row = await _read_form(cur, form_id, lock=True)
            if row[2] != data.revision:
                raise HTTPException(409, "表单已变更，请重新打开后发布")
            if not FormSchema.model_validate_json(row[1]).fields:
                raise HTTPException(422, "请至少配置一个字段后再发布")
            version = (row[3] or 0) + 1
            await cur.execute("INSERT INTO _custom_qr_form_versions (form_id,version,schema_json,published_by,published_at) VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())", (form_id, version, row[1], user["id"]))
            await cur.execute("UPDATE _custom_qr_forms SET enabled=1,published_version=%s,revision=revision+1 WHERE id=%s", (version, form_id))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    await _audit(user, request, "publish", form_id, version)
    return {"published_version": version, "revision": data.revision+1}


@admin_router.post("/{form_id}/disable")
async def disable_form(form_id: int, data: StateChange, request: Request, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("UPDATE _custom_qr_forms SET enabled=0,revision=revision+1 WHERE id=%s AND revision=%s AND enabled=1", (form_id, data.revision))
        if not cur.rowcount:
            await _read_form(cur, form_id)
            raise HTTPException(409, "表单状态已变化，请刷新后操作")
    await _audit(user, request, "disable", form_id, data.revision+1)
    return {"revision": data.revision+1}


@admin_router.get("/{form_id}/qrcode")
async def read_qrcode(form_id: int, format: str = Query("json", pattern="^(json|png)$"), user=Depends(require_permission(VENUE_VIEW)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("SELECT encrypted_token FROM _custom_qr_forms WHERE id=%s AND enabled=1", (form_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "表单尚未发布或已停用")
    token = decrypt_secret(row[0])
    if not _TOKEN.fullmatch(token):
        raise HTTPException(503, "二维码暂不可用")
    url = _public_url(token)
    if format == "png":
        import qrcode

        output = io.BytesIO()
        qrcode.make(url).save(output, format="PNG")
        return Response(output.getvalue(), media_type="image/png", headers=_NO_CACHE)
    return Response(json_text({"url": url, "image_url": f"/api/custom-qr-forms/{form_id}/qrcode?format=png"}), media_type="application/json", headers=_NO_CACHE)


def _utc(timestamp: datetime) -> str:
    return timestamp.replace(tzinfo=timezone.utc).isoformat()


@admin_router.get("/{form_id}/submissions")
async def list_submissions(form_id: int, page: int = Query(1, ge=1, le=10000), user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await _read_form(cur, form_id)
        await cur.execute("SELECT COUNT(*) FROM _custom_qr_form_submissions WHERE form_id=%s", (form_id,))
        total = (await cur.fetchone())[0]
        await cur.execute("SELECT id,version,submitted_at FROM _custom_qr_form_submissions WHERE form_id=%s ORDER BY id DESC LIMIT 20 OFFSET %s", (form_id, (page-1)*20))
        rows = await cur.fetchall()
    return {"data": [{"id": row[0], "version": row[1], "submitted_at": _utc(row[2])} for row in rows], "total": total}


@admin_router.get("/{form_id}/submissions/{submission_id}")
async def read_submission(form_id: int, submission_id: int, request: Request, user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT s.version,s.submitted_at,s.encrypted_answers,v.schema_json
            FROM _custom_qr_form_submissions s JOIN _custom_qr_form_versions v ON v.form_id=s.form_id AND v.version=s.version
            WHERE s.form_id=%s AND s.id=%s
        """, (form_id, submission_id))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "填报记录不存在")
    answers = decrypt_secret(row[2])
    if not answers:
        raise HTTPException(503, "填报记录暂不可读取")
    await _audit(user, request, "read_submission", form_id, row[0])
    return Response(json_text({"id": submission_id, "version": row[0], "submitted_at": _utc(row[1]), "answers": json.loads(answers), "schema": json.loads(row[3])}), media_type="application/json", headers=_NO_CACHE)


@router.get("")
async def public_page():
    return FileResponse(_ASSETS / "index.html", headers={**_NO_CACHE,
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/style.css")
async def public_style():
    return FileResponse(_ASSETS / "style.css", media_type="text/css", headers={"X-Content-Type-Options": "nosniff"})


@router.get("/form.js")
async def public_script():
    return FileResponse(_ASSETS / "form.js", media_type="text/javascript", headers={"X-Content-Type-Options": "nosniff"})


def _rate_limit(request: Request, action: str) -> None:
    now = time.monotonic()
    key = (action, request.client.host if request.client else "unknown")
    reset, count = _rate.get(key, (now+60, 0))
    if reset <= now:
        reset, count = now+60, 0
    if key not in _rate and len(_rate) >= 4096:
        for old, (deadline, _) in list(_rate.items()):
            if deadline <= now:
                del _rate[old]
        if len(_rate) >= 4096:
            raise HTTPException(429, "rate_limited")
    if count >= 120:
        raise HTTPException(429, "rate_limited")
    _rate[key] = (reset, count+1)


async def _public_body(request: Request, action: str, keys: set) -> dict:
    _rate_limit(request, action)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "invalid_content_type")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, "request_too_large")
        raw.extend(chunk)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(422, "invalid_payload") from None
    if not isinstance(value, dict) or value.keys() != keys:
        raise HTTPException(422, "invalid_payload")
    if not isinstance(value["token"], str) or not _TOKEN.fullmatch(value["token"]):
        raise HTTPException(404, "form_unavailable")
    return value


async def _published(cur, token: str, *, lock=False):
    await cur.execute("SELECT id,published_version,enabled FROM _custom_qr_forms WHERE token_hmac=%s" + (" FOR UPDATE" if lock else ""), (_digest(token),))
    row = await cur.fetchone()
    if not row or not row[2] or row[1] is None:
        raise HTTPException(404, "form_unavailable")
    return row[0], row[1]


async def _schema(cur, form_id, version):
    await cur.execute("SELECT schema_json FROM _custom_qr_form_versions WHERE form_id=%s AND version=%s", (form_id, version))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(503, "custom_form_unavailable")
    return FormSchema.model_validate_json(row[0])


async def _schema_input(request: Request):
    return await _public_body(request, "schema", {"token"})


@router.post("/schema")
async def public_schema(data=Depends(_schema_input), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        form_id, version = await _published(cur, data["token"])
        schema = await _schema(cur, form_id, version)
    return Response(json_text({"version": version, "schema": schema.model_dump()}), media_type="application/json", headers=_NO_CACHE)


async def _submit_input(request: Request):
    data = await _public_body(request, "submit", {"token", "version", "submission_key", "answers"})
    key = data["submission_key"]
    if type(data["version"]) is not int or not isinstance(data["answers"], dict) or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        raise HTTPException(422, "invalid_payload")
    return data


@router.post("/submit")
async def public_submit(data=Depends(_submit_input), conn=Depends(form_db)):
    key = data["submission_key"]
    await conn.begin()
    try:
        async with conn.cursor() as cur:
            form_id, version = await _published(cur, data["token"], lock=True)
            await cur.execute("SELECT version,encrypted_answers FROM _custom_qr_form_submissions WHERE form_id=%s AND submission_key=%s", (form_id, key))
            previous = await cur.fetchone()
            if previous:
                if previous[0] != data["version"]:
                    raise HTTPException(409, "submission_already_received")
                schema = await _schema(cur, form_id, previous[0])
                answers, errors = validate_answers(schema, data["answers"])
                if errors or not hmac.compare_digest(decrypt_secret(previous[1]).encode(), json_text(answers).encode()):
                    raise HTTPException(409, "submission_already_received")
            else:
                if data["version"] != version:
                    raise HTTPException(409, "form_version_changed")
                schema = await _schema(cur, form_id, version)
                answers, errors = validate_answers(schema, data["answers"])
                if errors:
                    raise HTTPException(422, {"code": "invalid_answers", "fields": errors})
                await cur.execute("INSERT INTO _custom_qr_form_submissions (form_id,version,submission_key,encrypted_answers,submitted_at) VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())", (form_id, version, key, encrypt_secret(json_text(answers))))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return {"accepted": True}
