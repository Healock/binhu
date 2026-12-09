"""Synthetic full snapshot confirmation and rollback cases."""
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from routers import registry_extended as router
from services.registry_import import classify_household_snapshot_rows
from tests.test_household_cancellation_status import Connection


def source(ref, number, *, address="合成路1号", status="已注销", community="合成社区", updated_at=None):
    return {"import_source_ref": ref, "community": community, "address": address,
            "house_no": number, "housing_type": "个人租赁", "household_status": status,
            "updated_at": updated_at}


def test_all_cancelled_and_unique_active_with_older_timestamp_are_valid():
    rows = [source("a", "SYN-1", updated_at="2026-01-02"),
            source("b", "SYN-2", updated_at="2026-01-01")]
    result = classify_household_snapshot_rows(rows)
    assert result["normal_count"] == 2 and result["issue_count"] == 0
    assert all(row["housing_type"] == "个人出租" for row in result["normal_rows"])
    rows[1]["household_status"] = "未注销"
    assert classify_household_snapshot_rows(rows)["normal_count"] == 2


def test_same_number_at_equally_recent_addresses_is_a_source_conflict():
    rows = [source("a", "SYN-1", updated_at="2026-01-02"),
            source("b", "SYN-1", address="合成路2号", updated_at="2026-01-02"),
            source("c", "SYN-2")]
    result = classify_household_snapshot_rows(rows)
    assert [row["import_source_ref"] for row in result["normal_rows"]] == ["c"]
    assert {issue["payload"]["import_source_ref"] for issue in result["issues"]} == {"a", "b"}
    rows[1]["updated_at"] = "2026-01-03"
    result = classify_household_snapshot_rows(rows)
    assert rows[0]["import_duplicate_of"] == "b"
    assert result["normal_count"] == 2 and result["issue_count"] == 0


class SnapshotConnection(Connection):
    def __init__(self, rows, *, properties=(), latest=9, confirmed=True, published=False, fail=False):
        super().__init__()
        self.rows = rows
        self.properties = properties
        self.latest = latest
        self.confirmed = confirmed
        self.published = published
        self.fail = fail
        self.locked = False
        self.inserted_refs = []

    async def execute(self, sql, params=()):
        await super().execute(sql, params)
        self.rowcount = 0
        if sql.startswith("SELECT GET_LOCK"):
            self.locked = True
        if sql.startswith("SELECT RELEASE_LOCK"):
            self.locked = False
        if sql.startswith("INSERT INTO registry_properties "):
            self.inserted_refs.extend(row[8] for row in params)
        if sql.startswith("UPDATE registry_properties p LEFT JOIN"):
            assert self.locked
            self.rowcount = 1
            if self.fail:
                raise RuntimeError("synthetic failure")

    async def fetchone(self):
        if self.sql.startswith("SELECT status,household_replace_confirmed"):
            return ("imported" if self.published else "preview", self.confirmed)
        if self.sql.startswith("SELECT MAX(id)"):
            return (self.latest,)
        return await super().fetchone()

    async def fetchall(self):
        if self.sql.startswith("SELECT id,source_ref,payload_json"):
            return [(i, row["import_source_ref"], json.dumps(row)) for i, row in enumerate(self.rows, 1)]
        if self.sql.startswith("SELECT id,community_id,source_house_no"):
            return self.properties
        if self.sql.startswith("SELECT id, source_ref FROM registry_properties"):
            return [(100 + i, ref) for i, ref in enumerate(self.inserted_refs, 1)]
        return []


@pytest.fixture(autouse=True)
def import_dependencies(monkeypatch):
    monkeypatch.setattr(router, "_household_import_community", AsyncMock(return_value=(8, "合成社区")))
    monkeypatch.setattr(router, "record_admin_audit", AsyncMock())


@pytest.mark.asyncio
async def test_publish_preserves_exact_id_keeps_same_address_registrations_and_retires_missing():
    conn = SnapshotConnection([
        source("keep", "SYN-1", status="未注销", updated_at="2020-01-01"),
        source("add", "SYN-2"),
        source("old-preview-was-blocked", "SYN-3", address="合成路2号"),
    ], properties=[(42, 8, "SYN-1", "合成路1号", 0), (43, 8, "SYN-4", "合成路1号", 0)])
    result = await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert (result["updated_count"], result["inserted_count"], result["removed_from_current_count"]) == (1, 2, 1)
    assert conn.committed and not conn.rolled_back and not conn.locked
    update = next(values for query, values in conn.calls if query.startswith("UPDATE registry_properties SET"))
    assert update[0][-1] == 42 and update[0][6] == "未注销"
    assert {row[5] for query, values in conn.calls if query.startswith("INSERT INTO registry_properties ") for row in values} == {"SYN-2", "SYN-3"}
    retirement = next((sql, values) for sql, values in conn.calls if sql.startswith("UPDATE registry_properties p LEFT JOIN"))
    assert "r.batch_id=%s" in retirement[0] and "r.id IS NULL" in retirement[0]
    assert "p.source_type='household'" in retirement[0] and retirement[1] == (10, 7)
    assert all("DELETE FROM" not in sql for sql, _ in conn.calls)


@pytest.mark.asyncio
async def test_same_address_house_number_reused_elsewhere_does_not_move_old_archive():
    conn = SnapshotConnection([source("new", "SYN-1", address="合成路2号")],
                              properties=[(42, 8, "SYN-1", "合成路1号", 0)])
    result = await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert result["inserted_count"] == 1 and result["updated_count"] == 0


@pytest.mark.asyncio
async def test_aliases_are_resolved_before_checking_real_same_number_conflicts():
    conn = SnapshotConnection([source("a", "SYN-1"), source("b", "SYN-1", community="合成别名", status="未注销"),
                              source("ok", "SYN-2")])
    result = await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert result["pending_issue_count"] == 2 and result["inserted_count"] == 1
    assert result["status"] == "partially_imported"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["newer", "unconfirmed", "empty", "all-conflicted"])
async def test_unpublishable_batch_cannot_change_current_list(reason):
    rows = [] if reason == "empty" else [source("a", "SYN-1")]
    if reason == "all-conflicted":
        rows.append(source("b", "SYN-1", status="未注销"))
    conn = SnapshotConnection(rows, latest=11 if reason == "newer" else 9, confirmed=reason != "unconfirmed")
    with pytest.raises(HTTPException):
        await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert conn.rolled_back and not conn.committed and not conn.locked
    assert not any(sql.startswith("UPDATE registry_properties") for sql, _ in conn.calls)


@pytest.mark.asyncio
async def test_retirement_failure_rolls_back_import_and_batch_publication():
    conn = SnapshotConnection([source("ok", "SYN-1")], fail=True)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert conn.rolled_back and not conn.committed and not conn.locked
    assert not any(sql.startswith("UPDATE registry_source_batches SET status") for sql, _ in conn.calls)


@pytest.mark.asyncio
async def test_already_published_batch_does_not_apply_again():
    conn = SnapshotConnection([], published=True)
    result = await router.confirm_household_import(10, None, {"id": 7}, conn)
    assert result["idempotent"] and not conn.committed and not conn.locked


def test_full_snapshot_confirmation_must_be_explicit():
    for payload in ({}, {"replace_current": False}):
        with pytest.raises(ValidationError):
            router.HouseholdSnapshotConfirmation.model_validate(payload)
