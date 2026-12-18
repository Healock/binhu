import io
import json
import os
import zipfile
import sqlite3
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from PIL import Image

os.environ.setdefault("MYSQL_PASSWORD", "test-password")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key")

from deps import get_current_user
from routers import custom_qr_forms as qr
from services.client_compatibility import ClientCompatibilityMiddleware, should_check_write_version
from services.custom_qr_forms import FormSchema, validate_answers
from services.permissions import VENUE_EXPORT, VENUE_MANAGE, VENUE_VIEW


class Cursor:
    """Execute real queries against a disposable stand-in; no InnoDB claims."""
    def __init__(self, database):
        self.cursor = database.cursor()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.cursor.close()

    async def execute(self, query, params=()):
        self.cursor.execute(query.replace(" FOR UPDATE", "").replace("%s", "?"), params)
        self.rowcount = self.cursor.rowcount
        self.lastrowid = self.cursor.lastrowid

    async def fetchone(self):
        return self.cursor.fetchone()

    async def fetchall(self):
        return self.cursor.fetchall()


@pytest.fixture
def setup(monkeypatch):
    conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    conn.create_function("UTC_TIMESTAMP", 0, lambda: "2026-12-02 01:00:00")
    conn.executescript("""
        CREATE TABLE _custom_qr_forms (
            id INTEGER PRIMARY KEY, title TEXT, draft_json TEXT, revision INTEGER DEFAULT 1,
            published_version INTEGER, enabled INTEGER DEFAULT 0, token_hmac TEXT UNIQUE,
            encrypted_token TEXT, created_by INTEGER
        );
        CREATE TABLE _custom_qr_form_versions (
            form_id INTEGER, version INTEGER, schema_json TEXT, published_by INTEGER, published_at TEXT,
            PRIMARY KEY (form_id,version)
        );
        CREATE TABLE _venue_codes (id INTEGER PRIMARY KEY, name TEXT, status TEXT);
        CREATE TABLE _workflow_qr_codes (id INTEGER PRIMARY KEY, title TEXT, enabled INTEGER, process_definition_id INTEGER, token TEXT);
        CREATE TABLE _custom_qr_submission_photos (
            submission_id INTEGER, field_id TEXT, photo_type TEXT, encrypted_content TEXT,
            PRIMARY KEY (submission_id, field_id)
        );
        CREATE TABLE _custom_qr_form_submissions (
            id INTEGER PRIMARY KEY, form_id INTEGER, version INTEGER, submission_key TEXT,
            encrypted_answers TEXT, submitted_at TEXT, UNIQUE(form_id, submission_key)
        );
    """)
    conn.row_factory = lambda cursor, row: tuple(
        datetime.fromisoformat(value) if col[0] == "submitted_at" else value
        for col, value in zip(cursor.description, row)
    )

    async def run(sql):
        conn.execute(sql)

    async def form_db():
        yield SimpleNamespace(cursor=lambda: Cursor(conn), begin=lambda: run("BEGIN"),
                              commit=lambda: run("COMMIT"), rollback=lambda: run("ROLLBACK"))

    async def user(request: Request):
        role = request.headers.get("test-role")
        if role is None:
            raise HTTPException(401, "unauthenticated")
        permissions = [VENUE_VIEW]
        if role in {"manage", "export"}:
            permissions.append(VENUE_MANAGE)
        if role == "export":
            permissions.append(VENUE_EXPORT)
        return {"id": 1, "permissions": permissions}

    audits = []

    async def audit(user, action, **kwargs):
        audits.append((action, kwargs.get("target_name"), kwargs.get("detail")))

    monkeypatch.setattr(qr, "record_admin_audit", audit)
    monkeypatch.setattr(qr.settings, "APP_ENVIRONMENT", "production")
    monkeypatch.setattr(qr.settings, "PUBLIC_WEB_BASE_URL", "https://forms.example.test")
    monkeypatch.setattr(qr, "_rate", {})
    app = FastAPI()
    app.add_middleware(ClientCompatibilityMiddleware)
    app.include_router(qr.router)
    app.include_router(qr.admin_router)
    app.dependency_overrides[qr.form_db] = form_db
    app.dependency_overrides[get_current_user] = user
    with TestClient(app, headers={"X-Binhu-Client-Platform": "web", "X-Binhu-Client-Version": "0.32.9"}) as client:
        yield client, conn, audits
    conn.close()


ADMIN = {"test-role": "manage"}
VIEWER = {"test-role": "view"}
BASE = "/api/custom-qr-forms"
PUBLIC = "/api/public/custom-form"


def test_versioned_form_lifecycle_permissions_and_privacy(setup):
    client, conn, audits = setup
    draft = {"title": "合成活动", "fields": [{"id": "team", "label": "组别", "type": "single", "options": ["甲", "乙"], "required": True}]}
    assert client.get(BASE).status_code == 401
    assert client.post(BASE, json=draft, headers=VIEWER).status_code == 403
    created = client.post(BASE, json=draft, headers=ADMIN)
    assert created.status_code == 201
    form = f"{BASE}/{created.json()['id']}"
    assert client.get(f"{form}/qrcode", headers=VIEWER).status_code == 404
    assert client.post(f"{form}/publish", json={"revision": 1}, headers=ADMIN).json()["published_version"] == 1
    qr_response = client.get(f"{form}/qrcode", headers=VIEWER)
    qr_url = urlsplit(qr_response.json()["url"])
    assert qr_url.path == PUBLIC and qr_url.query == "" and len(qr_url.fragment) == 43
    image = client.get(f"{form}/qrcode?format=png", headers=VIEWER)
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert image.headers["cache-control"] == "no-store"
    assert qr_url.fragment not in str(conn.execute("SELECT token_hmac,encrypted_token FROM _custom_qr_forms").fetchone())
    token = {"token": qr_url.fragment}
    assert client.post(f"{PUBLIC}/schema", json={"token": "A" * 43}).status_code == 404
    schema = client.post(f"{PUBLIC}/schema", json=token)
    assert schema.status_code == 200 and schema.json()["version"] == 1
    submission = {**token, "version": 1, "answers": {}, "submission_key": "1" * 32}
    assert client.post(f"{PUBLIC}/submit", json=submission).json()["detail"]["fields"] == {"team": "required"}
    forged = client.post(f"{PUBLIC}/submit", json={**submission, "answers": {"team": "synthetic-plaintext-leak"}})
    assert forged.status_code == 422 and "synthetic-plaintext-leak" not in forged.text
    submission["answers"] = {"team": "乙"}
    for _ in range(2):
        assert client.post(f"{PUBLIC}/submit", json=submission).json() == {"accepted": True}
    conflict = client.post(f"{PUBLIC}/submit", json={**submission, "answers": {"team": "甲"}})
    assert conflict.status_code == 409 and conflict.json()["detail"] == "submission_already_received"
    encrypted = conn.execute("SELECT encrypted_answers FROM _custom_qr_form_submissions").fetchall()
    assert len(encrypted) == 1 and "乙" not in encrypted[0][0]
    updated = {"title": "合成活动新版", "fields": [{"id": "count", "label": "人数", "type": "number"}]}
    assert client.put(form, json={"revision": 2, "draft": updated}, headers=ADMIN).status_code == 200
    assert client.post(f"{PUBLIC}/schema", json=token).json()["schema"]["title"] == "合成活动"
    assert client.post(f"{form}/publish", json={"revision": 2}, headers=ADMIN).status_code == 409
    assert client.post(f"{form}/publish", json={"revision": 3}, headers=ADMIN).json()["published_version"] == 2
    assert client.get(f"{form}/qrcode", headers=VIEWER).json()["url"] == qr_response.json()["url"]
    assert client.post(f"{PUBLIC}/submit", json={**submission, "submission_key": "2" * 32}).status_code == 409
    assert client.get(f"{form}/submissions", headers=VIEWER).status_code == 403
    assert client.get(f"{form}/submissions/1").status_code == 401
    assert client.get(f"{form}/submissions/1", headers=VIEWER).status_code == 403
    assert client.get(f"{BASE}/99/submissions/1", headers=ADMIN).status_code == 404
    detail = client.get(f"{form}/submissions/1", headers=ADMIN).json()
    assert detail["schema"]["fields"][0]["label"] == "组别" and detail["answers"] == {"team": "乙"}
    assert client.post(f"{form}/disable", json={"revision": 4}, headers=ADMIN).status_code == 200
    assert client.post(f"{PUBLIC}/schema", json=token).status_code == 404
    assert client.post(f"{PUBLIC}/submit", json=submission).status_code == 404
    assert client.get(f"{form}/submissions", headers=ADMIN).json()["total"] == 1
    assert "乙" not in str(audits) and qr_url.fragment not in str(audits)


def test_public_routes_and_environment_isolation(setup, monkeypatch):
    client, _, _ = setup
    monkeypatch.setattr(qr.settings, "APP_ENVIRONMENT", "staging")
    assert urlsplit(qr._public_url("test")).path == f"/staging{PUBLIC}"
    monkeypatch.setattr(qr.settings, "PUBLIC_WEB_BASE_URL", "https://forms.example.test/dev")
    with pytest.raises(HTTPException) as exc:
        qr._public_url("test")
    assert exc.value.status_code == 503
    monkeypatch.setattr(qr.settings, "PUBLIC_WEB_BASE_URL", "https://forms.example.test/staging")
    assert urlsplit(qr._public_url("test")).path == f"/staging{PUBLIC}"
    assert not should_check_write_version("POST", f"{PUBLIC}/schema")
    assert not should_check_write_version("POST", f"{PUBLIC}/submit")
    assert should_check_write_version("POST", BASE)
    landing = client.get(PUBLIC)
    assert landing.status_code == 200 and "frame-ancestors 'none'" in landing.headers["content-security-policy"]
    assert client.get(f"{PUBLIC}/form.js").status_code == 200
    assert client.post(f"{PUBLIC}/submit", content=b"x", headers={"content-type": "application/json"}).status_code == 422
    assert client.post(f"{PUBLIC}/schema", content=b"!" * (qr._MAX_BODY + 1), headers={"content-type": "application/json"}).status_code == 413


def test_number_date_and_multiple_choice_validate_without_coercion():
    schema = FormSchema.model_validate({"title": "合成", "fields": [
        {"id": "date", "label": "日期", "type": "date"},
        {"id": "count", "label": "数量", "type": "number"},
        {"id": "items", "label": "类别", "type": "multiple", "options": ["甲", "乙"]},
    ]})
    assert validate_answers(schema, {"date": "2026-02-29", "count": "1e9", "items": ["甲", "甲"]}) == ({}, {"date": "invalid", "count": "invalid", "items": "invalid"})
    assert validate_answers(schema, {"date": "2028-02-29", "count": "-1.25", "items": ["乙", "甲"]}) == ({"date": "2028-02-29", "count": "-1.25", "items": ["甲", "乙"]}, {})
    assert validate_answers(schema, {"extra": "private"}) == ({}, {"_form": "unknown_field"})


def test_cascade_rules_photos_history_and_private_export(setup):
    client, conn, _ = setup
    draft = {"title": "合成验收", "theme": "green", "completion_message": "已收到照片", "fields": [
        {"id": "kind", "label": "是否拍照", "type": "single", "options": ["是", "否"], "required": True},
        {"id": "address", "label": "位置", "type": "cascade", "groups": [{"label": "演示小区", "options": ["演示房号"]}], "required": True},
        {"id": "door", "label": "门牌照片", "type": "photo", "required": True, "show_when": {"field_id": "kind", "equals": "是"}},
    ]}
    saved = client.post(BASE, json=draft, headers=ADMIN).json()
    url = f"{BASE}/{saved['id']}"
    assert client.post(f"{url}/publish", json={"revision": 1}, headers=ADMIN).status_code == 200
    token = urlsplit(client.get(f"{url}/qrcode", headers=VIEWER).json()["url"]).fragment
    assert client.post(f"{PUBLIC}/schema", json={"token": token}).json()["schema"]["theme"] == "green"
    payload = {"token": token, "version": 1, "submission_key": "a" * 32,
               "answers": {"kind": "是", "address": ["演示小区", "演示房号"]}}
    png = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(png, "PNG")
    photo = png.getvalue()

    def send(values, content):
        return client.post(f"{PUBLIC}/submit", data={"payload": json.dumps(values)},
                           files={"photo:door": ("test.png", content, "image/png")})

    assert client.post(f"{PUBLIC}/submit", json=payload).json()["detail"]["fields"] == {"door": "required"}
    assert send(payload, b"not an image").json()["detail"]["fields"] == {"door": "invalid_photo"}
    assert send(payload, photo + bytes(qr.MAX_PHOTO_BYTES)).json()["detail"]["fields"] == {"door": "invalid_photo"}
    assert send({**payload, "answers": {**payload["answers"], "address": ["演示小区", "不存在"]}}, photo).json()["detail"]["fields"] == {"address": "invalid"}
    assert send(payload, photo).json() == {"accepted": True}
    assert send(payload, photo).json() == {"accepted": True}
    assert send(payload, photo + b"different").status_code == 409
    hidden = {**payload, "submission_key": "b" * 32, "answers": {**payload["answers"], "kind": "否"}}
    assert send(hidden, b"ignored hidden upload").status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM _custom_qr_submission_photos").fetchone() == (1,)
    assert conn.execute("SELECT encrypted_content FROM _custom_qr_submission_photos").fetchone()[0] != photo
    assert client.put(url, json={"revision": 2, "draft": {"title": "新版", "fields": [draft["fields"][0]]}}, headers=ADMIN).status_code == 200
    assert client.post(f"{url}/publish", json={"revision": 3}, headers=ADMIN).status_code == 200
    assert urlsplit(client.get(f"{url}/qrcode", headers=VIEWER).json()["url"]).fragment == token
    records = client.get(f"{url}/submissions", headers=ADMIN).json()["data"]
    item = f"{url}/submissions/{records[-1]['id']}"
    detail = client.get(item, headers=ADMIN).json()
    assert detail["version"] == 1 and detail["schema"]["title"] == draft["title"]
    assert detail["photos"] == ["door"] and "door" not in detail["answers"]
    assert client.get(f"{item}/photos/door", headers=VIEWER).status_code == 403
    assert client.get(f"{item}/photos/door", headers=ADMIN).content == photo
    assert client.get(f"{item}/export", headers=ADMIN).status_code == 403
    exported = client.get(f"{item}/export", headers={"test-role": "export"})
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert archive.read("photos/door.png") == photo
        assert json.loads(archive.read("submission.json"))["version"] == 1


def test_one_list_keeps_legacy_and_collection_and_workflow_distinct(setup):
    client, conn, _ = setup
    conn.execute("INSERT INTO _venue_codes VALUES (1,'旧场所','active'),(2,'移除','deleted')")
    conn.execute("INSERT INTO _workflow_qr_codes VALUES (1,'办事入口',1,7,?)", ("1" * 32,))
    assert client.post(BASE, json={"title": "收集"}, headers=ADMIN).status_code == 201
    listing = client.get(BASE, params={"unified": True}, headers=VIEWER).json()
    assert listing["total"] == 3
    assert {(row["destination"], row["id"]) for row in listing["data"]} == {("collection", 1), ("legacy_venue", 1), ("workflow", 1)}
    assert client.get(f"{BASE}/workflow/1/qrcode", headers=VIEWER).json()["url"].endswith(f"/workflow/scan?qr={'1' * 32}")
    assert client.put(f"{BASE}/workflow/1/enabled?enabled=false", headers=ADMIN).status_code == 200
    assert client.get(f"{BASE}/workflow/1/qrcode", headers=VIEWER).status_code == 404
