"""PR-B1 独立流程中心 API。

本轮只提供后端定义、发布和运行时接口；表单渲染、流程配置页面与待办页面属于 B2。
"""

from __future__ import annotations

import html
import json

from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from deps import get_current_user, has_permission
from routers.workflow import get_workflow_db
from routers.custom_qr_forms import form_db, workflow_code_destination
from services.permissions import (
    WORKFLOW_CONFIG_MANAGE,
    WORKFLOW_TICKET_CREATE,
    WORKFLOW_TICKET_HANDLE,
    WORKFLOW_TICKET_MANAGE,
    WORKFLOW_TICKET_VIEW,
)
from deps import require_permission
from services.process_engine import ProcessEngine, ProcessValidationError, validate_nodes


router = APIRouter(prefix="/api/processes", tags=["流程引擎"])


async def require_process_definition_access(user: dict = Depends(get_current_user)) -> dict:
    if not any(
        has_permission(user, permission)
        for permission in (WORKFLOW_TICKET_CREATE, WORKFLOW_CONFIG_MANAGE)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="当前权限组不能读取流程定义",
        )
    return user


class ProcessDefinitionPayload(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=80)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    form_definition_id: int | None = Field(default=None, gt=0)
    module_id: str = Field(default="", max_length=80)
    default_due_hours: int | None = Field(default=None, ge=1, le=8760)


class FormDefinitionPayload(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=80)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)


class FormVersionPayload(BaseModel):
    form_schema: dict[str, Any]
    publish: bool = True


class ProcessVersionPayload(BaseModel):
    nodes: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    publish: bool = True


class FormDefinitionUpdatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)


class ProcessDefinitionUpdatePayload(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    form_definition_id: int | None = Field(default=None, gt=0)
    module_id: str = Field(default="", max_length=80)
    default_due_hours: int | None = Field(default=None, ge=1, le=8760)


class ProcessStartPayload(BaseModel):
    process_version_id: int = Field(gt=0)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    form_data: dict[str, Any] = Field(default_factory=dict)
    form_version_id: int | None = Field(default=None, gt=0)


class ProcessDecisionPayload(BaseModel):
    decision: str = Field(pattern=r"^(approve|complete|reject|return)$")
    note: str = Field(default="", max_length=2000)


class ProcessResubmitPayload(BaseModel):
    form_data: dict[str, Any] = Field(default_factory=dict)


class ProcessAdminInterventionPayload(BaseModel):
    assignee_user_id: int | None = Field(default=None, gt=0)
    terminate: bool = False
    note: str = Field(default="", max_length=2000)


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, ProcessValidationError):
        return HTTPException(422, str(exc))
    return HTTPException(500, "流程处理失败")


@router.post("/forms")
async def create_form_definition(payload: FormDefinitionPayload,
                                conn=Depends(get_workflow_db),
                                user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            form_id = await ProcessEngine(cur).create_form(
                code=payload.code, name=payload.name, description=payload.description,
                created_by=int(user["id"]),
            )
        await conn.commit()
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "表单定义保存失败") from exc
    return {"id": form_id, "code": payload.code}


@router.post("/forms/{form_definition_id}/versions")
async def publish_form_version(form_definition_id: int, payload: FormVersionPayload,
                               conn=Depends(get_workflow_db),
                               user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            version_id = await ProcessEngine(cur).publish_form(
                form_definition_id, payload.form_schema, int(user["id"]), publish=payload.publish,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "表单版本发布失败") from exc
    return {"id": version_id, "form_definition_id": form_definition_id,
            "status": "published" if payload.publish else "draft"}


@router.get("/forms")
async def list_form_definitions(conn=Depends(get_workflow_db),
                                user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    del user
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id,code,name,description,current_version_id,enabled,created_at,updated_at "
            "FROM form_definitions ORDER BY id"
        )
        rows = await cur.fetchall()
    return {"data": [
        {"id": int(row[0]), "code": row[1], "name": row[2], "description": row[3],
         "current_version_id": row[4], "enabled": bool(row[5]),
         "created_at": row[6], "updated_at": row[7]}
        for row in rows
    ]}


@router.get("/forms/{form_definition_id}")
async def get_form_definition(form_definition_id: int, conn=Depends(get_workflow_db),
                              user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    del user
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id,code,name,description,current_version_id,enabled FROM form_definitions WHERE id=%s",
            (form_definition_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "表单定义不存在")
        await cur.execute(
            "SELECT id,version_no,schema_json,status,published_by,published_at,created_at "
            "FROM form_versions WHERE form_definition_id=%s ORDER BY version_no DESC",
            (form_definition_id,),
        )
        versions = await cur.fetchall()
    return {
        "id": int(row[0]), "code": row[1], "name": row[2], "description": row[3],
        "current_version_id": row[4], "enabled": bool(row[5]),
        "versions": [{"id": int(item[0]), "version_no": item[1],
                       "schema": json.loads(item[2]) if isinstance(item[2], str) else item[2],
                       "status": item[3], "published_by": item[4],
                       "published_at": item[5], "created_at": item[6]} for item in versions],
    }


@router.put("/forms/{form_definition_id}")
async def update_form_definition(form_definition_id: int, payload: FormDefinitionUpdatePayload,
                                 conn=Depends(get_workflow_db),
                                 user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            await cur.execute("SELECT id FROM form_definitions WHERE id=%s FOR UPDATE", (form_definition_id,))
            if not await cur.fetchone():
                raise ProcessValidationError("表单定义不存在")
            await cur.execute(
                "UPDATE form_definitions SET name=%s,description=%s,updated_by=%s WHERE id=%s",
                (payload.name, payload.description, int(user["id"]), form_definition_id),
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "表单定义保存失败") from exc
    return {"id": form_definition_id, "updated": True}


@router.post("/forms/{form_definition_id}/disable")
async def disable_form_definition(form_definition_id: int, conn=Depends(get_workflow_db),
                                  user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            await cur.execute("UPDATE form_definitions SET enabled=0,updated_by=%s WHERE id=%s", (int(user["id"]), form_definition_id))
        await conn.commit()
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "表单停用失败") from exc
    return {"id": form_definition_id, "enabled": False}


@router.get("/definitions")
async def list_process_definitions(conn=Depends(get_workflow_db),
                                  user: dict = Depends(require_permission(WORKFLOW_TICKET_VIEW))):
    del user
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id,code,name,description,form_definition_id,module_id,default_due_hours,enabled,current_version_id "
            "FROM process_definitions ORDER BY id"
        )
        rows = await cur.fetchall()
    return {"data": [
        {"id": int(row[0]), "code": row[1], "name": row[2], "description": row[3],
         "form_definition_id": row[4], "module_id": row[5], "default_due_hours": row[6],
         "enabled": bool(row[7]), "current_version_id": row[8]}
        for row in rows
    ]}


@router.post("/definitions")
async def create_process_definition(payload: ProcessDefinitionPayload,
                                    conn=Depends(get_workflow_db),
                                    user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            engine = ProcessEngine(cur)
            process_id = await engine.create_process(
                code=payload.code, name=payload.name, description=payload.description,
                form_definition_id=payload.form_definition_id, module_id=payload.module_id,
                default_due_hours=payload.default_due_hours, created_by=int(user["id"]),
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程标识已存在或流程定义保存失败") from exc
    return {"id": process_id, "code": payload.code}


@router.post("/definitions/{process_definition_id}/versions")
async def publish_process_version(process_definition_id: int, payload: ProcessVersionPayload,
                                  conn=Depends(get_workflow_db),
                                  user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        validate_nodes(payload.nodes)
        async with conn.cursor() as cur:
            version_id = await ProcessEngine(cur).publish_process(
                process_definition_id, payload.nodes, int(user["id"]), publish=payload.publish,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程版本发布失败") from exc
    return {"id": version_id, "process_definition_id": process_definition_id,
            "status": "published" if payload.publish else "draft"}


@router.get("/definitions/{process_definition_id}")
async def get_process_definition(process_definition_id: int, conn=Depends(get_workflow_db),
                                 user: dict = Depends(require_process_definition_access)):
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT process.id,process.code,process.name,process.description,process.form_definition_id,"
            "process.module_id,process.default_due_hours,process.enabled,process.current_version_id,"
            "form_version.schema_json,form_version.id,form_definition.enabled FROM process_definitions process "
            "LEFT JOIN form_definitions form_definition ON form_definition.id=process.form_definition_id "
            "LEFT JOIN form_versions form_version ON form_version.id=form_definition.current_version_id "
            "AND form_version.form_definition_id=form_definition.id AND form_version.status='published' "
            "WHERE process.id=%s", (process_definition_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "流程定义不存在")
        is_config_admin = has_permission(user, WORKFLOW_CONFIG_MANAGE)
        if not is_config_admin and (not row[7] or not row[8]):
            raise HTTPException(404, "流程当前不可发起")
        if is_config_admin:
            await cur.execute(
                "SELECT id,version_no,nodes_json,status,published_by,published_at,created_at "
                "FROM process_versions WHERE process_definition_id=%s ORDER BY version_no DESC",
                (process_definition_id,),
            )
            versions = await cur.fetchall()
        else:
            await cur.execute(
                "SELECT id,version_no,nodes_json,status,published_by,published_at,created_at "
                "FROM process_versions WHERE id=%s AND process_definition_id=%s AND status='published'",
                (row[8], process_definition_id),
            )
            current_version = await cur.fetchone()
            versions = [current_version] if current_version else []
        if not versions and not is_config_admin:
            raise HTTPException(404, "流程当前版本不可用")
    return {
        "id": int(row[0]), "code": row[1], "name": row[2], "description": row[3],
        "form_definition_id": row[4], "module_id": row[5], "default_due_hours": row[6],
        "enabled": bool(row[7]), "current_version_id": row[8],
        "form_schema": json.loads(row[9]) if isinstance(row[9], str) else row[9],
        "form_version_id": row[10], "form_enabled": bool(row[11]),
        "versions": [{"id": int(version[0]), "version_no": version[1],
                       "nodes": json.loads(version[2]) if isinstance(version[2], str) else version[2],
                       "status": version[3], "published_by": version[4],
                       "published_at": version[5], "created_at": version[6]} for version in versions],
    }


@router.put("/definitions/{process_definition_id}")
async def update_process_definition(process_definition_id: int, payload: ProcessDefinitionUpdatePayload,
                                    conn=Depends(get_workflow_db),
                                    user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            await cur.execute("SELECT id FROM process_definitions WHERE id=%s FOR UPDATE", (process_definition_id,))
            if not await cur.fetchone():
                raise ProcessValidationError("流程定义不存在")
            await cur.execute(
                "UPDATE process_definitions SET name=%s,description=%s,form_definition_id=%s,module_id=%s,"
                "default_due_hours=%s,updated_by=%s WHERE id=%s",
                (payload.name, payload.description, payload.form_definition_id, payload.module_id,
                 payload.default_due_hours, int(user["id"]), process_definition_id),
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程定义保存失败") from exc
    return {"id": process_definition_id, "updated": True}


@router.post("/definitions/{process_definition_id}/disable")
async def disable_process_definition(process_definition_id: int, conn=Depends(get_workflow_db),
                                     user: dict = Depends(require_permission(WORKFLOW_CONFIG_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            await cur.execute("UPDATE process_definitions SET enabled=0,updated_by=%s WHERE id=%s", (int(user["id"]), process_definition_id))
        await conn.commit()
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程停用失败") from exc
    return {"id": process_definition_id, "enabled": False}


@router.get("/versions/{process_version_id}/defaults")
async def get_process_form_defaults(process_version_id: int,
                                    conn=Depends(get_workflow_db),
                                    user: dict = Depends(require_permission(WORKFLOW_TICKET_CREATE))):
    async with conn.cursor() as cur:
        defaults = await ProcessEngine(cur).default_form_data(process_version_id, int(user["id"]))
    return {"process_version_id": process_version_id, "form_data": defaults}


@router.get("/qr/{token}")
async def get_scanned_process(token: str, user: dict = Depends(require_permission(WORKFLOW_TICKET_CREATE)),
                              conn=Depends(get_workflow_db), registry=Depends(form_db)):
    result = await get_process_definition(await workflow_code_destination(registry, token), conn, user)
    current = next((v for v in result["versions"] if v["id"] == result["current_version_id"] and v["status"] == "published"), None)
    if not result["enabled"] or not current or (result["form_definition_id"] and (not result["form_enabled"] or not result["form_schema"])):
        raise HTTPException(404, "流程当前不可发起")
    result["versions"] = [current]
    return result


async def _check_scanned_version(cur, definition_id, payload):
    await cur.execute("""
        SELECT p.current_version_id,fv.id,p.form_definition_id
        FROM process_definitions p JOIN process_versions v ON v.id=p.current_version_id AND v.process_definition_id=p.id
        LEFT JOIN form_definitions f ON f.id=p.form_definition_id AND f.enabled=1
        LEFT JOIN form_versions fv ON fv.id=f.current_version_id AND fv.form_definition_id=f.id AND fv.status='published'
        WHERE p.id=%s AND p.enabled=1 AND v.status='published' FOR UPDATE
    """, (definition_id,))
    row = await cur.fetchone()
    if not row or not row[0] or (row[2] and not row[1]):
        raise HTTPException(404, "流程当前不可发起")
    if row[0] != payload.process_version_id or row[1] != payload.form_version_id:
        raise HTTPException(409, "process_version_changed")


@router.post("/instances")
async def start_process(payload: ProcessStartPayload, conn=Depends(get_workflow_db),
                        user: dict = Depends(require_permission(WORKFLOW_TICKET_CREATE))):
    return await _start_process(payload, conn, user)


@router.post("/qr/{token}/instances")
async def start_scanned_process(token: str, payload: ProcessStartPayload,
                                user: dict = Depends(require_permission(WORKFLOW_TICKET_CREATE)),
                                conn=Depends(get_workflow_db), registry=Depends(form_db)):
    definition_id = await workflow_code_destination(registry, token)
    return await _start_process(payload, conn, user, definition_id)


async def _start_process(payload, conn, user, definition_id=None):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            if definition_id is not None:
                await _check_scanned_version(cur, definition_id, payload)
            result = await ProcessEngine(cur).start(
                process_version_id=payload.process_version_id, requester_user_id=int(user["id"]),
                title=payload.title, description=payload.description, form_data=payload.form_data,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except HTTPException:
        await conn.rollback()
        raise
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程实例创建失败") from exc
    return result


def _json_value(value: Any, default: Any):
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, type(default)) else default
        except (TypeError, ValueError):
            return default
    return default


def _task_summary(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": int(row[0]), "instance_id": int(row[1]), "node_key": row[2], "node_name": row[3],
        "task_order": int(row[4]), "status": row[5], "assignees": _json_value(row[6], []),
        "primary_assignee_user_id": row[7], "escalation_stage": int(row[8] or 0),
        "due_at": row[9], "decision": row[10], "decision_note": row[11],
        "decided_by": row[12], "decided_at": row[13], "instance_no": row[14],
        "title": row[15], "requester_user_id": row[16], "instance_status": row[17],
        "current_node_key": row[18], "process_name": row[19],
    }


@router.get("/tasks")
async def list_process_tasks(scope: str = Query("mine", pattern="^(mine|all)$"),
                             status: str | None = Query(default="pending"),
                             page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                             conn=Depends(get_workflow_db),
                             user: dict = Depends(require_permission(WORKFLOW_TICKET_VIEW))):
    if scope == "all" and user.get("role") not in {"admin", "super_admin"}:
        raise HTTPException(403, "仅管理员可以查看全部流程待办")
    where = ["1=1"]; params: list[Any] = []
    if scope == "mine":
        where.append("JSON_CONTAINS(task.assignees, %s)"); params.append(json.dumps(int(user["id"])))
    if status:
        where.append("task.status=%s"); params.append(status)
    offset = (page - 1) * page_size
    params.extend([page_size, offset])
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT task.id,task.instance_id,task.node_key,task.node_name,task.task_order,task.status,"
            "task.assignees,task.primary_assignee_user_id,task.escalation_stage,task.due_at,task.decision,"
            "task.decision_note,task.decided_by,task.decided_at,instance.instance_no,instance.title,"
            "instance.requester_user_id,instance.status,instance.current_node_key,definition.name "
            "FROM process_tasks task JOIN process_instances instance ON instance.id=task.instance_id "
            "JOIN process_definitions definition ON definition.id=instance.process_definition_id "
            f"WHERE {' AND '.join(where)} ORDER BY task.due_at IS NULL,task.due_at,task.id "
            "LIMIT %s OFFSET %s", tuple(params),
        )
        rows = await cur.fetchall()
        await cur.execute(
            "SELECT COUNT(*) FROM process_tasks task JOIN process_instances instance ON instance.id=task.instance_id "
            f"WHERE {' AND '.join(where)}", tuple(params[:-2]),
        )
        total = int((await cur.fetchone())[0])
    return {"data": [_task_summary(row) for row in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/instances")
async def list_process_instances(scope: str = Query("mine", pattern="^(mine|all)$"),
                                 status: str | None = Query(default=None),
                                 page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                                 conn=Depends(get_workflow_db),
                                 user: dict = Depends(require_permission(WORKFLOW_TICKET_VIEW))):
    if scope == "all" and user.get("role") not in {"admin", "super_admin"}:
        raise HTTPException(403, "仅管理员可以查看全部流程实例")
    where = ["1=1"]; params: list[Any] = []
    if scope == "mine": where.append("instance.requester_user_id=%s"); params.append(int(user["id"]))
    if status: where.append("instance.status=%s"); params.append(status)
    offset = (page - 1) * page_size; page_params = [*params, page_size, offset]
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT instance.id,instance.instance_no,instance.process_definition_id,instance.process_version_id,"
            "instance.title,instance.description,instance.requester_user_id,instance.status,instance.current_node_key,"
            "instance.form_data,instance.submitted_at,instance.completed_at,definition.name,definition.code "
            "FROM process_instances instance JOIN process_definitions definition ON definition.id=instance.process_definition_id "
            f"WHERE {' AND '.join(where)} ORDER BY instance.created_at DESC LIMIT %s OFFSET %s", tuple(page_params),
        )
        rows = await cur.fetchall()
        await cur.execute(
            "SELECT COUNT(*) FROM process_instances instance "
            f"WHERE {' AND '.join(where)}", tuple(params),
        )
        total = int((await cur.fetchone())[0])
    return {"data": [{"id": int(row[0]), "instance_no": row[1], "process_definition_id": row[2],
                      "process_version_id": row[3], "title": row[4], "description": row[5],
                      "requester_user_id": row[6], "status": row[7], "current_node_key": row[8],
                      "form_data": _json_value(row[9], {}), "submitted_at": row[10],
                      "completed_at": row[11], "process_name": row[12]} for row in rows],
            "total": total, "page": page, "page_size": page_size}


@router.get("/instances/{instance_id}")
async def get_process_instance(instance_id: int, conn=Depends(get_workflow_db),
                               user: dict = Depends(require_permission(WORKFLOW_TICKET_VIEW))):
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT instance.id,instance.instance_no,instance.process_definition_id,instance.process_version_id,"
            "instance.title,instance.description,instance.requester_user_id,instance.status,instance.current_node_key,"
            "instance.form_data,instance.submitted_at,instance.completed_at,definition.name,definition.code "
            "FROM process_instances instance JOIN process_definitions definition ON definition.id=instance.process_definition_id "
            "WHERE instance.id=%s", (instance_id,),
        )
        instance = await cur.fetchone()
        if not instance: raise HTTPException(404, "流程实例不存在")
        if user.get("role") not in {"admin", "super_admin"} and int(instance[6]) != int(user["id"]):
            await cur.execute("SELECT 1 FROM process_tasks WHERE instance_id=%s AND JSON_CONTAINS(assignees,%s) LIMIT 1", (instance_id, json.dumps(int(user["id"]))))
            if not await cur.fetchone(): raise HTTPException(403, "无权查看该流程实例")
        await cur.execute(
            "SELECT task.id,task.instance_id,task.node_key,task.node_name,task.task_order,task.status,"
            "task.assignees,task.primary_assignee_user_id,task.escalation_stage,task.due_at,task.decision,"
            "task.decision_note,task.decided_by,task.decided_at,instance.instance_no,instance.title,"
            "instance.requester_user_id,instance.status,instance.current_node_key,definition.name FROM process_tasks task "
            "JOIN process_instances instance ON instance.id=task.instance_id JOIN process_definitions definition "
            "ON definition.id=instance.process_definition_id WHERE task.instance_id=%s ORDER BY task.task_order,task.id", (instance_id,),
        )
        tasks = [_task_summary(row) for row in await cur.fetchall()]
        await cur.execute("SELECT id,task_id,event_type,actor_user_id,from_status,to_status,detail_json,created_at FROM process_events WHERE instance_id=%s ORDER BY id", (instance_id,))
        events = [{"id": int(row[0]), "task_id": row[1], "event_type": row[2], "actor_user_id": row[3], "from_status": row[4], "to_status": row[5], "detail": _json_value(row[6], {}), "created_at": row[7]} for row in await cur.fetchall()]
        submitted = next((event["detail"] for event in reversed(events)
                          if event["event_type"] in {"instance_submitted", "task_resubmitted"}), {})
        form_data = _json_value(instance[9], {})
        if instance[7] == "completed" and instance[13] == "drinking_report":
            # Current form definitions may change after submission or resubmission.
            form_schema = submitted.get("form_schema_snapshot", {})
            form_data = submitted.get("form_snapshot", form_data)
        elif instance[7] == "completed" and "form_schema_snapshot" in submitted:
            form_schema = submitted["form_schema_snapshot"]
        else:
            form_schema = await ProcessEngine(cur)._process_form_schema(int(instance[2]))
    return {"id": int(instance[0]), "instance_no": instance[1], "process_definition_id": instance[2], "process_version_id": instance[3], "title": instance[4], "description": instance[5], "requester_user_id": instance[6], "status": instance[7], "current_node_key": instance[8], "form_data": form_data, "submitted_at": instance[10], "completed_at": instance[11], "process_name": instance[12], "tasks": tasks, "events": events, "form_schema": form_schema, "process_code": instance[13]}


_DRINKING_LABELS = {
    "reporter_name": "姓名", "unit_position": "单位职务", "unit_position_detail": "单位职务（补充）", "drinking_at": "饮酒时间", "drinking_place": "饮酒地点",
    "reason": "饮酒事由", "inviter": "邀约人", "travel_method": "出行方式", "responsible_leader_user_id": "责任领导账号编号",
    "notes": "备注", "family_phone": "家属电话", "participants": "参加人员", "direct_leader": "直属领导",
    "public_funds": "是否公款吃喝", "service_banquet": "是否接受管理服务对象等宴请",
    "hidden_place": "是否在隐蔽场所", "cronyism": "是否存在请托等问题",
}


def _drinking_pdf_html(instance):
    if instance["process_code"] != "drinking_report":
        raise HTTPException(404, "该流程没有报备表导出")
    if instance["status"] != "completed":
        raise HTTPException(409, "流程办结后才能导出报备表")
    approvals = [task for task in instance["tasks"] if task["decision"] in {"approve", "complete"}
                 and task["status"] == "completed" and task["decided_by"] and task["decided_at"]]
    if not approvals:
        raise HTTPException(409, "流程缺少可核验的审批记录")
    escape = lambda value: html.escape(str(value if value is not None else "—"))
    archived_fields = instance["form_schema"].get("fields", [])
    labels = {field["key"]: field.get("label") or field.get("name") or field["key"]
              for field in archived_fields if "key" in field and field.get("type") not in {"static", "group", "attachment"}} if archived_fields else _DRINKING_LABELS
    details = "".join(f"<tr><th>{escape(label)}</th><td>{escape(instance['form_data'][key])}</td></tr>"
                      for key, label in labels.items() if key in instance["form_data"])
    evidence = "".join(f"<tr><td>{escape(task['node_name'])}</td><td>{escape(task['decided_by'])}</td><td>{escape(task['decided_at'])} UTC</td><td>{'同意' if task['decision'] == 'approve' else '已办理'}</td></tr>" for task in approvals)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>
        @page {{ size: A4; margin: 22mm; }} body {{ font-family: 'Noto Sans CJK SC', sans-serif; font-size: 11pt; }}
        h1 {{ text-align: center; font-size: 21pt; }} table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
        th,td {{ border: 1px solid #999; padding: 8px; white-space: pre-wrap; overflow-wrap: anywhere; }}
        th {{ background: #f5f5f5; }} tr {{ break-inside: avoid; }}
        </style><h1>饮酒报备表</h1><p>工单编号：{escape(instance['instance_no'])}</p>
        <p>提交时间：{escape(instance['submitted_at'])} UTC　办结时间：{escape(instance['completed_at'])} UTC</p>
        <h2>申报内容</h2><table><tbody>{details}</tbody></table><h2>系统审批记录</h2>
        <table><thead><tr><th>节点</th><th>处理人账号编号</th><th>处理时间</th><th>结果</th></tr></thead><tbody>{evidence}</tbody></table></html>"""


@router.get("/instances/{instance_id}/drinking-report.pdf")
async def export_completed_drinking_report(instance_id: int, conn=Depends(get_workflow_db),
                                           user=Depends(require_permission(WORKFLOW_TICKET_VIEW))):
    instance = await get_process_instance(instance_id, conn, user)
    source = _drinking_pdf_html(instance)

    try:
        from weasyprint import HTML
    except (ImportError, OSError):
        raise HTTPException(503, "PDF 生成服务暂不可用") from None

    content = await run_in_threadpool(HTML(string=source).write_pdf)
    return Response(content, media_type="application/pdf", headers={"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="drinking-report-{instance_id}.pdf"'})


@router.post("/tasks/{task_id}/decision")
async def decide_process_task(task_id: int, payload: ProcessDecisionPayload,
                              conn=Depends(get_workflow_db),
                              user: dict = Depends(require_permission(WORKFLOW_TICKET_HANDLE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            result = await ProcessEngine(cur).decide(
                task_id=task_id, actor_user_id=int(user["id"]), decision=payload.decision,
                note=payload.note,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程任务处理失败") from exc
    return result


@router.post("/instances/{instance_id}/resubmit")
async def resubmit_process(instance_id: int, payload: ProcessResubmitPayload,
                           conn=Depends(get_workflow_db),
                           user: dict = Depends(require_permission(WORKFLOW_TICKET_CREATE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            result = await ProcessEngine(cur).resubmit(
                instance_id=instance_id, requester_user_id=int(user["id"]), form_data=payload.form_data,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "流程重提失败") from exc
    return result


@router.post("/instances/{instance_id}/admin-intervention")
async def admin_intervention(instance_id: int, payload: ProcessAdminInterventionPayload,
                             conn=Depends(get_workflow_db),
                             user: dict = Depends(require_permission(WORKFLOW_TICKET_MANAGE))):
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            result = await ProcessEngine(cur).admin_intervene(
                instance_id=instance_id, actor_user_id=int(user["id"]),
                assignee_user_id=payload.assignee_user_id, terminate=payload.terminate,
                note=payload.note,
            )
        await conn.commit()
    except ProcessValidationError as exc:
        await conn.rollback()
        raise _error(exc) from exc
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(409, "管理员处理流程失败") from exc
    return result


@router.post("/maintenance/timeouts")
async def advance_process_timeouts(conn=Depends(get_workflow_db), user: dict = Depends(get_current_user)):
    if user.get("role") not in {"admin", "super_admin"}:
        raise HTTPException(403, "仅管理员可以推进流程超时")
    try:
        await conn.begin()
        async with conn.cursor() as cur:
            changed = await ProcessEngine(cur).advance_timeouts()
        await conn.commit()
    except Exception as exc:
        await conn.rollback()
        raise HTTPException(500, "流程超时推进失败") from exc
    return {"changed": changed}
