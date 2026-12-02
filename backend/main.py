"""滨湖智慧平台 - FastAPI 入口"""

import os
import asyncio
from contextlib import suppress
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app_version import APP_VERSION
from environment_static import frontend_index_response
from config import settings
from database import init_db, close_db
from deps import get_current_user, require_module
from http_security import add_cors_middleware
from routers.spreadsheets import router as spreadsheets_router
from routers.sync import router as sync_router
from routers.stats import router as stats_router
from routers.auth import router as auth_router
from routers.query import router as query_router
from routers.grid_members import router as grid_members_router
from routers.system import router as system_router
from routers.mac_address import router as mac_address_router
from routers.users import router as users_router
from routers.notifications import router as notifications_router
from routers.admin_ops import router as admin_ops_router
from routers.environment_accounts import router as environment_accounts_router
from routers.admin_task_queue import router as admin_task_queue_router
from routers.visits import router as visits_router
from routers.visit_sources import router as visit_sources_router
from routers.code_summaries import router as code_summaries_router
from routers.personnel_attendance import router as personnel_attendance_router
from routers.work_logs import router as work_logs_router
from routers.permission_groups import router as permission_groups_router
from routers.mobile_tasks import router as mobile_tasks_router
from routers.police_dispatch import router as police_dispatch_router
from routers.fullchain_archive import router as fullchain_archive_router
from routers.profiles import router as profiles_router
from routers.dashboard import router as dashboard_router
from routers.exports import router as exports_router
from routers.registry import router as registry_router
from routers.registry_extended import router as registry_extended_router
from routers.watch_import import router as watch_import_router
from routers.workflow import router as workflow_router
from routers.workflow_extended import router as workflow_extended_router
from routers.processes import router as processes_router
from routers.qmf_registration import router as qmf_registration_router
from routers.task_graph import router as task_graph_router
from routers.qmf_source import router as qmf_source_router
from routers.residence_platform import router as residence_platform_router
from routers.house_candidate import router as house_candidate_router
from routers.maintenance import router as maintenance_router
from routers.app_bootstrap import router as app_bootstrap_router
from routers.function_modules import router as function_modules_router
from routers.help_docs import router as help_docs_router
from services.backup_scheduler import run_backup_scheduler
from services.backups import recover_interrupted_backups, stop_backup_tasks
from services.visit_import import recover_interrupted_visit_imports
from services.workflow_scheduler import run_workflow_scheduler
from services.client_compatibility import ClientCompatibilityMiddleware
from services.registry_certificate_jobs import (
    recover_interrupted_certificate_source_runs,
    stop_certificate_source_tasks,
)
from services.household_import_jobs import (
    recover_interrupted_household_imports,
    stop_household_import_tasks,
)
from services.property_annotation_exports import (
    recover_interrupted_exports,
    stop_annotation_export_tasks,
)
from services.police_dispatch_publish_jobs import (
    recover_interrupted_police_publish_runs,
    stop_police_publish_tasks,
)
from services.fullchain_archive_jobs import (
    recover_interrupted_fullchain_exports,
    stop_fullchain_archive_tasks,
)
from services.qmf_status_scan import (
    recover_status_scans,
    stop_status_scan_tasks,
)
from services.external_acquisition_jobs import recover_interrupted_jobs, stop_external_acquisition_tasks
from services.external_acquisition_scheduler import (
    run_external_acquisition_scheduler,
    stop_external_acquisition_scheduler,
)
from routers.external_acquisition import router as external_acquisition_router
from routers.custom_qr_forms import admin_router as custom_qr_admin_router, router as custom_qr_public_router
from routers.venue_codes import router as venue_public_router, admin_router as venue_admin_router
from services.presence import run_presence_cleanup_scheduler
from services.residence_status_scan import run_residence_lookup_scheduler
from services.unverifiable_review import (
    run_unverifiable_review_scheduler,
)
from routers.presence import router as presence_router
from routers.events import router as events_router
from services.venue_cleanup import run_venue_cleanup_scheduler
from services.local_report_scheduler import run_local_report_scheduler
from services.diagnostics import capture_incident
from services.venue_cloud import run_venue_cloud_scheduler
from services.platform_performance import performance_metrics, run_performance_sampler
from services.online_projection_jobs import run_online_projection_worker
from services.online_summary_updates import (
    run_online_summary_update_worker,
    stop_online_summary_update_processing,
)
from services.txdocs_statistics_monitor import run_txdocs_statistics_monitor
from services.txdocs_usage import stop_txdocs_usage_tasks
from services.mac_address import (
    load_server_mac,
    start_mac_compat_server,
    stop_mac_compat_server,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时初始化数据库连接池，关闭时清理"""
    if settings.APP_ENVIRONMENT in {"staging", "development"}:
        from services.environment_runtime import isolated_lifespan
        async with isolated_lifespan():
            yield
        return
    await init_db()
    from services.household_preview_repair import recover_household_previews
    repaired_household_previews = await recover_household_previews()
    if repaired_household_previews:
        print(f"[REGISTRY_HOUSEHOLD] reclassified previews: {repaired_household_previews}")
    from database import db_manager
    async with db_manager.get_pool("online_data").acquire() as mac_conn:
        await load_server_mac(mac_conn)
    if settings.MAC_COMPAT_SERVER_ENABLED:
        await start_mac_compat_server(
            host=settings.MAC_COMPAT_SERVER_HOST,
            port=settings.MAC_COMPAT_SERVER_PORT,
        )
    interrupted_backups = await recover_interrupted_backups()
    if interrupted_backups:
        print(
            f"[BACKUP] 已关闭 {interrupted_backups} "
            "个服务重启前遗留的备份任务"
        )
    interrupted_visit_imports = await recover_interrupted_visit_imports()
    if interrupted_visit_imports:
        print(
            f"[VISIT] 已关闭 {interrupted_visit_imports} "
            "个服务重启前遗留的导入任务"
        )
    interrupted_certificate_runs = await recover_interrupted_certificate_source_runs()
    if interrupted_certificate_runs:
        print(
            f"[REGISTRY_CERTIFICATE] 已保留 {interrupted_certificate_runs} 个"
            "服务重启前遗留任务的分页进度"
        )
    interrupted_household_imports = await recover_interrupted_household_imports()
    if interrupted_household_imports:
        print(f"[REGISTRY_HOUSEHOLD] 已标记 {interrupted_household_imports} 个中断的确认任务")
    interrupted_annotation_exports = await recover_interrupted_exports()
    if interrupted_annotation_exports:
        print(f"[REGISTRY] 已中断 {interrupted_annotation_exports} 个小区标注导出任务")
    interrupted_publish_runs = await recover_interrupted_police_publish_runs()
    if interrupted_publish_runs:
        print(
            f"[POLICE_DISPATCH] 已安全关闭 {interrupted_publish_runs} 个"
            "服务重启前遗留的后台发布任务"
        )
    interrupted_archive_exports = await recover_interrupted_fullchain_exports()
    if interrupted_archive_exports:
        print(f"[FULLCHAIN_ARCHIVE] 已冻结 {interrupted_archive_exports} 个服务重启前遗留归档任务")
    recovered_qmf_scans = await recover_status_scans()
    if recovered_qmf_scans:
        print("[QMF_STATUS_SCAN] 已恢复服务重启前的只读扫描任务")
    recovered_external_jobs = await recover_interrupted_jobs()
    if recovered_external_jobs:
        print(f"[EXTERNAL] 已关闭 {recovered_external_jobs} 个外部获取遗留任务")
    external_acquisition_task = asyncio.create_task(run_external_acquisition_scheduler())
    backup_scheduler_task = asyncio.create_task(run_backup_scheduler())
    workflow_scheduler_task = asyncio.create_task(run_workflow_scheduler())
    presence_cleanup_task = asyncio.create_task(run_presence_cleanup_scheduler())
    # Pending residence rows are still drained by the legacy worker, but its
    # full-scan clock is owned by the unified external-acquisition scheduler.
    residence_lookup_task = asyncio.create_task(run_residence_lookup_scheduler(allow_full_scan=False))
    unverifiable_review_task = asyncio.create_task(run_unverifiable_review_scheduler())
    venue_cleanup_task = asyncio.create_task(run_venue_cleanup_scheduler())
    local_report_task = asyncio.create_task(run_local_report_scheduler())
    # Keep outbox/reconcile processing here; scheduled cloud pulls are owned by
    # the unified source scheduler to avoid duplicate pulls.
    venue_cloud_task = asyncio.create_task(run_venue_cloud_scheduler())
    performance_sampler_task = asyncio.create_task(run_performance_sampler())
    online_projection_task = asyncio.create_task(run_online_projection_worker())
    online_summary_task = asyncio.create_task(run_online_summary_update_worker())
    txdocs_statistics_task = asyncio.create_task(run_txdocs_statistics_monitor())
    try:
        yield
    finally:
        backup_scheduler_task.cancel()
        workflow_scheduler_task.cancel()
        presence_cleanup_task.cancel()
        residence_lookup_task.cancel()
        unverifiable_review_task.cancel()
        venue_cleanup_task.cancel()
        local_report_task.cancel()
        venue_cloud_task.cancel()
        performance_sampler_task.cancel()
        if online_projection_task:
            online_projection_task.cancel()
        if online_summary_task:
            online_summary_task.cancel()
        txdocs_statistics_task.cancel()
        external_acquisition_task.cancel()
        with suppress(asyncio.CancelledError):
            await backup_scheduler_task
        with suppress(asyncio.CancelledError):
            await workflow_scheduler_task
        with suppress(asyncio.CancelledError):
            await presence_cleanup_task
        with suppress(asyncio.CancelledError):
            await residence_lookup_task
        with suppress(asyncio.CancelledError):
            await unverifiable_review_task
        with suppress(asyncio.CancelledError):
            await venue_cleanup_task
        with suppress(asyncio.CancelledError):
            await local_report_task
        with suppress(asyncio.CancelledError):
            await venue_cloud_task
        with suppress(asyncio.CancelledError):
            await performance_sampler_task
        if online_projection_task:
            with suppress(asyncio.CancelledError):
                await online_projection_task
        if online_summary_task:
            with suppress(asyncio.CancelledError):
                await online_summary_task
        with suppress(asyncio.CancelledError):
            await txdocs_statistics_task
        with suppress(asyncio.CancelledError):
            await external_acquisition_task
        await stop_online_summary_update_processing()
        await stop_txdocs_usage_tasks()
        await stop_backup_tasks()
        await stop_certificate_source_tasks()
        await stop_household_import_tasks()
        await stop_annotation_export_tasks()
        await stop_police_publish_tasks()
        await stop_fullchain_archive_tasks()
        await stop_status_scan_tasks()
        await stop_external_acquisition_tasks()
        await stop_external_acquisition_scheduler()
        await stop_mac_compat_server()
        await close_db()


app = FastAPI(
    title="滨湖智慧平台",
    description="使用本地业务数据管理任务、统计核查结果并生成报表",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(ClientCompatibilityMiddleware)


@app.middleware("http")
async def performance_metrics_middleware(request, call_next):
    """Record safe route-level latency without request or response bodies."""
    path = request.url.path
    if path.startswith(("/assets/", "/static/")) or path.startswith(
        ("/api/health", "/api/admin/ops/performance")
    ):
        return await call_next(request)
    started_at, inflight = performance_metrics.begin_request()
    status_code = 500
    cancelled = False
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except asyncio.CancelledError:
        cancelled = True
        status_code = 499
        raise
    finally:
        route = request.scope.get("route")
        # Unknown routes may contain arbitrary user-provided path segments.
        # Aggregate them under one safe label instead of retaining the raw URL.
        route_path = getattr(route, "path", None) or "/unmatched"
        performance_metrics.finish_request(
            started_at=started_at,
            method=request.method,
            route=route_path,
            status_code=status_code,
            inflight=inflight,
            cancelled=cancelled,
        )


@app.middleware("http")
async def diagnostic_incident_middleware(request, call_next):
    """记录失败现场，不读取业务正文，也不阻塞原请求。"""
    ignored = request.url.path.startswith((
        "/api/health", "/api/admin/diagnostic", "/api/auth/login", "/api/public/custom-form",
    ))
    try:
        response = await call_next(request)
    except Exception as exc:
        if not ignored:
            asyncio.create_task(
                capture_incident(
                    request,
                    status_code=500,
                    exception=exc,
                )
            )
        raise
    if response.status_code >= 400 and not ignored:
        asyncio.create_task(
            capture_incident(
                request,
                status_code=response.status_code,
                error_code=f"http_{response.status_code}",
                error_message="服务暂时不可用",
            )
        )
    return response

# 网页继续走 Nginx 同源代理；桌面客户端来源必须由显式白名单逐项放行。
add_cors_middleware(app, settings.cors_allowed_origins)

# 健康检查（无需鉴权）
@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "message": "滨湖智慧平台运行中",
        "version": APP_VERSION,
    }

# auth 路由（login 端点无需鉴权，logout/me 需要鉴权在路由内处理）
app.include_router(auth_router)
app.include_router(presence_router)
app.include_router(events_router)
app.include_router(maintenance_router)
app.include_router(app_bootstrap_router)
app.include_router(help_docs_router)
# This router has its own Ed25519 machine-token boundary and is intentionally
# mounted outside the browser-session dependencies.
app.include_router(house_candidate_router)

# 业务路由（全部需要登录）
auth_dep = [Depends(get_current_user)]
community_police_dep = auth_dep + [Depends(require_module("community_police"))]
platform_admin_dep = auth_dep + [Depends(require_module("platform_admin"))]
workflow_dep = auth_dep + [Depends(require_module("workflow"))]
# Module administration is gated by the dedicated module.access.manage
# permission in the router itself.  It must not depend on a legacy “internal”
# department or on the platform_admin module's department bindings.
app.include_router(function_modules_router, dependencies=auth_dep)
app.include_router(spreadsheets_router, dependencies=community_police_dep)
app.include_router(sync_router, dependencies=community_police_dep)
app.include_router(stats_router, dependencies=community_police_dep)
app.include_router(query_router, dependencies=community_police_dep)
from routers.query_socket import router as query_socket_router
# WebSocket has its own cookie/origin/session checks; Request-only dependencies
# cannot be installed on its handshake route.
app.include_router(query_socket_router)
app.include_router(mobile_tasks_router, dependencies=community_police_dep)
app.include_router(police_dispatch_router, dependencies=community_police_dep)
app.include_router(fullchain_archive_router, dependencies=community_police_dep)
app.include_router(grid_members_router, dependencies=auth_dep)
app.include_router(system_router, dependencies=platform_admin_dep)
app.include_router(mac_address_router, dependencies=platform_admin_dep)
app.include_router(notifications_router, dependencies=auth_dep)
app.include_router(visits_router, dependencies=community_police_dep)
app.include_router(visit_sources_router, dependencies=community_police_dep)
app.include_router(code_summaries_router, dependencies=community_police_dep)
app.include_router(personnel_attendance_router, dependencies=community_police_dep)
app.include_router(work_logs_router, dependencies=community_police_dep)
app.include_router(permission_groups_router, dependencies=platform_admin_dep)
app.include_router(profiles_router, dependencies=auth_dep)
app.include_router(dashboard_router, dependencies=community_police_dep)
app.include_router(exports_router, dependencies=community_police_dep)
app.include_router(registry_router, dependencies=community_police_dep)
app.include_router(registry_extended_router, dependencies=community_police_dep)
app.include_router(watch_import_router, dependencies=community_police_dep)
app.include_router(workflow_router, dependencies=workflow_dep)
app.include_router(workflow_extended_router, dependencies=workflow_dep)
app.include_router(processes_router, dependencies=workflow_dep)
app.include_router(qmf_registration_router, dependencies=community_police_dep)
app.include_router(residence_platform_router, dependencies=auth_dep)
app.include_router(task_graph_router, dependencies=auth_dep)
app.include_router(qmf_source_router, dependencies=community_police_dep)
app.include_router(external_acquisition_router, dependencies=community_police_dep)
app.include_router(venue_admin_router, dependencies=community_police_dep)
app.include_router(venue_public_router)
app.include_router(custom_qr_admin_router, dependencies=community_police_dep)
app.include_router(custom_qr_public_router)

# 用户管理路由（超管专用，dependencies 在路由内 Depends(require_super_admin)）
app.include_router(users_router, dependencies=platform_admin_dep)
app.include_router(environment_accounts_router)
app.include_router(admin_ops_router, dependencies=platform_admin_dep)
app.include_router(admin_task_queue_router, dependencies=platform_admin_dep)


# ========== 前端静态文件一体化托管（单端口模式，无需 Nginx） ==========
STATIC_DIR = os.environ.get("STATIC_DIR", "../frontend/dist")

# 挂载 assets 目录（JS/CSS 等构建产物）
_assets_dir = os.path.join(STATIC_DIR, "assets")
if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")


@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    """非 API 路径：返回静态文件，找不到则回退到 index.html（SPA 路由）"""
    if full_path.startswith("api/"):
        return {"error": "Not found", "path": f"/{full_path}"}
    # 尝试返回对应静态文件（favicon、vite.svg 等）
    file_path = os.path.join(STATIC_DIR, full_path)
    index_path = os.path.join(STATIC_DIR, 'index.html')
    if os.path.realpath(file_path) != os.path.realpath(index_path) and os.path.isfile(file_path):
        return FileResponse(file_path)
    # SPA 路由回退
    if os.path.isfile(index_path):
        return frontend_index_response(index_path, settings.APP_ENVIRONMENT)
    return {"error": "Frontend not built", "static_dir": STATIC_DIR}
