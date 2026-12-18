from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import re
import secrets
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from PIL import Image, UnidentifiedImageError
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, ConfigDict, Field

from config import settings
from database import db_manager
from deps import require_module, require_permission
from routers.workflow import get_workflow_db
from services.audit import record_admin_audit, request_audit_fields
from services.custom_qr_forms import MAX_FIELDS, MAX_PHOTO_BYTES, FormSchema, json_text, validate_answers
from services.permissions import VENUE_EXPORT, VENUE_MANAGE, VENUE_VIEW, WORKFLOW_TICKET_CREATE
from services.qmf_config import decrypt_secret, encrypt_secret

admin_router = APIRouter(prefix="/api/custom-qr-forms", tags=["二维码管理"])
router = APIRouter(prefix="/api/public/custom-form", tags=["公开二维码表单"])
_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "custom_qr_form"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_BODY = 768 * 1024
_MULTIPART_LIMIT = MAX_FIELDS * MAX_PHOTO_BYTES + 2 * _MAX_BODY
_PHOTO_TYPES = {"JPEG": "jpeg", "PNG": "png", "WEBP": "webp"}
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


def _public_base() -> str:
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
    return f"{parsed.scheme}://{parsed.netloc}{prefix}"


def _public_url(token: str) -> str:
    return f"{_public_base()}/api/public/custom-form#{token}"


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
async def list_forms(page: int = Query(1, ge=1, le=10000), unified: bool = False, user=Depends(require_permission(VENUE_VIEW)), conn=Depends(form_db)):
    if unified:
        async with conn.cursor() as cur:
            await cur.execute("SELECT (SELECT COUNT(*) FROM _custom_qr_forms) + (SELECT COUNT(*) FROM _workflow_qr_codes) + (SELECT COUNT(*) FROM _venue_codes WHERE status <> 'deleted')")
            total = (await cur.fetchone())[0]
            await cur.execute("""
                SELECT id,title,revision,published_version,enabled,destination FROM (
                    SELECT id,title,revision,published_version,enabled,'collection' AS destination FROM _custom_qr_forms
                    UNION ALL SELECT id,title,NULL,NULL,enabled,'workflow' FROM _workflow_qr_codes
                    UNION ALL SELECT id,name,NULL,NULL,status='active','legacy_venue' FROM _venue_codes WHERE status <> 'deleted'
                ) codes ORDER BY id DESC,destination LIMIT 20 OFFSET %s
            """, ((page-1)*20,))
            rows = await cur.fetchall()
        return {"data": [{"id": r[0], "title": r[1], "revision": r[2], "published_version": r[3], "enabled": bool(r[4]), "destination": r[5]} for r in rows], "total": total}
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


class WorkflowCodeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100)
    process_definition_id: int = Field(gt=0)


_PUBLISHED_WORKFLOW = """
    FROM process_definitions d JOIN process_versions v
        ON v.id=d.current_version_id AND v.process_definition_id=d.id
    LEFT JOIN form_definitions f ON f.id=d.form_definition_id AND f.enabled=1
    LEFT JOIN form_versions fv ON fv.id=f.current_version_id AND fv.form_definition_id=f.id AND fv.status='published'
    WHERE d.enabled=1 AND v.status='published' AND (d.form_definition_id IS NULL OR fv.id IS NOT NULL)
"""


@admin_router.get("/workflow/options", dependencies=[Depends(require_module("workflow")), Depends(require_permission(WORKFLOW_TICKET_CREATE))])
async def workflow_options(_user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(get_workflow_db)):
    async with conn.cursor() as cur:
        await cur.execute(f"SELECT d.id,d.name {_PUBLISHED_WORKFLOW} ORDER BY d.name,d.id")
        return {"data": [{"id": row[0], "name": row[1]} for row in await cur.fetchall()]}


@admin_router.post("/workflow", status_code=201, dependencies=[Depends(require_module("workflow")), Depends(require_permission(WORKFLOW_TICKET_CREATE))])
async def create_workflow_code(data: WorkflowCodeCreate, request: Request, user=Depends(require_permission(VENUE_MANAGE)),
                               conn=Depends(form_db), workflow_conn=Depends(get_workflow_db)):
    _public_base()
    async with workflow_conn.cursor() as cur:
        await cur.execute(f"SELECT 1 {_PUBLISHED_WORKFLOW} AND d.id=%s", (data.process_definition_id,))
        if not await cur.fetchone():
            raise HTTPException(422, "流程当前不可发起")
    async with conn.cursor() as cur:
        await cur.execute("INSERT INTO _workflow_qr_codes (title,process_definition_id,token) VALUES (%s,%s,%s)",
                          (data.title, data.process_definition_id, secrets.token_hex(16)))
        code_id = cur.lastrowid
    await _audit(user, request, "create_workflow_code", code_id, None)
    return {"id": code_id}


@admin_router.put("/workflow/{code_id}/enabled")
async def set_workflow_code_enabled(code_id: int, request: Request, enabled: bool,
                                    user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM _workflow_qr_codes WHERE id=%s", (code_id,))
        if not await cur.fetchone():
            raise HTTPException(404, "二维码不存在")
        await cur.execute("UPDATE _workflow_qr_codes SET enabled=%s WHERE id=%s", (enabled, code_id))
    await _audit(user, request, "enable_workflow_code" if enabled else "disable_workflow_code", code_id, None)
    return {"enabled": enabled}


@admin_router.get("/workflow/{code_id}/qrcode")
async def read_workflow_qrcode(code_id: int, format: str = Query("json", pattern="^(json|png)$"),
                               user=Depends(require_permission(VENUE_VIEW)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("SELECT token FROM _workflow_qr_codes WHERE id=%s AND enabled=1", (code_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "二维码已停用或不存在")
    url = f"{_public_base()}/workflow/scan?qr={row[0]}"
    if format == "png":
        return _qr_image(url)
    return Response(json_text({"url": url, "image_url": f"/api/custom-qr-forms/workflow/{code_id}/qrcode?format=png"}), media_type="application/json", headers=_NO_CACHE)


def _qr_image(url: str):
    import qrcode

    output = io.BytesIO()
    qrcode.make(url).save(output, format="PNG")
    return Response(output.getvalue(), media_type="image/png", headers=_NO_CACHE)


async def workflow_code_destination(conn, token: str):
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise HTTPException(404, "工单二维码不可用")
    async with conn.cursor() as cur:
        await cur.execute("SELECT process_definition_id FROM _workflow_qr_codes WHERE token=%s AND enabled=1", (token,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "工单二维码不可用")
    return int(row[0])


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
        return _qr_image(url)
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
    values = json.loads(answers)
    photo_ids = {field.id for field in FormSchema.model_validate_json(row[3]).fields if field.type == "photo"}
    return Response(json_text({"id": submission_id, "version": row[0], "submitted_at": _utc(row[1]),
                               "answers": {key: value for key, value in values.items() if key not in photo_ids},
                               "photos": [key for key in values if key in photo_ids], "schema": json.loads(row[3])}),
                    media_type="application/json", headers=_NO_CACHE)


def _decode_photo(row):
    if row[0] not in _PHOTO_TYPES.values():
        raise HTTPException(503, "photo_unavailable")
    try:
        decoded = base64.b64decode(decrypt_secret(row[1]), validate=True)
        if not decoded:
            raise ValueError
        return decoded, row[0]
    except ValueError:
        raise HTTPException(503, "photo_unavailable") from None


@admin_router.get("/{form_id}/submissions/{submission_id}/photos/{field_id}")
async def read_photo(form_id: int, submission_id: int, field_id: str, request: Request,
                     user=Depends(require_permission(VENUE_MANAGE)), conn=Depends(form_db)):
    async with conn.cursor() as cur:
        await cur.execute("""
            SELECT p.photo_type,p.encrypted_content FROM _custom_qr_submission_photos p
            JOIN _custom_qr_form_submissions s ON s.id=p.submission_id
            WHERE s.form_id=%s AND s.id=%s AND p.field_id=%s
        """, (form_id, submission_id, field_id))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "photo_not_found")
    content, suffix = _decode_photo(row)
    await _audit(user, request, "read_photo", form_id, None)
    return Response(content, media_type=f"image/{suffix}", headers={**_NO_CACHE, "X-Content-Type-Options": "nosniff"})


@admin_router.get("/{form_id}/submissions/{submission_id}/export")
async def export_submission(form_id: int, submission_id: int, request: Request,
                            user=Depends(require_permission(VENUE_MANAGE)),
                            _export=Depends(require_permission(VENUE_EXPORT)), conn=Depends(form_db)):
    import tempfile
    from starlette.responses import StreamingResponse

    detail = json.loads((await read_submission(form_id, submission_id, request, user, conn)).body)
    output = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("submission.json", json_text(detail))
            async with conn.cursor() as cur:
                for field_id in detail["photos"]:
                    await cur.execute("SELECT photo_type,encrypted_content FROM _custom_qr_submission_photos WHERE submission_id=%s AND field_id=%s", (submission_id, field_id))
                    row = await cur.fetchone()
                    if not row:
                        raise HTTPException(503, "photo_unavailable")
                    content, suffix = _decode_photo(row)
                    archive.writestr(f"photos/{field_id}.{suffix}", content)
        await _audit(user, request, "export_submission", form_id, detail["version"])
        output.seek(0)
    except BaseException:
        output.close()
        raise

    def chunks():
        with output:
            while chunk := output.read(64 * 1024):
                yield chunk

    return StreamingResponse(chunks(), media_type="application/zip", headers={**_NO_CACHE, "Content-Disposition": f'attachment; filename="submission-{submission_id}.zip"'})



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
    return _decode_body(raw, keys)


def _decode_body(raw, keys):
    try:
        value = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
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


def _check_submit(data):
    key = data["submission_key"]
    if type(data["version"]) is not int or not isinstance(data["answers"], dict) or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        raise HTTPException(422, "invalid_payload")


async def _submit_input(request: Request):
    keys = {"token", "version", "submission_key", "answers"}
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        data = await _public_body(request, "submit", keys)
        _check_submit(data)
        yield data, {}
        return

    _rate_limit(request, "submit")

    async def bounded_stream():
        received = 0
        try:
            async for chunk in request.stream():
                received += len(chunk)
                if received > _MULTIPART_LIMIT:
                    raise MultiPartException("request_too_large")
                yield chunk
        except ClientDisconnect:
            raise MultiPartException("upload_disconnected") from None

    try:
        parser = MultiPartParser(request.headers, bounded_stream(), max_files=MAX_FIELDS, max_fields=1)
        parser.max_part_size = _MAX_BODY
        fields = await parser.parse()
    except MultiPartException as error:
        raise HTTPException(413 if error.message == "request_too_large" else 422, "invalid_upload") from None
    except MultipartParseError:
        raise HTTPException(422, "invalid_upload") from None
    try:
        payload = fields.get("payload")
        if not isinstance(payload, str):
            raise HTTPException(422, "invalid_payload")
        data = _decode_body(payload, keys)
        _check_submit(data)
        uploads = {}
        for key, upload in fields.multi_items():
            if key == "payload" and isinstance(upload, str):
                continue
            if not isinstance(upload, UploadFile) or not key.startswith("photo:") or key[6:] in uploads:
                raise HTTPException(422, "invalid_upload")
            uploads[key[6:]] = upload
        yield data, uploads
    finally:
        await fields.close()


def _inspect_photo(stream):
    try:
        with Image.open(stream) as photo:
            kind = _PHOTO_TYPES.get(photo.format)
            if not kind:
                raise ValueError
            photo.verify()
        return kind
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, UnidentifiedImageError):
        return None


async def _validated_submission(schema, data, uploads):
    # Determine visibility before touching any uploaded file; forged hidden answers are discarded.
    visible, errors = validate_answers(schema, data["answers"], dict.fromkeys(uploads, "pending"))
    if errors:
        return visible, errors, {}
    types = {}
    for field_id, upload in uploads.items():
        if field_id not in visible:
            continue
        if not upload.size or upload.size > MAX_PHOTO_BYTES:
            errors[field_id] = "invalid_photo"
            continue
        kind = await asyncio.to_thread(_inspect_photo, upload.file)
        if not kind:
            errors[field_id] = "invalid_photo"
            continue
        await upload.seek(0)
        raw = await upload.read(MAX_PHOTO_BYTES)
        visible[field_id] = hashlib.sha256(raw).hexdigest()
        types[field_id] = kind
    return visible, errors, types


@router.post("/submit")
async def public_submit(data=Depends(_submit_input), conn=Depends(form_db)):
    data, uploads = data if isinstance(data, tuple) else (data, {})
    key = data["submission_key"]
    # Read and validate before holding the form lock. Re-check identity under the lock before inserting.
    async with conn.cursor() as cur:
        form_id, version = await _published(cur, data["token"])
        await cur.execute("SELECT version,encrypted_answers FROM _custom_qr_form_submissions WHERE form_id=%s AND submission_key=%s", (form_id, key))
        previous = await cur.fetchone()
        if previous and previous[0] != data["version"]:
            raise HTTPException(409, "submission_already_received")
        if not previous and version != data["version"]:
            raise HTTPException(409, "form_version_changed")
        schema = await _schema(cur, form_id, data["version"])
    answers, errors, types = await _validated_submission(schema, data, uploads)
    await conn.begin()
    try:
        async with conn.cursor() as cur:
            form_id, version = await _published(cur, data["token"], lock=True)
            await cur.execute("SELECT version,encrypted_answers FROM _custom_qr_form_submissions WHERE form_id=%s AND submission_key=%s", (form_id, key))
            previous = await cur.fetchone()
            if previous:
                if previous[0] != data["version"] or errors or not hmac.compare_digest(decrypt_secret(previous[1]).encode(), json_text(answers).encode()):
                    raise HTTPException(409, "submission_already_received")
            else:
                if data["version"] != version:
                    raise HTTPException(409, "form_version_changed")
                if errors:
                    raise HTTPException(422, {"code": "invalid_answers", "fields": errors})
                await cur.execute("INSERT INTO _custom_qr_form_submissions (form_id,version,submission_key,encrypted_answers,submitted_at) VALUES (%s,%s,%s,%s,UTC_TIMESTAMP())", (form_id, version, key, encrypt_secret(json_text(answers))))
                submission_id = cur.lastrowid
                for field_id, kind in types.items():
                    upload = uploads[field_id]
                    await upload.seek(0)
                    raw = await upload.read(MAX_PHOTO_BYTES)
                    encrypted = await asyncio.to_thread(encrypt_secret, base64.b64encode(raw).decode("ascii"))
                    await cur.execute("INSERT INTO _custom_qr_submission_photos (submission_id,field_id,photo_type,encrypted_content) VALUES (%s,%s,%s,%s)", (submission_id, field_id, kind, encrypted))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return {"accepted": True}
