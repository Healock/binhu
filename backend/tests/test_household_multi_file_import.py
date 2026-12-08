from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from openpyxl import Workbook

from tests.test_household_cancellation_status import Connection
from routers import registry_extended as extended
from services.registry_import import _source_datetime, classify_household_file_rows


def upload(name, *, number="H1", address="合成路1号", kind="个人租赁", status=None, empty=False):
    book = Workbook()
    book.active.append(["出租屋地址", "住房类型", "社区名称", "户号", *(["是否注销"] if status is not None else [])])
    if not empty:
        book.active.append([address, kind, "合成社区", number, *([status] if status is not None else [])])
    result = BytesIO()
    book.save(result)
    return UploadFile(filename=name, file=BytesIO(result.getvalue()))


@pytest.fixture
def capture(monkeypatch):
    mock = AsyncMock(return_value={"batch_id": 1})
    monkeypatch.setattr(extended, "_preview_household_rows", mock)
    return mock


@pytest.mark.asyncio
async def test_ten_type_state_groups_are_one_batch_with_provenance(capture):
    files, options = [], []
    for kind in ["个人租赁", "单位租赁", "自购房屋", "借住", "其他"]:
        for state in ["cancelled", "not_cancelled"]:
            index = len(files) + 1
            files.append(upload(f"synthetic-{index}.xlsx", number=f"H{index}", address=f"合成路{index}号", kind=kind))
            options.append({"housing_type": kind, "household_status": state, "expected_count": 1})
    await extended.preview_household_files(None, files, json.dumps(options), {"id": 7}, None)
    _, rows, classified, _, _, _, _, summary = capture.call_args.args
    assert summary["file_count"] == 10 and summary["unique_household_count"] == 10
    assert summary["household_status_counts"] == {"cancelled": 5, "not_cancelled": 5, "unknown": 0}
    assert classified["normal_count"] == 10 and classified["issue_count"] == 0
    assert len({extended._household_source_ref(row) for row in rows}) == 10
    assert all(row["source_filter"] and len(row["source_file_sha256"]) == 64 for row in rows)
    assert classified["rows"][0]["housing_type"] == "个人出租"
    assert classified["rows"][0]["source_housing_type"] == "个人租赁"


@pytest.mark.asyncio
async def test_single_standard_file_preview_uses_table_values_and_summary(capture):
    await extended.preview_household_import(None, upload("standard.xlsx", kind="个人租赁", status="未注销"), {"id": 7}, None)
    _, rows, classified, _, _, _, _, summary = capture.call_args.args
    assert summary["file_count"] == 1
    assert summary["files"][0]["file_name"] == "standard.xlsx"
    assert summary["household_status_counts"] == {"cancelled": 0, "not_cancelled": 1, "unknown": 0}
    assert classified["normal_count"] == 1
    assert rows[0]["source_file"] == "standard.xlsx"
    assert len(rows[0]["source_file_sha256"]) == 64
    assert rows[0]["household_status"] == "未注销"


@pytest.mark.asyncio
async def test_single_household_preview_rejects_non_xlsx(capture):
    with pytest.raises(HTTPException) as error:
        await extended.preview_household_import(None, upload("standard.xls"), {"id": 7}, None)
    assert error.value.status_code == 422
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_household_preview_bounds_upload_read_before_rejecting(monkeypatch, capture):
    class ReadSpy(BytesIO):
        requested_size = None

        def read(self, size=-1):
            self.requested_size = size
            return b"x" * size

    monkeypatch.setattr(extended, "HOUSEHOLD_IMPORT_MAX_BYTES", 8)
    monkeypatch.setattr(extended, "_parse_household_workbook", lambda *_args, **_kwargs: pytest.fail("oversized file must not be parsed"))
    source = ReadSpy()
    file = UploadFile(filename="standard.xlsx", file=source)

    with pytest.raises(HTTPException) as error:
        await extended.preview_household_import(None, file, {"id": 7}, object())

    assert error.value.status_code == 413
    assert source.requested_size == 9
    capture.assert_not_awaited()


def test_household_parser_stops_when_row_limit_is_exceeded():
    with pytest.raises(HTTPException) as error:
        extended._parse_household_workbook(
            upload("standard.xlsx", number="H1").file.getvalue(),
            max_rows=0,
        )
    assert error.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("field,option", [("housing_type", "借住"), ("household_status", "not_cancelled"), ("expected_count", 30001)])
async def test_mislabeled_or_truncated_file_is_rejected_before_database(capture, field, option):
    with pytest.raises(HTTPException) as error:
        await extended.preview_household_files(None, [upload("synthetic.xlsx", status="是")], json.dumps([{field: option}]), {"id": 7}, None)
    assert error.value.status_code == 422
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_yes_no_headers_and_empty_groups(capture):
    await extended.preview_household_files(None, [upload("yes.xlsx", status="是"), upload("empty.xlsx", empty=True)],
                                           json.dumps([{}, {"household_status": "not_cancelled", "expected_count": 0}]), {"id": 7}, None)
    summary = capture.call_args.args[-1]
    assert summary["files"][1]["total_count"] == 0
    assert summary["household_status_counts"]["cancelled"] == 1


@pytest.mark.asyncio
async def test_input_limits_and_invalid_options(capture):
    for files, options in [([], "[]"), ([upload("synthetic.xlsx")] * 11, "[]"), ([upload("synthetic.xlsx")], "{}"),
                           ([upload("synthetic.xlsx")], '[{"household_status":"wrong"}]')]:
        with pytest.raises(HTTPException) as error:
            await extended.preview_household_files(None, files, options, {"id": 7}, None)
        assert error.value.status_code == 422
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_reordered_files_keep_same_batch_identity_but_state_changes_do_not(capture):
    contents = []
    workbooks = {i: await upload(f"synthetic-{i}.xlsx", number=f"H{i}", address=f"合成路{i}号").read() for i in [1, 2]}
    for state, order in [("cancelled", [1, 2]), ("cancelled", [2, 1]), ("not_cancelled", [1, 2])]:
        files = [UploadFile(filename=f"synthetic-{i}.xlsx", file=BytesIO(workbooks[i])) for i in order]
        await extended.preview_household_files(None, files, json.dumps([{"household_status": state}] * 2), {"id": 7}, None)
        contents.append(capture.call_args.args[3])
    assert contents[0] == contents[1] and contents[0] != contents[2]


def row(ref, **changes):
    return {"house_no": "H1", "community": "合成社区", "address": "合成路1号", "housing_type": "个人出租",
            "household_status": "已注销", "source_row": 2, "import_source_ref": ref, **changes}


def test_identical_household_is_suppressed_but_sources_are_preserved():
    result = classify_household_file_rows([row("a"), row("b")])
    assert result["normal_count"] == 1 and result["duplicate_row_count"] == 1
    assert len(result["rows"]) == 2 and result["issue_count"] == 0
    assert result["rows"][1]["import_skip"] == "identical_household"


@pytest.mark.parametrize("changes", [{"household_status": "未注销"}, {"housing_type": "借住"}])
def test_conflicting_household_cannot_overwrite_in_upload_order(changes):
    result = classify_household_file_rows([row("a"), row("b", **changes)])
    assert result["normal_count"] == 0
    assert {item["payload"]["import_source_ref"] for item in result["issues"]} == {"a", "b"}


def test_newer_timestamp_wins_for_same_household_and_address():
    older = row("a", updated_at="2026-01-01T09:00:00")
    newer = row("b", updated_at="2026-01-02T09:00:00", household_status="未注销")
    result = classify_household_file_rows([older, newer])
    assert result["normal_count"] == 1 and result["issue_count"] == 0
    assert result["normal_rows"][0]["import_source_ref"] == "b"
    assert older["import_skip"] == "superseded_household_snapshot"
    assert older["import_duplicate_of"] == "b"


def test_same_timestamp_conflicting_household_snapshots_remain_reviewable():
    result = classify_household_file_rows([
        row("a", updated_at="2026-01-01T09:00:00"),
        row("b", updated_at="2026-01-01T09:00:00", household_status="未注销"),
    ])
    assert result["normal_count"] == 0 and result["issue_count"] == 2


def test_household_number_reuse_at_a_different_address_is_not_a_duplicate():
    result = classify_household_file_rows([
        row("a", updated_at="2026-01-01T09:00:00"),
        row("b", address="合成路2号", updated_at="2026-02-01T09:00:00", household_status="未注销"),
    ])
    assert result["normal_count"] == 2 and result["issue_count"] == 0


def test_source_update_time_normalizes_timezone_before_comparison():
    assert _source_datetime("2026/01/01 09:00:00+08:00") == _source_datetime("2026-01-01T01:00:00Z")


def test_distinct_household_ids_without_lineage_require_review():
    result = classify_household_file_rows([row("a"), row("b", house_no="H2")])
    assert result["normal_count"] == 0 and result["issue_count"] == 2


def test_different_unknown_codes_and_missing_status_are_not_identical_sources():
    result = classify_household_file_rows([row("a", household_status="0"), row("b", household_status="1")])
    assert result["normal_count"] == 0 and result["duplicate_row_count"] == 0
    absent = row("a")
    del absent["household_status"]
    result = classify_household_file_rows([absent, row("b", household_status="")])
    assert result["normal_count"] == 0 and result["duplicate_row_count"] == 0


def test_full_66267_synthetic_rows_keep_cancellation_counts_and_no_conflicts():
    rows = [row(f"source-{i}", house_no=f"H{i}", address=f"合成路{i}号",
                household_status="已注销" if i < 28104 else "未注销") for i in range(66267)]
    result = classify_household_file_rows(rows)
    assert result["normal_count"] == 66267 and result["issue_count"] == 0
    assert sum(item["household_status"] == "已注销" for item in result["normal_rows"]) == 28104
    assert sum(item["household_status"] == "未注销" for item in result["normal_rows"]) == 38163


@pytest.mark.asyncio
async def test_unknown_source_code_cannot_be_overwritten_by_declared_state(capture):
    with pytest.raises(HTTPException) as error:
        await extended.preview_household_files(None, [upload("synthetic.xlsx", status="1")],
                                               '[{"household_status":"cancelled"}]', {"id": 7}, None)
    assert error.value.status_code == 422
    capture.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_status_counts_keep_distinct_households_at_one_address(capture):
    await extended.preview_household_files(None, [upload("yes.xlsx", status="是"), upload("no.xlsx", number="H2", status="否")],
                                           "[{},{}]", {"id": 7}, None)
    summary = capture.call_args.args[-1]
    assert summary["household_status_counts"] == {"cancelled": 1, "not_cancelled": 1, "unknown": 0}
    assert summary["importable_status_counts"] == {"cancelled": 1, "not_cancelled": 1, "unknown": 0}


@pytest.mark.asyncio
async def test_preview_sources_and_issues_commit_together_and_roll_back_on_failure(monkeypatch):
    conn = Connection()
    conn.lastrowid = 123
    conn.fetchone = AsyncMock(return_value=None)
    monkeypatch.setattr(extended, "record_admin_audit", AsyncMock())
    monkeypatch.setattr(extended, "request_audit_fields", lambda *_: {})
    source_rows = [row("file-a:2"), row("file-b:2", household_status="未注销")]
    classified = classify_household_file_rows(source_rows)
    result = await extended._preview_household_rows(None, source_rows, classified, "a" * 64, "synthetic-files", {"id": 7}, conn, {"file_count": 2})
    assert conn.committed and result["batch_id"] == 123 and result["file_count"] == 2
    saved = next(values for sql, values in conn.calls if sql.startswith("INSERT INTO registry_source_records"))
    assert {values[1] for values in saved} == {"file-a:2", "file-b:2"}
    issue_rows = next(values for sql, values in conn.calls if sql.startswith("INSERT INTO registry_import_issues"))
    assert len(issue_rows) == 2
    assert not any("INSERT INTO registry_properties" in sql for sql, _ in conn.calls)

    broken = Connection()
    broken.lastrowid = 124
    broken.fetchone = AsyncMock(return_value=None)
    monkeypatch.setattr(extended, "_bulk_insert_import_issues", AsyncMock(side_effect=RuntimeError("synthetic failure")))
    with pytest.raises(RuntimeError):
        await extended._preview_household_rows(None, source_rows, classified, "b" * 64, "synthetic-files", {"id": 7}, broken)
    assert broken.rolled_back and not broken.committed


def test_multi_file_route_has_same_import_permission_as_single_file():
    for path in ["/api/registry/imports/households/preview", "/api/registry/imports/households/files/preview"]:
        route = next(route for route in extended.router.routes if route.path == path)
        dependency = next(dep.call for dep in route.dependant.dependencies if dep.name == "user")
        assert "registry.import.manage" in str([cell.cell_contents for cell in dependency.__closure__])


class IdentityConnection(Connection):
    def __init__(self, *, sources, properties=(), newer_ids=(), previous_count=0, pending_issues=()):
        super().__init__()
        self.sources = sources
        self.properties = properties
        self.newer_ids = newer_ids
        self.previous_count = previous_count
        self.pending_issues = pending_issues

    async def fetchone(self):
        if self.sql.startswith("SELECT status, imported_count FROM"):
            return ("partially_imported" if self.previous_count else "preview", self.previous_count)
        return await super().fetchone()

    async def fetchall(self):
        if self.sql.startswith("SELECT id, source_ref, payload_json"):
            return [(index, f"source-{index}", json.dumps(payload)) for index, payload, entity_id in self.sources
                    if entity_id is None or "entity_id IS NULL" not in self.sql]
        if self.sql.startswith("SELECT source_ref, issue_type, reason FROM registry_import_issues"):
            return list(self.pending_issues)
        if self.sql.startswith("SELECT id, community_id, street"):
            return self.properties
        if self.sql.startswith("SELECT DISTINCT entity_id"):
            return [(item,) for item in self.newer_ids]
        if self.sql.startswith("SELECT id, source_ref FROM registry_properties"):
            return [(100 + index, f"source-{index}")
                    for index, payload, entity_id in self.sources if entity_id is None]
        return []


def existing_property(identifier=42, *, number="H1", address="合成路1号", updated_at=None, status="已注销"):
    return (identifier, 8, "", address, "", "", extended.normalize_address(address), number,
            updated_at, "个人出租", "", status)


def test_same_address_cancellation_history_and_cross_community_are_normal():
    result = classify_household_file_rows([
        row("a", updated_at="2020-01-01"), row("b", house_no="H2", household_status="未注销", updated_at="2026-01-01"),
        row("c", community="另一合成社区"),
    ])
    assert result["normal_count"] == 2 and result["issue_count"] == 0
    assert result["duplicate_row_count"] == 1
    assert [item["household_status"] for item in result["normal_rows"]] == ["未注销", "已注销"]


def test_five_household_conflicts_count_ten_rows_once():
    sources = [row(str(i), house_no=f"H{i}", address=f"合成路{i}号") for i in range(200)]
    sources += [row(f"conflict-{i}", house_no=f"H{i}", address=f"合成路{i}号", household_status="未注销") for i in range(5)]
    result = classify_household_file_rows(sources)
    assert result["issue_count"] == len(result["issues"]) == 10
    assert result["normal_count"] == 195 and result["duplicate_groups"] == 5


def test_missing_household_number_at_shared_address_is_not_auto_associated():
    result = classify_household_file_rows([row("a"), row("b", house_no="")])
    assert result["normal_count"] == 1 and result["issue_count"] == 1
    assert result["issues"][0]["payload"]["import_source_ref"] == "b"
