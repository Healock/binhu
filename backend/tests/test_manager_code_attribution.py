"""Synthetic fixtures for the revised Manager Code declaration workbook."""
from datetime import date, datetime
from io import BytesIO

import pytest
from openpyxl import Workbook

from config import settings
from services.code_summary import CodeSummaryError, aggregate_rows
from services.code_summary_workbook import read_code_summary_workbook
from services.manager_code_attribution import ManagerResolver, address_key


def book(header, rows):
    wb = Workbook()
    wb.active.append(header)
    for row in rows:
        wb.active.append(row)
    stream = BytesIO()
    wb.save(stream)
    wb.close()
    return stream.getvalue(), ".xlsx"


def identifier(serial):
    # Invented district code and data. Generate only the checksum used by this parser.
    body = f"99000019900101{serial:03d}"
    return body + "10X98765432"[sum(int(a) * b for a, b in zip(body, (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2))) % 11]


DAY = date(2026, 1, 2)
REG = ("姓名", "手机号", "证件号", "派出所", "状态")
CODE = ("业务码名称", "派出所名称", "管理人员姓名", "管理人员证件号码", "管理人员手机号")
SCAN = ("身份证号码", "申报时间", "现居住地址", "派出所", "比对结果")


def test_v2_import_counts_co_managers_once_excludes_coordinator_and_resolves_roster():
    station = settings.VISIT_SOURCE_POLICE_NAME
    a, b, c, d = (f"松陵样例花苑1幢{room}室" for room in (101, 102, 103, 104))
    one, two, admin, fallback = (identifier(i) for i in range(1, 5))
    refs = dict(
        registrations=book(REG, [
            ("示例甲", "13000000001", one, station, "正常"),
            ("示例乙", "13000000002", two, station, "正常"),
            ("测试统管", "13000000003", admin, station, "正常"),
            ("示例丙", "13000000004", fallback, station, "正常"),
        ]),
        codes=book(CODE, [
            (a, station, "示例甲、示例乙、测试统管", f"{one}、{two}、{admin}", "13000000001、13000000002、13000000003"),
            (b, station, "示例甲", one, "13000000001"),
            (c, station, "测试统管", admin, "13000000003"),
            (d, station, "测试统管", admin, "13000000003"),
        ]),
        roster=book(("二房东", "房屋地址"), [("示例丙 13000000004", "松陵松陵样例花苑1幢103")]),
    )
    workbook = read_code_summary_workbook("manager", *book(SCAN, [
        (identifier(11), "2026-01-02 08:00:00", d, station, "流口未登记"),  # superseded
        (identifier(11), "2026-01-02 09:00:00", a, station, "未登记"),
        (identifier(12), "2026-01-02 09:00:00", b, station, "地址不一致"),
        (identifier(13), "2026-01-02 09:00:00", c, station, "手机号码不一致"),
        (identifier(14), "2026-01-02 09:00:00", d, station, "流口未登记"),
        (identifier(11), "2026-01-03 09:00:00", b, station, "一致"),
    ]))
    assert workbook.manager_v2
    resolver = ManagerResolver(**refs, coordinators="测试统管", addresses=(a, b, c, d))
    assert resolver.resolve(a, datetime(2026, 1, 2)) == {one, two}
    assert resolver.resolve(c, datetime(2026, 1, 2)) == {fallback}
    result = aggregate_rows("manager", workbook.rows, DAY, date(2026, 1, 3), manager_lookup=resolver.resolve)
    assert result["classifier_version"] == "manager-v2"
    assert result["unassigned_manager_count"] == 1
    assert result["duplicate_count"] == 1
    assert [(r["total_people"], r["active_accounts"], r["instruction_count"]) for r in result["rows"]] == [(4, 3, 3), (1, 1, 0)]
    assert all(key not in repr(result) for key in (one, admin, "示例甲", "样例花苑"))


def test_registry_effective_dates_and_ambiguous_house_fail_closed():
    address = "样例花苑2幢201"
    resolver = ManagerResolver()
    resolver.add_registry_rows([
        (10, address, 1, "示例甲", identifier(1), None, datetime(2026, 1, 2)),
        (10, address, 2, "示例乙", None, datetime(2026, 1, 3), None),
    ])
    assert resolver.resolve(address, datetime(2026, 1, 1)) == {identifier(1)}
    assert resolver.resolve(address, datetime(2026, 1, 2, 12)) == set()
    assert resolver.resolve(address, datetime(2026, 1, 4)) == {"registry:2"}
    resolver.add_registry_rows([(11, address, None, None, None, None, None)])
    assert resolver.resolve(address, datetime(2026, 1, 4)) == set()
    assert address_key("样例花苑12幢2室") != address_key("样例花苑1幢22室")


def test_conflicting_code_addresses_cannot_invent_co_managers():
    station = settings.VISIT_SOURCE_POLICE_NAME
    address = "松陵样例花苑1幢101室"
    first, second = identifier(1), identifier(2)
    resolver = ManagerResolver(
        registrations=book(REG, [
            ("示例甲", "13000000001", first, station, "正常"),
            ("示例乙", "13000000002", second, station, "正常"),
        ]),
        codes=book(CODE, [
            (address, station, "示例甲", first, "13000000001"),
            ("松陵松陵样例花苑1幢101", station, "示例乙", second, "13000000002"),
        ]), addresses=[address],
    )
    assert not resolver.resolve(address, datetime(2026, 1, 2))


def test_v2_requires_original_columns_and_foreign_station_is_rejected():
    with pytest.raises(CodeSummaryError, match="新版"):
        read_code_summary_workbook("manager", *book(SCAN[:-1], []))
    with pytest.raises(CodeSummaryError, match="不属于"):
        ManagerResolver(registrations=book(REG, [("示例甲", "13000000001", identifier(1), "其它派出所", "正常")]))


@pytest.mark.asyncio
async def test_manager_v2_multipart_upload_persists_only_aggregates(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from database import get_db
    from test_code_summary import FakeConnection
    from routers import code_summaries

    monkeypatch.setattr(settings, "REGISTRY_FEATURE_ENABLED", False)
    station = settings.VISIT_SOURCE_POLICE_NAME
    house = "虚构小区第1幢101室"
    manager_doc, resident_doc = identifier(1), identifier(2)
    file = book(SCAN, [(resident_doc, "2026-01-02 09:00:00", house, station, "未登记")])[0]
    registrations = book(REG, [("示例甲", "13000000001", manager_doc, station, "正常")])[0]
    codes = book(CODE, [(house, station, "示例甲", manager_doc, "13000000001")])[0]
    conn = FakeConnection()
    app = FastAPI()
    app.include_router(code_summaries.router)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/code-summaries/imports/{source}")
    permission = next(d.call for d in route.dependant.dependencies if d.call is not get_db)
    app.dependency_overrides[permission] = lambda: {"id": 1}
    app.dependency_overrides[get_db] = lambda: conn
    audit_records = []

    async def audit(*args, **kwargs):
        audit_records.append(kwargs["detail"])

    monkeypatch.setattr(code_summaries, "record_admin_audit", audit)
    multipart = {key: (f"{key}.xlsx", value) for key, value in (
        ("file", file), ("registrations", registrations), ("business_codes", codes),
    )}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post("/api/code-summaries/imports/manager", files=multipart)
        assert refused.status_code == 400
        assert not conn.snapshots
        response = await client.post("/api/code-summaries/imports/manager", files=multipart, data={"coordinators": "无"})
    assert response.status_code == 200
    assert response.json()["unassigned_manager_count"] == 0
    assert len(conn.snapshots) == 1
    assert conn.snapshots[0][11:13] == (1, 1)
    assert conn.snapshots[0][-1] == conn.run_params[-2] == "manager-v2"
    for sensitive in (resident_doc, manager_doc, house, "13000000001", "示例甲"):
        assert all(sensitive not in str(output) for output in (response.json(), conn.snapshots, conn.run_params, audit_records))
