from __future__ import annotations

import json
import os
from datetime import date, datetime
from io import BytesIO

import pytest
from fastapi import HTTPException, Request, UploadFile
from openpyxl import Workbook
from pydantic import ValidationError

os.environ.setdefault("MYSQL_PASSWORD", "test-password")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key")

from config import settings
from routers.code_summaries import (
    DateRangeRequest,
    _commit_source,
    _insert_failed_run,
    _json_value,
    _total,
    import_code_summary,
    router,
)
from services.code_summary import (
    aggregate_rows,
    classify_terminal,
    count_fullchain_registrations,
)
from services.code_summary import CodeSummaryError
from services.code_summary_workbook import read_code_summary_workbook


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.lastrowid = 0
        self.result = None
        self.results = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.connection.executed_sql.append(normalized)
        if normalized.startswith("SELECT GET_LOCK"):
            self.result = (1,)
        elif normalized.startswith("INSERT INTO _code_summary_runs"):
            self.connection.run_params = params
            self.connection.next_run_id += 1
            self.lastrowid = self.connection.next_run_id
        elif normalized.startswith("SELECT snapshot.business_date"):
            source, start, end = params[1:4]
            self.results = [
                (row[1], row[2], row[3], *row[4:16], self.connection.run_params[-1])
                for row in self.connection.snapshots
                if row[0] == source and start <= row[1] <= end
            ]
        elif normalized.startswith("SELECT `创建时间` FROM t_fullchain"):
            if self.connection.fullchain_query_error:
                raise RuntimeError("database unavailable")
            self.results = [(value,) for value in self.connection.fullchain_created_times]
        elif normalized.startswith("SELECT COALESCE(MAX(version_no),0)"):
            self.result = (self.connection.versions.get((params[0], params[1]), 0),)
        elif normalized.startswith("INSERT INTO _code_daily_snapshots"):
            key = (params[0], params[1])
            self.connection.versions[key] = params[2]
            self.connection.snapshots.append(params)

    async def fetchone(self):
        return self.result

    async def fetchall(self):
        return self.results


class FakeConnection:
    def __init__(self):
        self.next_run_id = 0
        self.versions = {}
        self.snapshots = []
        self.begin_count = 0
        self.commit_count = 0
        self.rollback_count = 0
        self.fullchain_created_times = []
        self.fullchain_query_error = False
        self.executed_sql = []

    def cursor(self):
        return FakeCursor(self)

    async def begin(self):
        self.begin_count += 1

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        self.rollback_count += 1


def _peace(identity: str, terminal: str, population: str, time: str, **extra):
    return {
        "idCard": identity,
        "terminal": terminal,
        "location": extra.pop("location", terminal),
        "population": population,
        "comparisonTime": time,
        "updateDate": extra.pop("updateDate", time),
        "id": extra.pop("id", "1"),
        "assignJgmc": "滨湖新城派出所",
        **extra,
    }


def test_terminal_classifier_prioritizes_halls_directories_and_shape_fallback():
    assert classify_terminal("滨湖所接警大厅", personnel_names=set(), place_names=set()) == "dispatch_hall"
    assert classify_terminal("苏州湾大厦", personnel_names=set(), place_names=set()) == "household_hall"
    assert classify_terminal("张三", personnel_names={"张三"}, place_names=set()) == "patrol"
    assert classify_terminal("青云小区", personnel_names=set(), place_names={"青云小区"}) == "social"
    assert classify_terminal("李四", personnel_names=set(), place_names=set()) == "patrol"
    assert classify_terminal("长板社区花园", personnel_names=set(), place_names=set()) == "social"
    assert classify_terminal("未知窗口", personnel_names=set(), place_names=set()) == "unclassified"


@pytest.mark.parametrize(
    "location",
    [
        "吴江醍拾贰餐娱馆",
        "苏州吴江聚宝财文化娱乐有限公司",
        "吴江区松陵镇聚星汇歌厅",
        "魏玖KTV",
        "苏州渔歌子文化娱乐有限公司",
        "苏州泰湖荟音乐酒吧有限公司",
    ],
)
def test_location_classifier_prioritizes_social_markers_before_patrol(location):
    assert classify_terminal(
        location, personnel_names={"吴江"}, place_names=set()
    ) == "social"


def test_location_classifier_prioritizes_halls_and_place_directory():
    assert classify_terminal(
        "滨湖所接警大厅", personnel_names=set(), place_names={"滨湖所接警大厅"}
    ) == "dispatch_hall"
    assert classify_terminal(
        "苏州湾大厦", personnel_names=set(), place_names={"苏州湾大厦"}
    ) == "household_hall"
    assert classify_terminal(
        "张三", personnel_names={"张三"}, place_names={"张三"}
    ) == "social"


def test_location_classifier_keeps_ambiguous_values_unclassified():
    assert classify_terminal("未知窗口", personnel_names=set(), place_names=set()) == "unclassified"


def test_location_classifier_prioritizes_exact_manual_label():
    assert classify_terminal(
        "测试巡防点",
        personnel_names=set(),
        place_names={"测试巡防点"},
        manual_labels={"测试巡防点": "patrol"},
    ) == "patrol"


def test_peace_summary_exposes_deduplicated_location_counts_without_identity():
    rows = [
        _peace("110101199001010015", "微信", "常口", "2026-08-18 08:00:00", location="未知窗口", id="1"),
        _peace("110101199001010015", "微信", "常口", "2026-08-18 09:00:00", location="测试巡防点", id="2"),
        _peace("110101199001010023", "微信", "常口", "2026-08-18 10:00:00", location="测试巡防点", id="3"),
    ]
    result = aggregate_rows(
        "peace", rows, date(2026, 8, 18), date(2026, 8, 18),
        manual_labels={"测试巡防点": "patrol"},
    )
    assert result["location_counts"] == [{
        "date": "2026-08-18", "location_key": "测试巡防点",
        "display_name": "测试巡防点", "classification": "patrol", "row_count": 2,
    }]
    assert "110101199001010015" not in str(result["location_counts"])


def test_peace_summary_deduplicates_by_identity_using_latest_record():
    rows = [
        _peace("110101199001010015", "张三", "流口未登记", "2026-08-18 08:00:00", id="1"),
        _peace("110101199001010015", "滨湖所接警大厅", "流口已登记", "2026-08-18 09:00:00", id="2"),
        _peace("110101199001010023", "长板社区花园", "流口已注销", "2026-08-18 10:00:00", id="3"),
    ]
    result = aggregate_rows(
        "peace", rows, date(2026, 8, 18), date(2026, 8, 18),
        personnel_names={"张三"}, place_names={"长板社区花园"},
    )
    day = result["rows"][0]
    assert day["total_people"] == 2
    assert day["dispatch_hall_scan_count"] == 1
    assert day["patrol_scan_count"] == 0
    assert day["social_scan_count"] == 1
    assert day["instruction_count"] == 1
    assert day["new_registration_count"] == 0
    assert day["duplicate_removed_count"] == 1


def test_peace_summary_uses_location_instead_of_scan_channel():
    result = aggregate_rows(
        "peace",
        [
            _peace(
                "110101199001010015",
                "微信",
                "流口未登记",
                "2026-08-18 08:00:00",
                location="滨湖所接警大厅",
            ),
            _peace(
                "110101199001010023",
                "支付宝扫一扫",
                "流口未登记",
                "2026-08-18 08:00:00",
                location="苏州吴江聚宝财文化娱乐有限公司",
            ),
        ],
        date(2026, 8, 18),
        date(2026, 8, 18),
    )
    day = result["rows"][0]
    assert day["dispatch_hall_scan_count"] == 1
    assert day["social_scan_count"] == 1
    assert day["patrol_scan_count"] == 0


def test_latest_record_uses_numeric_id_as_final_tie_breaker():
    rows = [
        _peace("110101199001010015", "张三", "流口未登记", "2026-08-18 08:00:00", id="2"),
        _peace("110101199001010015", "苏州湾大厦", "流口已登记", "2026-08-18 08:00:00", id="10"),
    ]
    result = aggregate_rows(
        "peace", rows, date(2026, 8, 18), date(2026, 8, 18)
    )
    day = result["rows"][0]
    assert day["household_hall_scan_count"] == 1
    assert day["new_registration_count"] == 0


def test_source_hash_changes_even_when_aggregate_metrics_are_equal():
    first = aggregate_rows(
        "peace",
        [_peace("110101199001010015", "张三", "常口", "2026-08-18 08:00:00")],
        date(2026, 8, 18),
        date(2026, 8, 18),
    )
    second = aggregate_rows(
        "peace",
        [_peace("110101199001010015", "李四", "常口", "2026-08-18 08:00:00")],
        date(2026, 8, 18),
        date(2026, 8, 18),
    )
    assert first["rows"] == second["rows"]
    assert first["source_hash"] != second["source_hash"]


def test_peace_summary_uses_fullchain_registration_counts_when_supplied():
    result = aggregate_rows(
        "peace",
        [_peace("110101199001010015", "张三", "流口未登记", "2026-08-18 08:00:00")],
        date(2026, 8, 18), date(2026, 8, 18),
        new_registration_counts={date(2026, 8, 18): 7},
    )
    assert result["rows"][0]["new_registration_count"] == 7


def test_peace_total_recalculates_registration_rate_without_estimate_fields():
    total = _total("peace", [
        {
            "raw_count": 100,
            "total_people": 80,
            "instruction_count": 20,
            "new_registration_count": 2,
        },
        {
            "raw_count": 200,
            "total_people": 120,
            "instruction_count": 30,
            "new_registration_count": 3,
        },
    ])
    assert total["new_registration_count"] == 5
    assert total["effective_scan_rate"] == 0.025
    assert "new_registration_estimate_ratio" not in total
    assert "new_registration_estimated" not in total


@pytest.mark.asyncio
async def test_fullchain_registration_count_uses_created_date_and_only_safe_fields():
    connection = FakeConnection()
    connection.fullchain_created_times = [
        "2026-08-18 08:00:00",
        "2026-08-18T09:00:00Z",
        "2026-08-19 10:00:00",
        "not-a-date",
    ]
    counts = await count_fullchain_registrations(
        connection, date(2026, 8, 18), date(2026, 8, 18)
    )
    assert counts == {date(2026, 8, 18): 2}
    sql = next(item for item in connection.executed_sql if "t_fullchain" in item)
    assert "SELECT `创建时间`" in sql
    assert "核查结果" in sql
    assert "创建时间" in sql
    assert "身份证" not in sql
    assert "手机号" not in sql


@pytest.mark.asyncio
async def test_fullchain_registration_count_failure_is_safe():
    connection = FakeConnection()
    connection.fullchain_query_error = True
    with pytest.raises(CodeSummaryError, match="暂时无法读取"):
        await count_fullchain_registrations(
            connection, date(2026, 8, 18), date(2026, 8, 18)
        )


def test_manager_summary_counts_unique_accounts_and_instruction_states():
    rows = [
        {
            "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
            "population": "流口已注销", "comparisonTime": "2026-08-18 08:00:00",
            "updateDate": "2026-08-18 08:00:00", "id": "1", "pcsdm": "320584710000", "pcsname": "滨湖新城派出所",
        },
        {
            "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
            "population": "流口已登记", "comparisonTime": "2026-08-18 09:00:00",
            "updateDate": "2026-08-18 09:00:00", "id": "2", "pcsdm": "320584710000", "pcsname": "滨湖新城派出所",
        },
        {
            "zhUserIdCard": "110101199001010023", "gjUserName": "管家乙",
            "population": "流口未登记", "comparisonTime": "2026-08-18 10:00:00",
            "updateDate": "2026-08-18 10:00:00", "id": "3", "pcsdm": "320584710000", "pcsname": "滨湖新城派出所",
        },
    ]
    result = aggregate_rows("manager", rows, date(2026, 8, 18), date(2026, 8, 18))
    day = result["rows"][0]
    assert day["total_people"] == 2
    assert day["active_accounts"] == 2
    assert day["instruction_count"] == 1
    assert day["duplicate_removed_count"] == 1


def test_manager_summary_counts_address_change_as_an_instruction():
    row = {
        "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
        "population": "地址待变更", "comparisonTime": "2026-08-18 08:00:00",
        "updateDate": "2026-08-18 08:00:00", "id": "1",
        "pcsname": "滨湖新城派出所",
    }

    result = aggregate_rows("manager", [row], date(2026, 8, 18), date(2026, 8, 18))

    assert result["rows"][0]["instruction_count"] == 1


def test_invalid_identity_is_excluded_without_failing_the_day():
    result = aggregate_rows(
        "peace",
        [_peace("invalid", "未知", "流口未登记", "2026-08-18 08:00:00")],
        date(2026, 8, 18), date(2026, 8, 18),
    )
    assert result["rows"][0]["total_people"] == 0
    assert result["rows"][0]["excluded_identity_count"] == 1


def test_invalid_source_time_is_skipped_and_reported_without_failing_valid_rows():
    valid = {
        "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
        "population": "流口已登记", "comparisonTime": "2026-08-18 08:00:00",
        "updateDate": "2026-08-18 08:00:00", "id": "1",
        "pcsname": "滨湖新城派出所",
    }
    invalid = {
        **valid,
        "zhUserIdCard": "110101199001010023",
        "comparisonTime": None,
        "id": "2",
    }

    result = aggregate_rows(
        "manager", [valid, invalid], date(2026, 8, 18), date(2026, 8, 18)
    )

    assert result["raw_count"] == 2
    assert result["valid_count"] == 1
    assert result["invalid_time_count"] == 1
    assert result["rows"][0]["total_people"] == 1


def test_all_invalid_source_times_still_stop_the_batch():
    row = {
        "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
        "population": "流口已登记", "comparisonTime": "",
        "updateDate": "", "id": "1", "pcsname": "滨湖新城派出所",
    }

    with pytest.raises(CodeSummaryError, match="全部不是有效时间"):
        aggregate_rows("manager", [row], date(2026, 8, 18), date(2026, 8, 18))


def test_scheduled_aggregation_skips_and_counts_out_of_range_rows():
    in_range = {
        "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
        "population": "流口已登记", "comparisonTime": "2026-08-18 08:00:00",
        "updateDate": "2026-08-18 08:00:00", "id": "1",
        "pcsname": "滨湖新城派出所",
    }
    out_of_range = {
        **in_range,
        "zhUserIdCard": "110101199001010023",
        "comparisonTime": "2026-08-19 08:00:00",
        "id": "2",
    }

    with pytest.raises(CodeSummaryError, match="超出请求日期范围"):
        aggregate_rows("manager", [in_range, out_of_range], date(2026, 8, 18), date(2026, 8, 18))

    result = aggregate_rows(
        "manager", [in_range, out_of_range], date(2026, 8, 18), date(2026, 8, 18),
        skip_out_of_range=True,
    )

    assert result["raw_count"] == 2
    assert result["in_range_raw_count"] == 1
    assert result["out_of_range_count"] == 1
    assert result["valid_count"] == 1


def test_code_summary_source_quality_count_is_safe_to_expose():
    row = {
        "zhUserIdCard": "110101199001010015", "gjUserName": "管家甲",
        "population": "流口已登记", "comparisonTime": "2026-08-18 08:00:00",
        "updateDate": "2026-08-18 08:00:00", "id": "1",
        "pcsname": "滨湖新城派出所",
    }
    result = aggregate_rows(
        "manager",
        [row],
        date(2026, 8, 18),
        date(2026, 8, 18),
    )
    assert result["invalid_time_count"] == 0


def test_run_summary_exposes_only_safe_quality_counters():
    assert _json_value('{"invalid_time_count":1,"raw_count":25}') == {
        "invalid_time_count": 1,
        "raw_count": 25,
    }
    assert _json_value("not-json") == {}


def test_empty_response_creates_zero_rows_for_each_requested_day():
    result = aggregate_rows(
        "peace", [], date(2026, 8, 17), date(2026, 8, 18)
    )
    assert [row["date"] for row in result["rows"]] == ["2026-08-17", "2026-08-18"]
    assert all(row["raw_count"] == 0 for row in result["rows"])
    assert all(row["total_people"] == 0 for row in result["rows"])


def test_date_range_rejects_more_than_31_days():
    with pytest.raises(ValidationError):
        DateRangeRequest(start_date=date(2026, 7, 1), end_date=date(2026, 8, 1))


def test_routes_use_separate_view_and_fetch_permissions():
    dependencies = {
        route.path: {dependency.call.__name__ for dependency in route.dependant.dependencies}
        for route in router.routes
    }
    assert "require_visit_source_manage" in dependencies["/api/code-summaries/fetch"]
    assert "require_visit_source_manage" in dependencies["/api/code-summaries/imports/{source}"]
    assert "require_visit_summary_view" in dependencies["/api/code-summaries/search"]
    assert "require_visit_summary_view" in dependencies["/api/code-summaries/locations/search"]
    assert "require_code_summary_manage" in dependencies["/api/code-summaries/locations/classifications"]
    assert "require_code_summary_manage" in dependencies["/api/code-summaries/locations/recompute"]


@pytest.mark.asyncio
async def test_duplicate_fetch_increments_daily_snapshot_version():
    connection = FakeConnection()
    payload = DateRangeRequest(start_date=date(2026, 8, 18), end_date=date(2026, 8, 18))
    result = aggregate_rows("peace", [], payload.start_date, payload.end_date)

    await _commit_source(connection, source="peace", user_id=1, payload=payload, result=result)
    await _commit_source(connection, source="peace", user_id=1, payload=payload, result=result)

    assert [item[2] for item in connection.snapshots] == [1, 2]
    assert connection.commit_count == 2
    assert connection.rollback_count == 0


@pytest.mark.asyncio
async def test_failed_source_run_is_committed_without_snapshot():
    connection = FakeConnection()
    payload = DateRangeRequest(start_date=date(2026, 8, 18), end_date=date(2026, 8, 18))

    run_id = await _insert_failed_run(
        connection,
        source="manager",
        user_id=1,
        payload=payload,
        error=CodeSummaryError("timeout", "旧平台码数据请求超时"),
    )

    assert run_id == 1
    assert connection.commit_count == 1
    assert connection.snapshots == []


PEACE_HEADERS = ["身份证号", "比对时间", "采集位置", "人员类型", "机构名称"]


def code_workbook(rows, headers=PEACE_HEADERS):
    book = Workbook()
    if headers is not None:
        book.active.append(headers)
    for row in rows:
        book.active.append(row)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


@pytest.mark.parametrize("case", [
    (b"invalid xlsx", "invalid_workbook"),
    (code_workbook([]), "empty_workbook"),
    (code_workbook([], ["身份证号"]), "missing_header"),
    (code_workbook([], [*PEACE_HEADERS, "idCard"]), "duplicate_header"),
    (code_workbook([["000000200001010013", "=NOW()", "合成地点", "", "合成机构"]]), "formula_cell"),
], ids=lambda case: case[1])
def test_peace_workbook_rejects_invalid_input(case):
    content, error_code = case
    with pytest.raises(CodeSummaryError) as exc:
        read_code_summary_workbook("peace", content)
    assert exc.value.code == error_code


def test_peace_workbook_skips_invalid_values_once_per_row():
    day = datetime(2026, 8, 18, 9)
    station = settings.VISIT_SOURCE_POLICE_NAME
    good = ["000000200001010013", day, "合成地点", "", station]
    workbook = read_code_summary_workbook("peace", code_workbook([
        ["000000200001000013", "无效时间", "合成地点", "", station],
        [0, day, "合成地点", "", station],
        [good[0], "2026-08-18", *good[2:]],
        [good[0], day, "合" * 256, "", station],
        [None],
        good,
    ]))
    assert workbook.invalid_count == 4
    assert [row["idCard"] for row in workbook.rows] == [good[0]]


@pytest.mark.asyncio
async def test_all_invalid_workbook_leaves_existing_summary_untouched():
    day = date(2026, 8, 18)
    station = settings.VISIT_SOURCE_POLICE_NAME
    content = code_workbook([["000000200001000013", "2026-08-18 09:00:00", "合成地点", "", station]])
    conn = FakeConnection()
    conn.versions["peace", day] = 3
    with pytest.raises(HTTPException) as exc:
        await import_code_summary("peace", UploadFile(BytesIO(content), filename="synthetic.xlsx"),
                                  Request({"type": "http", "headers": []}), {"id": 1}, conn)
    assert exc.value.status_code == 400
    assert "无效 1 条" in exc.value.detail
    assert conn.versions == {("peace", day): 3}
    assert not conn.executed_sql


@pytest.mark.asyncio
async def test_peace_file_import_appends_only_covered_days_and_audits_counts(monkeypatch):
    from config import settings
    from routers import code_summaries

    async def directories(conn):
        return set(), {"合成测试场所"}

    async def labels(conn, source):
        return {}

    monkeypatch.setattr(code_summaries, "_directories", directories)
    monkeypatch.setattr(code_summaries, "_manual_location_labels", labels)
    conn = FakeConnection()
    absent_date = date(2026, 8, 19)
    conn.versions["peace", absent_date] = 3
    station = settings.VISIT_SOURCE_POLICE_NAME
    rows = [
        ["000000200001010013", datetime(2026, 8, 18, 9), "合成测试场所", "", station],
        ["000000200001010013", "2026-08-18 10:00:00", "合成测试场所", "流口未登记", station],
        ["000000200001000013", datetime(2026, 8, 19, 9), "合成测试场所", "", station],
        ["000000200001010021", datetime(2026, 8, 20, 9), "合成测试场所", "", station],
    ]
    request = Request({"type": "http", "headers": []})
    user = {"id": 1}
    bad_file = UploadFile(BytesIO(code_workbook([rows[0], [*rows[2][:-1], "其他单位"]])), filename="synthetic.xlsx")
    with pytest.raises(HTTPException) as exc:
        await import_code_summary("peace", bad_file, request, user, conn)
    assert exc.value.status_code == 400
    assert "不属于" in exc.value.detail
    assert conn.commit_count == 0
    assert not conn.snapshots

    file = UploadFile(BytesIO(code_workbook(rows)), filename="synthetic.xlsx")
    result = await import_code_summary("peace", file, request, user, conn)
    assert result == {
        "run_id": 1, "status": "warning", "start_date": "2026-08-18", "end_date": "2026-08-20",
        "days": 2, "raw_count": 4, "valid_count": 2, "duplicate_count": 1, "unclassified_count": 0,
        "invalid_count": 1,
    }
    assert conn.run_params[5] == "file:xlsx"
    summary = json.loads(conn.run_params[13])
    assert summary["invalid_count"] == 1
    assert rows[2][0] not in conn.run_params[13]
    assert conn.versions["peace", absent_date] == 3
    assert [snapshot[1] for snapshot in conn.snapshots] == [date(2026, 8, 18), date(2026, 8, 20)]
    assert any(sql.startswith("INSERT INTO _admin_audit_log") for sql in conn.executed_sql)
    assert conn.begin_count == conn.commit_count == 1
    assert file.file.closed


@pytest.mark.parametrize("with_blank_row", [False, True])
def test_peace_window_export_accepts_original_headers(with_blank_row):
    from config import settings

    headers = [
        "姓名", "身份证", "手机号", "居住地址", "出租屋编号", "暂住地址",
        "采集窗口", "所属单位", "采集时间", "登记情况", "更新时间", "服务处所",
        "是否自主申报", "数据来源", "核查结果", "备注", "核查时间",
    ]
    station = settings.VISIT_SOURCE_POLICE_NAME
    row = [
        "合成姓名", "000000200001010013", "合成联系方式", "合成居住地址", None, None,
        "滨湖所接警大厅", station, "2026-08-18 09:00:00", "流口未登记", "2026-08-18 10:00:00",
        None, None, "微信", "未核查", None, None,
    ]
    if with_blank_row:
        headers[1] = "\ufeff 身份证\u3000"
        headers[6] = "采集\n窗口"
        content = code_workbook([[None], headers, row], headers=None)
    else:
        content = code_workbook([row], headers)
    assert read_code_summary_workbook("peace", content).rows == [{
        "idCard": row[1], "location": "滨湖所接警大厅", "jgmc": station,
        "comparisonTime": datetime(2026, 8, 18, 9), "population": "流口未登记",
        "updateDate": datetime(2026, 8, 18, 10),
    }]


@pytest.mark.parametrize("source_channel", ["微信", "", "合成渠道"])
def test_peace_window_export_includes_first_row_and_only_import_fields(source_channel):
    from config import settings

    station = settings.VISIT_SOURCE_POLICE_NAME
    raw_row = [
        "合成姓名", "000000200001010013", "合成联系方式", "合成居住地址", "", "",
        "滨湖所接警大厅", station, "2026-08-18 09:00:00", "流口未登记",
        "", "", "合成标志", source_channel, "未核查", "合成备注", "2026-08-18 12:00:00",
    ]
    second = [*raw_row]
    second[2] = "合成联系方式二"
    second[8] = "2026-08-18 10:00:00"
    content = code_workbook([raw_row, second], headers=None)
    rows = read_code_summary_workbook("peace", content).rows
    assert len(rows) == 2
    assert rows[0] == {
        "idCard": raw_row[1], "location": "滨湖所接警大厅", "jgmc": station,
        "comparisonTime": datetime(2026, 8, 18, 9), "population": "流口未登记",
    }
    day = date(2026, 8, 18)
    result = aggregate_rows("peace", rows, day, day)
    assert result["rows"][0]["dispatch_hall_scan_count"] == 1
    assert result["duplicate_count"] == 1
    assert result["location_counts"][0]["display_name"] == "滨湖所接警大厅"

    with pytest.raises(CodeSummaryError, match="无效 1 条"):
        read_code_summary_workbook("peace", code_workbook([[*raw_row[:8], "坏时间", *raw_row[9:]]], headers=None))
    bad_identity = [raw_row[0], "不完整证件", *raw_row[2:]]
    mixed = read_code_summary_workbook("peace", code_workbook([[None], bad_identity, raw_row], headers=None))
    assert mixed.invalid_count == len(mixed.rows) == 1
    with pytest.raises(CodeSummaryError) as exc:
        read_code_summary_workbook("manager", content)
    assert exc.value.code == "missing_header"
    shifted_row = ["前置列", *second]
    with pytest.raises(CodeSummaryError) as exc:
        read_code_summary_workbook("peace", code_workbook([raw_row, shifted_row], headers=None))
    assert exc.value.code == "invalid_export_layout"


@pytest.mark.parametrize("original_export", [False, True], ids=["custom-headers", "original-export"])
@pytest.mark.asyncio
async def test_manager_file_import_uses_manager_aggregation_and_preserves_peace_versions(original_export):
    from config import settings

    station = settings.VISIT_SOURCE_POLICE_NAME
    headers = ["住户身份证号", "比对时间", "管家姓名", "人员类型", "派出所名称"]
    rows = [
        ["000000200001010013", "2026-08-18 09:00:00", "合成管家甲", "流口已登记", station],
        ["000000200001010013", "2026-08-18 10:00:00", "合成管家乙", "流口未登记", station],
        ["000000200001010021", "2026-08-18 11:00:00", "合成管家乙", "流口已登记", station],
        ["000000200001000013", "2026-08-18 12:00:00", "合成管家乙", "流口已登记", station],
    ]
    if original_export:
        headers = [
            "住户姓名", "住户联系方式", "住户身份证", "地址", "住户类型", "采集管家", "采集时间",
            "注册单位", "所属派出所", "登记情况", "更新时间", "出租屋编号", "服务处所", "是否自主申报",
        ]
        rows = [
            ["合成姓名", None, identity, "合成地址", "合成住户类型", manager, collected_at,
             "合成注册单位", station, status, "2026-08-18 12:00:00", None, None, "否"]
            for identity, collected_at, manager, status, station in rows
        ]
        with pytest.raises(CodeSummaryError) as exc:
            read_code_summary_workbook("peace", code_workbook(rows, headers))
        assert exc.value.code == "missing_header"
    conn = FakeConnection()
    day = date(2026, 8, 18)
    conn.versions["peace", day] = 3
    conn.fullchain_query_error = True
    request = Request({"type": "http", "headers": []})
    file = UploadFile(BytesIO(code_workbook(rows, headers)), filename="synthetic.xlsx")
    result = await import_code_summary("manager", file, request, {"id": 1}, conn)
    assert result["raw_count"] == 4
    assert result["status"] == "warning"
    assert result["invalid_count"] == 1
    assert result["valid_count"] == 2
    assert result["duplicate_count"] == 1
    assert conn.versions == {("peace", day): 3, ("manager", day): 1}
    snapshot, = conn.snapshots
    assert snapshot[0] == "manager"
    assert snapshot[11:14] == (1, 1, 0)  # Active accounts, instructions, new registrations.
    assert conn.run_params[5] == "file:xlsx"
    assert conn.begin_count == conn.commit_count == 1
    assert file.file.closed
