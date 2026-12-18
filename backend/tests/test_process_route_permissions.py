import os
from datetime import datetime

import pytest

os.environ.setdefault("MYSQL_PASSWORD", "test-password")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key")

from routers.processes import router


def test_process_starters_can_read_the_definition_needed_by_the_start_form():
    route = next(
        item for item in router.routes
        if item.path == "/api/processes/definitions/{process_definition_id}"
        and "GET" in item.methods
    )
    user_dependency = next(
        dependency.call for dependency in route.dependant.dependencies
        if dependency.name == "user"
    )

    assert user_dependency.__name__ == "require_process_definition_access"


@pytest.mark.asyncio
async def test_definition_read_allows_starters_and_process_config_admins_only():
    from fastapi import HTTPException

    from routers.processes import require_process_definition_access

    assert await require_process_definition_access(
        user={"permissions": ["workflow.ticket.create"]}
    )
    assert await require_process_definition_access(
        user={"permissions": ["workflow.config.manage"]}
    )
    with pytest.raises(HTTPException) as error:
        await require_process_definition_access(user={"permissions": []})
    assert error.value.status_code == 403


def test_starting_a_process_still_requires_create_permission():
    route = next(
        item for item in router.routes
        if item.path == "/api/processes/instances" and "POST" in item.methods
    )
    user_dependency = next(
        dependency.call for dependency in route.dependant.dependencies
        if dependency.name == "user"
    )

    assert user_dependency.__name__ == "require_workflow_ticket_create"


def test_process_start_form_only_selects_the_current_published_version():
    import inspect

    from routers.processes import get_process_definition

    source = inspect.getsource(get_process_definition)
    assert "if not is_config_admin and (not row[7] or not row[8])" in source
    assert "WHERE id=%s AND process_definition_id=%s AND status='published'" in source
    assert "form_version.status='published'" in source


class _FakeCursor:
    def __init__(self):
        self.statements = []
        self.fetches = [
            (7, "sample", "Sample", "", 3, "workflow", 24, 1, 12,
             '{"fields":[{"key":"reason","type":"textarea"}]}', 45, 1),
            (12, 1, "[]", "published", 5, datetime(2026, 1, 1), datetime(2026, 1, 1)),
        ]

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, statement, params):
        self.statements.append((statement, params))

    async def fetchone(self):
        return self.fetches.pop(0)

    async def fetchall(self):
        return [
            (12, 1, "[]", "published", 5, datetime(2026, 1, 1), datetime(2026, 1, 1)),
            (11, 0, "[]", "draft", 5, None, datetime(2025, 12, 1)),
        ]


class _FakeConnection:
    def __init__(self):
        self.fake_cursor = _FakeCursor()

    def cursor(self):
        return self.fake_cursor


@pytest.mark.asyncio
async def test_start_form_receives_current_published_schema_and_version():
    from routers.processes import get_process_definition

    conn = _FakeConnection()
    result = await get_process_definition(7, conn=conn, user={"id": 5})

    assert result["current_version_id"] == 12
    assert result["form_version_id"] == 45
    assert result["form_schema"] == {"fields": [{"key": "reason", "type": "textarea"}]}
    assert result["versions"][0]["id"] == 12
    assert len(conn.fake_cursor.statements) == 2


@pytest.mark.asyncio
async def test_process_config_admin_keeps_access_to_all_versions():
    from routers.processes import get_process_definition

    conn = _FakeConnection()
    result = await get_process_definition(
        7, conn=conn, user={"id": 5, "permissions": ["workflow.config.manage"]}
    )

    assert [item["id"] for item in result["versions"]] == [12, 11]
    assert "ORDER BY version_no DESC" in conn.fake_cursor.statements[1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("current,form", [(13, 45), (12, 46)])
async def test_scan_rejects_a_changed_process_or_form_before_starting(current, form):
    from fastapi import HTTPException
    from routers.processes import ProcessStartPayload, _check_scanned_version

    cursor = _FakeCursor()
    cursor.fetches = [(current, form, 3)]
    payload = ProcessStartPayload(process_version_id=12, form_version_id=45, title="Synthetic")
    with pytest.raises(HTTPException) as failure:
        await _check_scanned_version(cursor, 7, payload)
    assert failure.value.status_code == 409
    assert failure.value.detail == "process_version_changed"


def test_drinking_pdf_keeps_archived_data_and_actual_approval_separate():
    from fastapi import HTTPException
    from routers.processes import _drinking_pdf_html

    instance = {"process_code": "drinking_report", "status": "running", "instance_no": "SYN-1",
                "submitted_at": "2026-01-01", "completed_at": "2026-01-02",
                "form_schema": {"fields": [{"key": "reporter_name", "label": "归档姓名"}]},
                "form_data": {"reporter_name": "<img src=evil>"}, "tasks": []}
    with pytest.raises(HTTPException) as pending:
        _drinking_pdf_html(instance)
    assert pending.value.status_code == 409
    instance["status"] = "completed"
    with pytest.raises(HTTPException) as unproved:
        _drinking_pdf_html(instance)
    assert unproved.value.status_code == 409
    instance["tasks"] = [{"decision": "approve", "status": "completed", "decided_by": 31,
                          "decided_at": "2026-01-02", "node_name": "合成审批"}]
    body = _drinking_pdf_html(instance)
    assert "归档姓名" in body and "&lt;img src=evil&gt;" in body and "<img" not in body
    assert "系统审批记录" in body and "合成审批" in body and "<td>31</td>" in body
    assert "签名" not in body


def test_scanned_workflow_requires_module_and_create_permission_and_resolves_only_current():
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.testclient import TestClient
    from deps import get_current_user, require_module
    from routers.custom_qr_forms import form_db
    from routers.workflow import get_workflow_db

    @asynccontextmanager
    async def registry_cursor():
        cursor = _FakeCursor()
        cursor.fetches = [(7,)] if enabled else [None]
        yield cursor

    enabled = True
    scans = []

    async def workflow_db():
        connection = _FakeConnection()
        scans.append(connection.fake_cursor)
        yield connection

    async def actor(request: Request):
        role = request.headers.get("test-role")
        if not role:
            raise HTTPException(401, "login required")
        return {"id": 5, "role": "member", "available_modules": [] if role == "wrong_unit" else ["workflow"],
                "permissions": ["workflow.ticket.view"] if role == "viewer" else ["workflow.ticket.create"]}

    app = FastAPI()
    app.include_router(router, dependencies=[Depends(require_module("workflow"))])
    app.dependency_overrides.update({get_current_user: actor, get_workflow_db: workflow_db,
                                     form_db: lambda: SimpleNamespace(cursor=registry_cursor)})
    with TestClient(app) as client:
        url = f"/api/processes/qr/{'a' * 32}"
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"test-role": "wrong_unit"}).status_code == 403
        assert client.get(url, headers={"test-role": "viewer"}).status_code == 403
        result = client.get(url, headers={"test-role": "starter"})
        assert result.status_code == 200
        assert [(item["id"], item["status"]) for item in result.json()["versions"]] == [(12, "published")]
        assert len(scans) == 1 and all(query.startswith("SELECT") for query, _ in scans[0].statements)
        enabled = False
        assert client.get(url, headers={"test-role": "starter"}).status_code == 404
        assert client.get("/api/processes/qr/invalid", headers={"test-role": "starter"}).status_code == 404
