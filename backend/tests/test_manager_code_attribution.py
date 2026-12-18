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
        roster=book(("二房东", "房屋地址"), [
            (f"示例甲{one}；示例乙{two}（备注）", a),
            ("示例甲13000000001", b),
            ("示例丙13000000004（已联系）", "松陵松陵样例花苑1幢103"),
            (f"测试统管{admin}", d),
        ]),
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


def test_roster_is_authoritative_and_other_tables_only_supply_missing_identity():
    station = settings.VISIT_SOURCE_POLICE_NAME
    houses = [f"样例花苑1幢{room}室" for room in range(101, 109)]
    first, second, third, fourth, fifth = (identifier(i) for i in range(1, 6))
    resolver = ManagerResolver(
        roster=book(("二房东", "房屋地址"), [
            ("示例甲13000000001已联系", houses[0]),
            (f"示例甲{first}；13000000001（备注）", houses[1]),
            ("样例公寓管家：示例乙13000000002已联系", houses[2]),
            ("示例丁13000000004", houses[3]),
            ("示例戊13000000005", houses[4]),
            ("示例戊13000000005", houses[5]),
            ("样例楼管理员：示例庚13000000006", houses[7]),
        ]),
        registrations=book(("管家姓名", "管家联系方式", "管家身份证号"), [
            ("示例甲", "13000000001", second),  # Conflicting evidence cannot replace the roster's document.
            ("示例乙", "13000000002", second),
            ("示例丁", "13000000004", fourth),
        ]),
        codes=book(CODE, [
            (houses[0], station, "示例乙", second, "13000000002"),
            (houses[6], station, "示例丙", third, "13000000003"),
            (houses[6], station, "示例丁", fifth, "13000000004"),
            (houses[7], station, "示例庚", fifth, "13000000007"),
        ]),
        addresses=houses,
    )
    resolver.add_registry_rows([(1, houses[0], 99, "其他房东", fifth, None, None)])
    resolver.add_registry_rows([(2, houses[6], 99, "其他房东", fifth, None, None)])
    scan_time = datetime(2026, 1, 2)
    assert [resolver.resolve(house, scan_time) for house in houses] == [
        set(), {first}, {second}, set(), {"contact:示例戊:13000000005"},
        {"contact:示例戊:13000000005"}, set(), set(),
    ]


def test_code_can_fill_roster_identity_using_contact_even_if_code_lists_another_house():
    station = settings.VISIT_SOURCE_POLICE_NAME
    first = identifier(1)
    house, other = "样例房屋1幢101", "样例房屋1幢102"
    resolver = ManagerResolver(
        roster=book(("二房东", "房屋地址"), [("示例甲13000000001", house)]),
        codes=book(CODE, [(other, station, "示例甲", first, "13000000001")]),
        addresses=[house, other],
    )
    assert resolver.resolve(house, datetime(2026, 1, 2)) == {first}
    assert resolver.resolve(other, datetime(2026, 1, 2)) == set()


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

    monkeypatch.setattr(settings, "REGISTRY_FEATURE_ENABLED", True)
    station = settings.VISIT_SOURCE_POLICE_NAME
    house = "虚构小区第1幢101室"
    manager_doc, resident_doc = identifier(1), identifier(2)
    file = book(SCAN, [(resident_doc, "2026-01-02 09:00:00", house, station, "未登记")])[0]
    registrations = book(REG, [("示例甲", "13000000001", manager_doc, station, "正常")])[0]
    roster = book(("二房东", "房屋地址"), [("示例甲13000000001（备注）", house)])[0]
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
        ("file", file), ("registrations", registrations),
    )}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post("/api/code-summaries/imports/manager", files=multipart)
        assert refused.status_code == 400
        assert not conn.snapshots
        refused = await client.post("/api/code-summaries/imports/manager", files=multipart, data={"coordinators": "无"})
        assert refused.status_code == 400
        assert "二房东名单" in refused.json()["detail"]
        assert not conn.snapshots
        multipart["roster"] = ("roster.xlsx", roster)
        response = await client.post("/api/code-summaries/imports/manager", files=multipart, data={"coordinators": "无"})
    assert response.status_code == 200
    assert response.json()["unassigned_manager_count"] == 0
    assert len(conn.snapshots) == 1
    assert conn.snapshots[0][11:13] == (1, 1)
    assert conn.snapshots[0][-1] == conn.run_params[-2] == "manager-v2"
    for sensitive in (resident_doc, manager_doc, house, "13000000001", "示例甲"):
        assert all(sensitive not in str(output) for output in (response.json(), conn.snapshots, conn.run_params, audit_records))


@pytest.mark.asyncio
@pytest.mark.parametrize("registry", ["ready", "disabled", "unavailable"])
async def test_manager_v2_accepts_one_file_and_reports_attribution_coverage(monkeypatch, registry):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from database import get_db
    from test_code_summary import FakeConnection
    from routers import code_summaries

    monkeypatch.setattr(settings, "REGISTRY_FEATURE_ENABLED", registry != "disabled")
    station = settings.VISIT_SOURCE_POLICE_NAME
    known_house, missing_house = "样例花园1幢101室", "样例花园1幢102室"
    file, _ = book(SCAN, [
        (identifier(1), "2026-01-02 09:00:00", known_house, station, "未登记"),
        (identifier(2), "2026-01-02 09:00:00", missing_house, station, "地址待变更"),
        (identifier(1), "2026-01-03 09:00:00", known_house, station, "地址不一致"),
    ])
    loaded = []

    async def load(pool, addresses):
        loaded.append(addresses)
        if registry == "unavailable":
            raise TimeoutError
        return [(1, known_house, 1, "示例甲", identifier(3), None, None)]

    async def audit(*args, **kwargs):
        pass

    monkeypatch.setattr(code_summaries.db_manager, "get_pool", lambda _: object())
    monkeypatch.setattr(code_summaries, "load_manager_registry_rows", load)
    monkeypatch.setattr(code_summaries, "record_admin_audit", audit)
    conn = FakeConnection()
    app = FastAPI()
    app.include_router(code_summaries.router)
    for route in app.routes:
        if getattr(route, "path", "") in {"/api/code-summaries/imports/{source}", "/api/code-summaries/search"}:
            permission = next(d.call for d in route.dependant.dependencies if d.call is not get_db)
            app.dependency_overrides[permission] = lambda: {"id": 1}
    app.dependency_overrides[get_db] = lambda: conn
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/code-summaries/imports/manager", files={"file": ("scans.xlsx", file)})
        assert response.status_code == 200, response.json()
        assert response.json()["unassigned_manager_count"] == (1 if registry == "ready" else 3)
        assert response.json()["status"] == "warning"
        report = await client.post("/api/code-summaries/search", json={
            "source": "manager", "start_date": "2026-01-02", "end_date": "2026-01-03",
        })
        assert report.status_code == 200, report.json()
    assert loaded == ([] if registry == "disabled" else [{known_house, missing_house}])
    first, second = report.json()["data"]
    assert (first["total_people"], first["instruction_count"], first["effective_warning_rate"]) == (2, 1, 0.5)
    assert first["unassigned_manager_count"] == (1 if registry == "ready" else 2)
    assert first["active_accounts"] == (1 if registry == "ready" else 0)
    assert (second["total_people"], second["instruction_count"], second["effective_warning_rate"]) == (1, 1, 1)
    assert second.get("unassigned_manager_count", 0) == (0 if registry == "ready" else 1)
    assert report.json()["total"]["unassigned_manager_count"] == response.json()["unassigned_manager_count"]
