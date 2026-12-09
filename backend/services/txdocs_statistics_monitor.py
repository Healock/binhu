"""Read-only Tencent monitoring with retained normalized source snapshots.

Successful reads store normalized rows in isolated reporting tables and derive
the current snapshot and aggregates in the same transaction. Tencent remains
read-only: external row identifiers and physical row numbers are never stored,
and row content is never written to logs or local business tables.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
from typing import Any, Iterable

from config import settings
from services.qmf_config import decrypt_secret
from services.business_time import get_business_date
from services.parsers import PARSER_REGISTRY, get_parser
from services.task_workflow import TASK_WORKFLOWS
from services.summary_task_metrics import aggregate_summary_task_facts
from services.report_members import canonical_community, get_community_alias_lookup
from services.watch_matching import parse_dispatch_time


LOCK_NAME = "binhu:txdocs-statistics-monitor"
USAGE_SOURCE = "statistics_monitor"
MONITOR_CONFIG_POLL_SECONDS = 30


def monitoring_environment_allowed() -> bool:
    """Only Production may contact the external Tencent read-only source."""
    return str(settings.APP_ENVIRONMENT or "").strip().lower() == "production"


async def ensure_txdocs_monitor_config_schema(cur) -> None:
    """Create the isolated read-only monitor configuration store."""
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_config (
            id TINYINT UNSIGNED NOT NULL PRIMARY KEY,
            enabled TINYINT(1) NOT NULL DEFAULT 0,
            spreadsheet_url TEXT NOT NULL,
            file_id VARCHAR(200) NOT NULL DEFAULT '',
            data_sheet_id VARCHAR(100) NOT NULL DEFAULT '',
            header_row INT UNSIGNED NOT NULL DEFAULT 1,
            parser_type VARCHAR(50) NOT NULL DEFAULT '',
            client_id VARCHAR(200) NOT NULL DEFAULT '',
            access_token TEXT NOT NULL,
            open_id VARCHAR(200) NOT NULL DEFAULT '',
            interval_seconds INT UNSIGNED NOT NULL DEFAULT 600,
            updated_by INT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_connection (
            id TINYINT UNSIGNED NOT NULL PRIMARY KEY,
            client_id VARCHAR(200) NOT NULL DEFAULT '',
            access_token TEXT NOT NULL,
            open_id VARCHAR(200) NOT NULL DEFAULT '',
            updated_by INT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_target (
            id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            enabled TINYINT(1) NOT NULL DEFAULT 0,
            spreadsheet_url TEXT NOT NULL,
            file_id VARCHAR(200) NOT NULL DEFAULT '',
            data_sheet_id VARCHAR(100) NOT NULL DEFAULT '',
            header_row INT UNSIGNED NOT NULL DEFAULT 1,
            parser_type VARCHAR(50) NOT NULL DEFAULT '',
            interval_seconds INT UNSIGNED NOT NULL DEFAULT 600,
            updated_by INT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uq_txdocs_monitor_target (file_id, data_sheet_id, parser_type)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )
    # PR #718 shipped a singleton config table.  Copy it once into the new
    # shared-connection/target model; the legacy row remains as a rollback
    # reference and is never used when a migrated target exists.
    # Keep this migration compatible with MySQL 8.0.20+, where the legacy
    # VALUES(column) expression is deprecated.  The INSERT only creates the
    # new singleton; the UPDATE fills empty fields without overwriting newer
    # credentials that may have been saved during a rolling deployment.
    await cur.execute(
        """
        INSERT INTO _txdocs_monitor_connection
            (id, client_id, access_token, open_id, updated_by)
        SELECT 1, client_id, access_token, open_id, updated_by
        FROM _txdocs_monitor_config AS legacy
        WHERE legacy.id=1
          AND NOT EXISTS (
              SELECT 1 FROM _txdocs_monitor_connection AS current
              WHERE current.id=1
          )
        """
    )
    await cur.execute(
        """
        UPDATE _txdocs_monitor_connection AS current
        JOIN _txdocs_monitor_config AS legacy ON legacy.id=1
        SET current.client_id=IF(current.client_id='', legacy.client_id, current.client_id),
            current.access_token=IF(current.access_token='', legacy.access_token, current.access_token),
            current.open_id=IF(current.open_id='', legacy.open_id, current.open_id),
            current.updated_by=COALESCE(current.updated_by, legacy.updated_by)
        WHERE current.id=1
        """
    )
    await cur.execute(
        """
        INSERT INTO _txdocs_monitor_target
            (enabled, spreadsheet_url, file_id, data_sheet_id, header_row, parser_type,
             interval_seconds, updated_by)
        SELECT enabled, spreadsheet_url, file_id, data_sheet_id, header_row, parser_type,
               interval_seconds, updated_by
        FROM _txdocs_monitor_config AS legacy
        WHERE legacy.id=1 AND legacy.file_id<>'' AND legacy.data_sheet_id<>''
          AND NOT EXISTS (
              SELECT 1 FROM _txdocs_monitor_target AS target
              WHERE target.file_id=legacy.file_id
                AND target.data_sheet_id=legacy.data_sheet_id
                AND target.parser_type=legacy.parser_type
          )
        """
    )


async def _load_monitor_credentials(cur) -> dict[str, str]:
    await cur.execute(
        """SELECT client_id, access_token, open_id
           FROM _txdocs_monitor_connection WHERE id=1"""
    )
    row = await cur.fetchone()
    if not row:
        # Compatibility with installations that have not run the startup
        # migration yet (and with read-only unit-test cursors).
        await cur.execute(
            """SELECT client_id, access_token, open_id
               FROM _txdocs_monitor_config WHERE id=1"""
        )
        row = await cur.fetchone()
    return {
        "client_id": str(row[0] or "") if row else "",
        "access_token": decrypt_secret(row[1]) if row else "",
        "open_id": str(row[2] or "") if row else "",
    }


async def _load_monitor_targets(
    cur, *, enabled_only: bool = False, include_legacy: bool = False
) -> list[dict[str, Any]]:
    await cur.execute(
        """SELECT id, enabled, spreadsheet_url, file_id, data_sheet_id,
                     header_row, parser_type, interval_seconds, updated_at
                FROM _txdocs_monitor_target
                ORDER BY id"""
    )
    rows = await cur.fetchall()
    targets = [
        {
            "id": int(row[0]), "enabled": bool(row[1]),
            "spreadsheet_url": str(row[2] or ""), "file_id": str(row[3] or ""),
            "sheet_id": str(row[4] or ""), "header_row": int(row[5] or 1),
            "parser_type": str(row[6] or ""),
            "interval_seconds": int(row[7] or 600), "updated_at": row[8],
        }
        for row in rows
        if len(row) >= 9
    ]
    if targets:
        return [target for target in targets if not enabled_only or target["enabled"]]
    if not include_legacy:
        return []
    # Legacy configuration is migration evidence only.  Runtime callers must
    # never reactivate it after the new target table is initialized.
    await cur.execute(
        """SELECT id, enabled, spreadsheet_url, file_id, data_sheet_id,
                     header_row, parser_type, interval_seconds, updated_at
                FROM _txdocs_monitor_config WHERE id=1"""
        + (" AND enabled=1" if enabled_only else "")
    )
    row = await cur.fetchone()
    if not row:
        return []
    return [{
        "id": int(row[0]), "enabled": bool(row[1]),
        "spreadsheet_url": str(row[2] or ""), "file_id": str(row[3] or ""),
        "sheet_id": str(row[4] or ""), "header_row": int(row[5] or 1),
        "parser_type": str(row[6] or ""),
        "interval_seconds": int(row[7] or 600), "updated_at": row[8],
    }]


async def _load_monitor_config(cur) -> dict[str, Any] | None:
    targets = await _load_monitor_targets(cur)
    if not targets:
        return None
    target = dict(targets[0])
    target.update(await _load_monitor_credentials(cur))
    return target


@dataclass(frozen=True)
class MonitorVariant:
    business_key_hash: str
    content_hash: str
    community_hash: str
    community: str


@dataclass(frozen=True)
class MonitorTaskState:
    """Privacy-safe state for one externally observed business key."""

    source_id: int
    parser_type: str
    business_key_hash: str
    content_hash: str
    community_hash: str
    community: str
    checker_name: str
    task_state: str
    unable_to_verify: bool
    identity_status: str = "matched"


@dataclass(frozen=True)
class MonitorStoredRow:
    """One normalized external row version, keyed without source identifiers."""

    business_key_hash: str
    content_hash: str
    values_json: str = field(repr=False)


class MonitorStageError(RuntimeError):
    """Privacy-safe failure classification for one monitoring stage."""

    def __init__(self, code: str, cause: BaseException):
        self.code = code
        self.cause = cause
        super().__init__(code)


@dataclass(frozen=True)
class MonitorDelta:
    current_total: int
    added: int
    changed: int
    removed: int
    communities: dict[str, dict[str, int]]


@dataclass(frozen=True)
class MonitorBusinessBucket:
    """Privacy-safe aggregate classification for an external snapshot.

    Only the fields required by the aggregate report are kept: community,
    checker name, dispatch date and workflow state. The checker is an internal
    staff label required for inspector statistics. Full normalized rows are
    retained separately in the restricted row-version tables.
    """

    community: str
    checker_name: str
    dispatch_date: date | None
    task_state: str
    unable_to_verify: bool


def _normalize_checker_name(value: Any) -> str:
    """Normalize the internal checker label without inventing an assignee."""
    return re.sub(r"\s+", " ", str(value or "").strip())[:200]


def canonical_monitor_community(
    value: Any,
    alias_lookup: dict[str, str],
) -> str:
    """Return the formal community name for a monitor bucket.

    Monitor buckets intentionally retain the source label so that a snapshot
    can be audited without storing row contents.  The reporting overlay must
    still use the same formal-name/alias mapping as local reports; otherwise
    an external alias produces a second community row instead of contributing
    to the existing one.
    """
    return canonical_community(value, alias_lookup)


def build_daily_read_coverage(
    read_rows: Iterable[tuple],
    start_date: str,
    end_date: str,
    expected_targets: int,
) -> list[dict[str, Any]]:
    """Return every day in range, including days with no monitor run."""
    by_date = {}
    for observed_date, successes, failures, successful_targets in read_rows:
        observed_text = (
            observed_date.isoformat()
            if hasattr(observed_date, "isoformat")
            else str(observed_date)[:10]
        )
        by_date[observed_text] = {
            "observed_at": observed_text,
            "successful_reads": int(successes or 0),
            "failed_reads": int(failures or 0),
            "successful_targets": int(successful_targets or 0),
            "expected_targets": expected_targets,
        }
    current_day = date.fromisoformat(start_date)
    last_day = date.fromisoformat(end_date)
    coverage = []
    while current_day <= last_day:
        observed_text = current_day.isoformat()
        coverage.append(
            by_date.get(
                observed_text,
                {
                    "observed_at": observed_text,
                    "successful_reads": 0,
                    "failed_reads": 0,
                    "successful_targets": 0,
                    "expected_targets": expected_targets,
                },
            )
        )
        current_day += timedelta(days=1)
    return coverage


def canonicalize_daily_snapshot_rows(
    snapshot_rows: Iterable[tuple],
    alias_lookup: dict[str, str],
    communities: list[str] | None,
) -> list[dict[str, Any]]:
    """Normalize retained daily snapshots and apply the visible community scope."""
    visible = (
        None
        if communities is None
        else {
            canonical_monitor_community(name, alias_lookup)
            for name in communities
        }
    )
    snapshots: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    for observed_at, target_id, parser_type, community, count in snapshot_rows:
        name = canonical_monitor_community(community, alias_lookup)
        if visible is not None and name not in visible:
            continue
        observed_date = (
            observed_at.isoformat()
            if hasattr(observed_at, "isoformat")
            else str(observed_at)[:10]
        )
        key = (observed_date, int(target_id), str(parser_type), name)
        item = snapshots.setdefault(
            key,
            {
                "observed_at": observed_date,
                "target_id": key[1],
                "parser_type": key[2],
                "community": key[3],
                "count": 0,
            },
        )
        item["count"] += int(count or 0)
    return sorted(
        snapshots.values(),
        key=lambda item: (
            item["observed_at"], item["parser_type"], item["community"],
            item["target_id"],
        ),
    )


def build_monitor_business_buckets(
    parser_type: str,
    rows: Iterable[dict[str, Any]],
    business_date: date | None,
) -> Counter[MonitorBusinessBucket]:
    """Classify workflow state and parse a dispatch date for scan buckets only."""
    parser = get_parser(parser_type)
    workflow = TASK_WORKFLOWS.get(parser_type)
    result: Counter[MonitorBusinessBucket] = Counter()
    fallback = (
        datetime.combine(business_date, datetime.min.time())
        if business_date is not None else None
    )
    for source_row in rows:
        raw_values = source_row.get("values", source_row)
        normalized = parser.normalize_source_row(
            raw_values if isinstance(raw_values, dict) else {}
        )
        if workflow is None:
            state = "unchecked"
            dispatch_date = business_date
        else:
            state = workflow.state(
                normalized,
                registration_status=str(normalized.get("登记情况") or ""),
            )
            unable_to_verify = "无法核实" in str(
                normalized.get(workflow.result_field) or ""
            )
            # ``TaskWorkflow.date_fields`` is ordered for display and often
            # starts with a deadline.  Business classification must prefer
            # the actual dispatch/creation date.
            dispatch_fields = [
                "下发日期", "下发时间", "创建时间", "日期",
                *workflow.date_fields,
            ]
            dispatch_fields = list(dict.fromkeys(
                field for field in dispatch_fields if field in normalized
            ))
            dispatch_date = (
                parse_dispatch_time(normalized, dispatch_fields, fallback).date()
                if fallback is not None else None
            )
        if workflow is None:
            unable_to_verify = False
        result[MonitorBusinessBucket(
            community=parser.community_value(normalized),
            checker_name=_normalize_checker_name(normalized.get("核查人")),
            dispatch_date=dispatch_date,
            task_state=state,
            unable_to_verify=unable_to_verify,
        )] += 1
    return result


MonitorTaskKey = tuple[int, str, str]
MonitorReportRow = tuple[MonitorTaskKey, str | bytes | dict[str, Any], int, bool]


def aggregate_monitor_window_rows(
    parser_type: str,
    rows: Iterable[MonitorReportRow],
    alias_lookup: dict[str, str],
    allowed_communities: set[str] | None,
    inspector: str | None,
    *,
    completed_task_keys: set[MonitorTaskKey],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, dict[str, Any]]]]:
    """Aggregate opening work and tasks observed during the period by identity."""
    opening: dict[MonitorTaskKey, Counter[MonitorBusinessBucket]] = defaultdict(Counter)
    period: dict[MonitorTaskKey, Counter[MonitorBusinessBucket]] = defaultdict(Counter)
    for task_key, values_json, row_count, is_opening in rows:
        values = values_json if isinstance(values_json, dict) else json.loads(values_json)
        if not isinstance(values, dict) or row_count < 1:
            continue
        snapshot = opening if is_opening else period
        for bucket, count in build_monitor_business_buckets(
            parser_type, [{"values": values}], business_date=None,
        ).items():
            snapshot[task_key][bucket] += row_count * count

    facts: list[dict[str, Any]] = []
    inspector_filter = _normalize_checker_name(inspector)
    for task_key in opening.keys() | period.keys():
        opening_buckets = opening.get(task_key)
        if opening_buckets is not None:
            pending = Counter({
                bucket: count for bucket, count in opening_buckets.items()
                if bucket.task_state != "completed"
            })
            if not pending:
                continue
            latest_buckets = period.get(task_key, pending)
        else:
            latest_buckets = period[task_key]
        for bucket, count in latest_buckets.items():
            community = canonical_monitor_community(bucket.community, alias_lookup)
            if allowed_communities is not None and community not in allowed_communities:
                continue
            checker = _normalize_checker_name(bucket.checker_name)
            if inspector_filter and checker != inspector_filter:
                continue
            facts.append({
                "community": community,
                "checker": checker,
                "state": bucket.task_state,
                "count": count,
                "carryover": opening_buckets is not None,
                "new": opening_buckets is None,
                "completed_in_range": task_key in completed_task_keys,
                "unable_to_verify": bucket.unable_to_verify,
            })
    return aggregate_summary_task_facts(facts, source="txdocs_readonly")


def monitoring_spreadsheet_ids(raw: str | None = None) -> tuple[int, ...]:
    """Parse the fixed server-side spreadsheet allowlist."""
    value = settings.TXDOCS_MONITORING_SPREADSHEET_IDS if raw is None else raw
    result: list[int] = []
    for part in str(value or "").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            spreadsheet_id = int(item)
        except ValueError as exc:
            raise ValueError("腾讯只读监控表格白名单必须是逗号分隔的正整数") from exc
        if spreadsheet_id <= 0:
            raise ValueError("腾讯只读监控表格白名单必须是逗号分隔的正整数")
        if spreadsheet_id not in result:
            result.append(spreadsheet_id)
    return tuple(result)


def _hmac_digest(*parts: str) -> str:
    key = settings.registry_hmac_key.encode("utf-8")
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _monitor_row_hashes(
    source_id: int,
    parser_type: str,
    parser,
    normalized: dict[str, str],
) -> tuple[str, str, bool]:
    ordered_values = tuple(
        str(normalized.get(column, "") or "") for column in parser.COLUMNS
    )
    content_hash = _hmac_digest(
        "txdocs-monitor-content", str(source_id), parser_type, *ordered_values
    )
    business_values = tuple(
        str(normalized.get(column, "") or "").strip()
        for column in parser.get_business_key()
    )
    if any(business_values):
        business_key_hash = _hmac_digest(
            "txdocs-monitor-business-key", str(source_id), parser_type,
            *business_values,
        )
        return business_key_hash, content_hash, False
    business_key_hash = _hmac_digest(
        "txdocs-monitor-unkeyed", str(source_id), parser_type, content_hash
    )
    return business_key_hash, content_hash, True


def build_monitor_snapshot(
    spreadsheet_id: int,
    parser_type: str,
    rows: Iterable[dict[str, Any]],
) -> tuple[Counter[MonitorVariant], int]:
    """Convert remote rows to aggregate HMAC variants without retaining text."""
    parser = get_parser(parser_type)
    result: Counter[MonitorVariant] = Counter()
    unkeyed = 0
    for source_row in rows:
        raw_values = source_row.get("values", source_row)
        normalized = parser.normalize_source_row(
            raw_values if isinstance(raw_values, dict) else {}
        )
        business_key_hash, content_hash, is_unkeyed = _monitor_row_hashes(
            spreadsheet_id, parser_type, parser, normalized
        )
        if is_unkeyed:
            # Malformed rows still contribute to the external row count.  They
            # cannot be followed across content edits without persisting a
            # physical row or personal text, so a content-derived key is safer.
            unkeyed += 1
        community = parser.community_value(normalized)
        community_hash = _hmac_digest("txdocs-monitor-community", community)
        result[
            MonitorVariant(
                business_key_hash=business_key_hash,
                content_hash=content_hash,
                community_hash=community_hash,
                community=community,
            )
        ] += 1
    return result, unkeyed


def build_monitor_stored_rows(
    spreadsheet_id: int,
    parser_type: str,
    rows: Iterable[dict[str, Any]],
) -> Counter[MonitorStoredRow]:
    """Build deduplicated normalized row versions for historical snapshots."""
    parser = get_parser(parser_type)
    result: Counter[MonitorStoredRow] = Counter()
    for source_row in rows:
        raw_values = source_row.get("values", source_row)
        normalized = parser.normalize_source_row(
            raw_values if isinstance(raw_values, dict) else {}
        )
        business_key_hash, content_hash, _is_unkeyed = _monitor_row_hashes(
            spreadsheet_id, parser_type, parser, normalized
        )
        stored = MonitorStoredRow(
            business_key_hash=business_key_hash,
            content_hash=content_hash,
            values_json=json.dumps(
                normalized, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ),
        )
        result[stored] += 1
    return result


def build_monitor_task_states(
    spreadsheet_id: int,
    parser_type: str,
    rows: Iterable[dict[str, Any]],
    business_date: date,
) -> tuple[list[MonitorTaskState], int]:
    """Build state snapshots without retaining external row contents.

    Duplicate business keys are kept as ``ambiguous_identity`` records and
    are never allowed to create workload transitions.  The existing aggregate
    snapshot remains responsible for row-count reporting.
    """
    parser = get_parser(parser_type)
    workflow = TASK_WORKFLOWS.get(parser_type)
    states: list[MonitorTaskState] = []
    key_counts: Counter[str] = Counter()
    fallback = datetime.combine(business_date, datetime.min.time())
    for source_row in rows:
        raw_values = source_row.get("values", source_row)
        normalized = parser.normalize_source_row(
            raw_values if isinstance(raw_values, dict) else {}
        )
        business_key_hash, content_hash, _is_unkeyed = _monitor_row_hashes(
            spreadsheet_id, parser_type, parser, normalized
        )
        community = parser.community_value(normalized)
        community_hash = _hmac_digest("txdocs-monitor-community", community)
        checker_name = _normalize_checker_name(normalized.get("核查人"))
        if workflow is None:
            task_state = "unchecked"
            unable_to_verify = False
        else:
            task_state = workflow.state(
                normalized,
                registration_status=str(normalized.get("登记情况") or ""),
            )
            unable_to_verify = "无法核实" in str(
                normalized.get(workflow.result_field) or ""
            )
            dispatch_fields = list(dict.fromkeys(
                field for field in (
                    "下发日期", "下发时间", "创建时间", "日期",
                    *workflow.date_fields,
                ) if field in normalized
            ))
            # Parse the dispatch date for the existing bucket contract.  The
            # workload ledger intentionally uses observation date instead.
            parse_dispatch_time(normalized, dispatch_fields, fallback)
        states.append(MonitorTaskState(
            source_id=spreadsheet_id,
            parser_type=parser_type,
            business_key_hash=business_key_hash,
            content_hash=content_hash,
            community_hash=community_hash,
            community=community,
            checker_name=checker_name,
            task_state=task_state,
            unable_to_verify=unable_to_verify,
        ))
        key_counts[business_key_hash] += 1
    duplicate_keys = {key for key, count in key_counts.items() if count > 1}
    if duplicate_keys:
        states = [
            MonitorTaskState(**{
                **state.__dict__,
                "identity_status": (
                    "ambiguous_identity"
                    if state.business_key_hash in duplicate_keys
                    else state.identity_status
                ),
            })
            for state in states
        ]
    return states, len(duplicate_keys)


def effective_workload_transition(
    previous_state: str | None, current_state: str
) -> int:
    """Use the same state transition rules as the local ledger."""
    if previous_state is None:
        return 0
    return int(
        (previous_state == "unchecked" and current_state in {"checked", "completed"})
        or (previous_state == "checked" and current_state == "completed")
    )


async def _resolve_member_match_status(
    cur,
    states: list[MonitorTaskState],
) -> dict[tuple[str, str], str]:
    """Resolve external checker labels without guessing personal ownership."""
    await cur.execute(
        """
        SELECT LOWER(TRIM(member.name)), community.name,
               COUNT(DISTINCT member.id)
        FROM OnlineData._grid_members AS member
        JOIN OnlineData._grid_member_department_links AS member_link
          ON member_link.member_id=member.id
        JOIN OnlineData._departments AS department
          ON department.id=member_link.department_id
         AND department.department_type='community'
        JOIN OnlineData._communities AS community
          ON community.id=department.community_id
        WHERE member.position IN ('组长', '组员')
        GROUP BY LOWER(TRIM(member.name)),
                 community.name
        """,
    )
    known: dict[tuple[str, str], int] = {
        (str(name), str(community)): int(count or 0)
        for name, community, count in await cur.fetchall()
    }
    try:
        alias_lookup = await get_community_alias_lookup(cur)
    except Exception:
        alias_lookup = {}
    status: dict[tuple[str, str], str] = {}
    canonical_known = {
        (name.lower(), canonical_monitor_community(community, alias_lookup)): count
        for (name, community), count in known.items()
    }
    for state in states:
        raw_name = _normalize_checker_name(state.checker_name).lower()
        raw_community = str(state.community or "").strip()
        if not raw_name or not raw_community:
            continue
        pair = (raw_name, canonical_monitor_community(raw_community, alias_lookup))
        count = canonical_known.get(pair, 0)
        value = "matched" if count == 1 else (
            "ambiguous_member" if count > 1 else "unmatched_member"
        )
        status[(raw_name, raw_community)] = value
    return status


def _consume(counter: Counter[MonitorVariant], amount: int) -> Counter[MonitorVariant]:
    consumed: Counter[MonitorVariant] = Counter()
    remaining = amount
    for variant in sorted(
        counter,
        key=lambda item: (item.community_hash, item.content_hash),
    ):
        if remaining <= 0:
            break
        take = min(counter[variant], remaining)
        if take:
            consumed[variant] = take
            counter[variant] -= take
            remaining -= take
    return consumed


def compare_monitor_snapshots(
    previous: Counter[MonitorVariant],
    current: Counter[MonitorVariant],
    *,
    has_baseline: bool,
) -> MonitorDelta:
    """Compare multisets while treating row ordering as irrelevant."""
    communities: dict[str, dict[str, int]] = defaultdict(
        lambda: {"current": 0, "added": 0, "changed": 0, "removed": 0}
    )
    for variant, count in current.items():
        communities[variant.community]["current"] += count

    if not has_baseline:
        return MonitorDelta(
            current_total=sum(current.values()),
            added=0,
            changed=0,
            removed=0,
            communities=dict(communities),
        )

    previous_by_key: dict[str, Counter[MonitorVariant]] = defaultdict(Counter)
    current_by_key: dict[str, Counter[MonitorVariant]] = defaultdict(Counter)
    for variant, count in previous.items():
        previous_by_key[variant.business_key_hash][variant] += count
    for variant, count in current.items():
        current_by_key[variant.business_key_hash][variant] += count

    added = changed = removed = 0
    for business_key in set(previous_by_key) | set(current_by_key):
        old = previous_by_key[business_key].copy()
        new = current_by_key[business_key].copy()
        for variant in set(old) & set(new):
            matched = min(old[variant], new[variant])
            old[variant] -= matched
            new[variant] -= matched

        unmatched_old = sum(old.values())
        unmatched_new = sum(new.values())
        changed_count = min(unmatched_old, unmatched_new)
        changed_new = _consume(new, changed_count)
        _consume(old, changed_count)
        for variant, count in changed_new.items():
            communities[variant.community]["changed"] += count
        changed += changed_count

        for variant, count in new.items():
            if count:
                communities[variant.community]["added"] += count
                added += count
        for variant, count in old.items():
            if count:
                communities[variant.community]["removed"] += count
                removed += count

    return MonitorDelta(
        current_total=sum(current.values()),
        added=added,
        changed=changed,
        removed=removed,
        communities=dict(communities),
    )


async def ensure_txdocs_statistics_schema(cur) -> None:
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_current (
            spreadsheet_id INT NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            business_key_hash CHAR(64) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            community_hash CHAR(64) NOT NULL,
            community VARCHAR(200) NOT NULL DEFAULT '',
            row_count INT UNSIGNED NOT NULL,
            last_seen_at DATETIME NOT NULL,
            PRIMARY KEY (
                spreadsheet_id, business_key_hash,
                content_hash, community_hash
            ),
            INDEX idx_txdocs_monitor_current_type (
                parser_type, community_hash
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_runs (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            spreadsheet_id INT NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            observed_date DATE NOT NULL,
            status VARCHAR(20) NOT NULL,
            is_baseline TINYINT(1) NOT NULL DEFAULT 0,
            row_snapshot_version TINYINT(1) NOT NULL DEFAULT 0,
            row_count INT UNSIGNED NOT NULL DEFAULT 0,
            added_count INT UNSIGNED NOT NULL DEFAULT 0,
            changed_count INT UNSIGNED NOT NULL DEFAULT 0,
            removed_count INT UNSIGNED NOT NULL DEFAULT 0,
            unkeyed_count INT UNSIGNED NOT NULL DEFAULT 0,
            error_code VARCHAR(64) NOT NULL DEFAULT '',
            started_at DATETIME NOT NULL,
            finished_at DATETIME NOT NULL,
            INDEX idx_txdocs_monitor_runs_source (
                spreadsheet_id, id
            ),
            INDEX idx_txdocs_monitor_runs_date (
                observed_date, parser_type, status
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.columns
        WHERE table_schema=DATABASE()
          AND table_name='_txdocs_monitor_runs'
          AND column_name='row_snapshot_version'
        """
    )
    has_row_snapshot_version = bool((await cur.fetchone() or [0])[0])
    if not has_row_snapshot_version:
        await cur.execute(
            """
            ALTER TABLE _txdocs_monitor_runs
            ADD COLUMN row_snapshot_version TINYINT(1) NOT NULL DEFAULT 0
                AFTER is_baseline
            """
        )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_run_communities (
            run_id BIGINT NOT NULL,
            community_hash CHAR(64) NOT NULL,
            community VARCHAR(200) NOT NULL DEFAULT '',
            current_count INT UNSIGNED NOT NULL DEFAULT 0,
            added_count INT UNSIGNED NOT NULL DEFAULT 0,
            changed_count INT UNSIGNED NOT NULL DEFAULT 0,
            removed_count INT UNSIGNED NOT NULL DEFAULT 0,
            PRIMARY KEY (run_id, community_hash),
            INDEX idx_txdocs_monitor_run_community (community_hash)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_run_buckets (
            run_id BIGINT NOT NULL,
            community_hash CHAR(64) NOT NULL,
            community VARCHAR(200) NOT NULL DEFAULT '',
            checker_name VARCHAR(200) NOT NULL DEFAULT '',
            dispatch_date DATE NOT NULL,
            task_state VARCHAR(20) NOT NULL,
            unable_to_verify TINYINT(1) NOT NULL DEFAULT 0,
            row_count INT UNSIGNED NOT NULL DEFAULT 0,
            PRIMARY KEY (
                run_id, community_hash, checker_name, dispatch_date, task_state,
                unable_to_verify
            ),
            INDEX idx_txdocs_monitor_bucket_date (dispatch_date, task_state)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_task_state (
            source_id BIGINT UNSIGNED NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            business_key_hash CHAR(64) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            community_hash CHAR(64) NOT NULL,
            community VARCHAR(200) NOT NULL DEFAULT '',
            checker_name VARCHAR(200) NOT NULL DEFAULT '',
            task_state VARCHAR(20) NOT NULL,
            unable_to_verify TINYINT(1) NOT NULL DEFAULT 0,
            identity_status VARCHAR(32) NOT NULL DEFAULT 'matched',
            last_observed_date DATE NOT NULL,
            last_run_id BIGINT UNSIGNED NOT NULL,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            PRIMARY KEY (source_id, parser_type, business_key_hash),
            INDEX idx_txdocs_monitor_state_scope (
                parser_type, community_hash, last_observed_date
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_row_versions (
            source_id BIGINT UNSIGNED NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            business_key_hash CHAR(64) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            values_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (
                source_id, parser_type, business_key_hash, content_hash
            ),
            INDEX idx_txdocs_monitor_row_hash (
                parser_type, business_key_hash
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_run_rows (
            run_id BIGINT NOT NULL,
            source_id BIGINT UNSIGNED NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            business_key_hash CHAR(64) NOT NULL,
            content_hash CHAR(64) NOT NULL,
            row_count INT UNSIGNED NOT NULL DEFAULT 1,
            PRIMARY KEY (run_id, business_key_hash, content_hash),
            INDEX idx_txdocs_monitor_run_row_latest (
                parser_type, source_id, business_key_hash, run_id
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    await cur.execute(
        """
        CREATE TABLE IF NOT EXISTS _txdocs_monitor_workload_ledger (
            observed_date DATE NOT NULL,
            source_id BIGINT UNSIGNED NOT NULL,
            parser_type VARCHAR(50) NOT NULL,
            business_key_hash CHAR(64) NOT NULL,
            community_hash CHAR(64) NOT NULL,
            community VARCHAR(200) NOT NULL DEFAULT '',
            checker_name VARCHAR(200) NOT NULL DEFAULT '',
            from_state VARCHAR(20) NOT NULL DEFAULT '',
            to_state VARCHAR(20) NOT NULL,
            effective_workload TINYINT UNSIGNED NOT NULL DEFAULT 0,
            member_match_status VARCHAR(32) NOT NULL DEFAULT 'unresolved',
            run_id BIGINT UNSIGNED NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (
                observed_date, source_id, parser_type, business_key_hash
            ),
            INDEX idx_txdocs_monitor_workload_scope (
                parser_type, community_hash, observed_date
            )
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
          COLLATE=utf8mb4_unicode_ci
        """
    )
    # Upgrade older installations that created the privacy bucket before the
    # internal checker dimension was approved. Existing rows remain readable
    # as unassigned; subsequent successful reads populate checker_name.
    await cur.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.columns
        WHERE table_schema=DATABASE()
          AND table_name='_txdocs_monitor_run_buckets'
          AND column_name='checker_name'
        """
    )
    checker_column_exists = bool((await cur.fetchone() or [0])[0])
    if not checker_column_exists:
        await cur.execute(
            """
            ALTER TABLE _txdocs_monitor_run_buckets
            ADD COLUMN checker_name VARCHAR(200) NOT NULL DEFAULT ''
                AFTER community
            """
        )
    await cur.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.columns
        WHERE table_schema=DATABASE()
          AND table_name='_txdocs_monitor_run_buckets'
          AND column_name='unable_to_verify'
        """
    )
    unable_column_exists = bool((await cur.fetchone() or [0])[0])
    if not unable_column_exists:
        await cur.execute(
            """
            ALTER TABLE _txdocs_monitor_run_buckets
            ADD COLUMN unable_to_verify TINYINT(1) NOT NULL DEFAULT 0
                AFTER task_state
            """
        )
    await cur.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.statistics
        WHERE table_schema=DATABASE()
          AND table_name='_txdocs_monitor_run_buckets'
          AND index_name='PRIMARY'
          AND column_name IN ('checker_name', 'unable_to_verify')
        """
    )
    primary_key_columns = int((await cur.fetchone() or [0])[0])
    if primary_key_columns < 2:
        await cur.execute(
            """
            ALTER TABLE _txdocs_monitor_run_buckets
            DROP PRIMARY KEY,
            ADD PRIMARY KEY (
                run_id, community_hash, checker_name, dispatch_date, task_state,
                unable_to_verify
            )
            """
        )


async def _load_inputs(
    target_ids: set[int] | None = None,
) -> tuple[dict[str, str] | None, list[dict[str, Any]], Any]:
    from database import db_manager

    pool = db_manager.get_pool("online_data")
    conn = await pool.acquire()
    try:
        async with conn.cursor() as cur:
            business_date = await get_business_date(cur)
            all_targets = await _load_monitor_targets(
                cur, enabled_only=False, include_legacy=False
            )
            targets = [target for target in all_targets if target["enabled"]]
            if all_targets:
                credentials = await _load_monitor_credentials(cur)
                credentials = credentials if all(credentials.values()) else None
                valid_targets = [
                    target for target in targets
                    if target["file_id"] and target["sheet_id"]
                    and target["parser_type"] in PARSER_REGISTRY
                    and target["parser_type"] != "default"
                    and (target_ids is None or target["id"] in target_ids)
                ]
                return credentials, valid_targets, business_date
            # An initialized but empty target table means that monitoring has
            # no configured sources.  The legacy OAuth/config tables are kept
            # only as migration evidence and must never be reactivated by a
            # rolling deployment or by deleting the last target.
            return None, [], business_date
    finally:
        pool.release(conn)


async def monitoring_configuration_state(cur) -> dict[str, Any]:
    """Return privacy-safe database switch state without exposing credentials."""
    all_targets = await _load_monitor_targets(
        cur, enabled_only=False, include_legacy=False
    )
    targets = [target for target in all_targets if target["enabled"]]
    if not targets:
        return {
            "enabled": False,
            "configured": False,
            "target_count": len(all_targets),
            "enabled_target_count": 0,
            "configured_target_count": 0,
            "credentials_configured": False,
        }
    credentials = await _load_monitor_credentials(cur)
    credentials_configured = bool(
        credentials["client_id"]
        and credentials["access_token"]
        and credentials["open_id"]
    )
    configured_target_count = sum(
        1
        for target in targets
        if (
            target["file_id"] and target["sheet_id"]
            and target["parser_type"] in PARSER_REGISTRY
            and target["parser_type"] != "default"
        )
    )
    return {
        "enabled": True,
        "configured": bool(credentials_configured and configured_target_count),
        "target_count": len(all_targets),
        "enabled_target_count": len(targets),
        "configured_target_count": configured_target_count,
        "credentials_configured": credentials_configured,
    }


async def monitoring_configuration_ready(cur) -> bool:
    """Check the database-controlled target switch and credentials."""
    return bool((await monitoring_configuration_state(cur))["configured"])


async def get_monitoring_runtime_state() -> dict[str, Any]:
    """Load sanitized runtime state without holding a connection during reads."""
    environment_allowed = monitoring_environment_allowed()
    if not environment_allowed:
        return {
            "environment_allowed": False,
            "enabled": False,
            "configured": False,
            "target_count": 0,
            "enabled_target_count": 0,
            "configured_target_count": 0,
            "credentials_configured": False,
        }

    from database import db_manager

    pool = db_manager.get_pool("online_data")
    conn = await pool.acquire()
    try:
        async with conn.cursor() as cur:
            state = await monitoring_configuration_state(cur)
    finally:
        pool.release(conn)
    return {"environment_allowed": True, **state}


async def _load_previous(cur, spreadsheet_id: int) -> tuple[Counter[MonitorVariant], bool]:
    await cur.execute(
        """
        SELECT business_key_hash, content_hash, community_hash,
               community, row_count
        FROM _txdocs_monitor_current
        WHERE spreadsheet_id=%s
        """,
        (spreadsheet_id,),
    )
    previous: Counter[MonitorVariant] = Counter()
    for row in await cur.fetchall():
        previous[
            MonitorVariant(
                business_key_hash=str(row[0]),
                content_hash=str(row[1]),
                community_hash=str(row[2]),
                community=str(row[3] or ""),
            )
        ] = int(row[4] or 0)
    await cur.execute(
        "SELECT 1 FROM _txdocs_monitor_runs "
        "WHERE spreadsheet_id=%s AND status='success' LIMIT 1",
        (spreadsheet_id,),
    )
    return previous, bool(await cur.fetchone())


async def _persist_success(
    conn,
    config: dict[str, Any],
    business_date,
    started_at: datetime,
    current: Counter[MonitorVariant],
    unkeyed: int,
    buckets: Counter[MonitorBusinessBucket],
    task_states: list[MonitorTaskState],
    stored_rows: Counter[MonitorStoredRow],
) -> None:
    async with conn.cursor() as cur:
        await conn.begin()
        try:
            previous, has_baseline = await _load_previous(cur, config["id"])
            await cur.execute(
                """
                SELECT business_key_hash, task_state
                FROM _txdocs_monitor_task_state
                WHERE source_id=%s AND parser_type=%s
                """,
                (config["id"], config["parser_type"]),
            )
            previous_states = {
                str(row[0]): str(row[1]) for row in await cur.fetchall()
            }
            state_baseline_exists = bool(previous_states)
            await cur.execute(
                """
                SELECT business_key_hash, COALESCE(SUM(effective_workload),0)
                FROM _txdocs_monitor_workload_ledger
                WHERE source_id=%s AND parser_type=%s
                GROUP BY business_key_hash
                """,
                (config["id"], config["parser_type"]),
            )
            historical_workload = {
                str(row[0]): int(row[1] or 0)
                for row in await cur.fetchall()
            }
            member_match_status = await _resolve_member_match_status(cur, task_states)
            delta = compare_monitor_snapshots(
                previous, current, has_baseline=has_baseline
            )
            await cur.execute(
                "DELETE FROM _txdocs_monitor_current WHERE spreadsheet_id=%s",
                (config["id"],),
            )
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if current:
                await cur.executemany(
                    """
                    INSERT INTO _txdocs_monitor_current (
                        spreadsheet_id, parser_type, business_key_hash,
                        content_hash, community_hash, community, row_count,
                        last_seen_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            config["id"], config["parser_type"],
                            variant.business_key_hash, variant.content_hash,
                            variant.community_hash, variant.community, count,
                            now,
                        )
                        for variant, count in current.items()
                    ],
                )
            await cur.execute(
                """
                INSERT INTO _txdocs_monitor_runs (
                    spreadsheet_id, parser_type, observed_date, status,
                    is_baseline, row_snapshot_version, row_count,
                    added_count, changed_count,
                    removed_count, unkeyed_count, error_code,
                    started_at, finished_at
                ) VALUES (%s,%s,%s,'success',%s,1,%s,%s,%s,%s,%s,'',%s,%s)
                """,
                (
                    config["id"], config["parser_type"], business_date,
                    int(not has_baseline), delta.current_total, delta.added,
                    delta.changed, delta.removed, unkeyed, started_at, now,
                ),
            )
            run_id = int(cur.lastrowid)
            if stored_rows:
                await cur.executemany(
                    """
                    INSERT IGNORE INTO _txdocs_monitor_row_versions (
                        source_id, parser_type, business_key_hash,
                        content_hash, values_json
                    ) VALUES (%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            config["id"], config["parser_type"],
                            stored.business_key_hash, stored.content_hash,
                            stored.values_json,
                        )
                        for stored in stored_rows
                    ],
                )
                await cur.executemany(
                    """
                    INSERT INTO _txdocs_monitor_run_rows (
                        run_id, source_id, parser_type, business_key_hash,
                        content_hash, row_count
                    ) VALUES (%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            run_id, config["id"], config["parser_type"],
                            stored.business_key_hash, stored.content_hash, count,
                        )
                        for stored, count in stored_rows.items()
                    ],
                )
            workload_rows = []
            for state in task_states:
                previous_state = previous_states.get(state.business_key_hash)
                transition = (
                    0
                    if (
                        state.identity_status != "matched"
                        or not state_baseline_exists
                    )
                    else effective_workload_transition(
                        previous_state, state.task_state
                    )
                )
                credit = min(
                    1,
                    transition,
                    max(0, 2 - historical_workload.get(
                        state.business_key_hash, 0
                    )),
                )
                if credit:
                    match_status = member_match_status.get(
                        (
                            _normalize_checker_name(state.checker_name).lower(),
                            str(state.community or "").strip(),
                        ),
                        "unmatched_member",
                    )
                    workload_rows.append((
                        business_date, state.source_id, state.parser_type,
                        state.business_key_hash, state.community_hash,
                        state.community, state.checker_name,
                        previous_state or "", state.task_state, credit,
                        match_status, run_id,
                    ))
            if workload_rows:
                await cur.executemany(
                    """
                    INSERT IGNORE INTO _txdocs_monitor_workload_ledger (
                        observed_date, source_id, parser_type, business_key_hash,
                        community_hash, community, checker_name, from_state,
                        to_state, effective_workload, member_match_status, run_id
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    workload_rows,
                )
            await cur.execute(
                "DELETE FROM _txdocs_monitor_task_state "
                "WHERE source_id=%s AND parser_type=%s",
                (config["id"], config["parser_type"]),
            )
            if task_states:
                await cur.executemany(
                    """
                    INSERT INTO _txdocs_monitor_task_state (
                        source_id, parser_type, business_key_hash, content_hash,
                        community_hash, community, checker_name, task_state,
                        unable_to_verify, identity_status, last_observed_date,
                        last_run_id
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            state.source_id, state.parser_type,
                            state.business_key_hash, state.content_hash,
                            state.community_hash, state.community,
                            state.checker_name, state.task_state,
                            int(state.unable_to_verify), state.identity_status,
                            business_date, run_id,
                        )
                        for state in task_states
                    ],
                )
            if delta.communities:
                await cur.executemany(
                    """
                    INSERT INTO _txdocs_monitor_run_communities (
                        run_id, community_hash, community, current_count,
                        added_count, changed_count, removed_count
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            run_id,
                            _hmac_digest("txdocs-monitor-community", community),
                            community,
                            counts["current"], counts["added"],
                            counts["changed"], counts["removed"],
                        )
                        for community, counts in delta.communities.items()
                    ],
                )
            if buckets:
                await cur.executemany(
                    """
                    INSERT INTO _txdocs_monitor_run_buckets (
                        run_id, community_hash, community, checker_name,
                        dispatch_date, task_state, unable_to_verify, row_count
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [
                        (
                            run_id,
                            _hmac_digest("txdocs-monitor-community", bucket.community),
                            bucket.community,
                            bucket.checker_name,
                            bucket.dispatch_date,
                            bucket.task_state,
                            int(bucket.unable_to_verify),
                            count,
                        )
                        for bucket, count in buckets.items()
                    ],
                )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise


def _safe_error_code(exc: BaseException) -> str:
    if isinstance(exc, MonitorStageError):
        return exc.code
    if isinstance(exc, asyncio.TimeoutError):
        return "read_timeout"
    if exc.__class__.__name__ == "TxDocsAPIError":
        code = str(getattr(exc, "code", None) or "api_error").strip()
        return f"txdocs_{code}"[:64]
    if isinstance(exc, ValueError):
        return "invalid_sheet_layout"
    return "monitor_failed"


async def _persist_failure(
    conn,
    config: dict[str, Any],
    business_date,
    started_at: datetime,
    code: str,
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO _txdocs_monitor_runs (
                spreadsheet_id, parser_type, observed_date, status,
                error_code, started_at, finished_at
            ) VALUES (%s,%s,%s,'failed',%s,%s,UTC_TIMESTAMP())
            """,
            (
                config["id"], config["parser_type"], business_date,
                code[:64], started_at,
            ),
        )
    await conn.commit()


async def _read_config(client: Any, config: dict[str, Any]):
    parser = get_parser(config["parser_type"])
    row_total = await client.get_sheet_row_total(config["file_id"], config["sheet_id"])
    if row_total is not None and row_total > settings.TXDOCS_MONITORING_MAX_ROWS_PER_SHEET:
        raise ValueError("腾讯监控表格超过允许的只读行数")
    columns = await client.resolve_column_layout(
        config["file_id"],
        config["sheet_id"],
        config["header_row"],
        parser.source_column_layouts(),
    )
    rows = await client.read_all_source_rows(
        config["file_id"],
        config["sheet_id"],
        config["header_row"],
        columns,
    )
    if len(rows) > settings.TXDOCS_MONITORING_MAX_ROWS_PER_SHEET:
        raise ValueError("腾讯监控表格超过允许的只读行数")
    return rows


async def get_txdocs_monitor_failure_codes_since(
    started_at: datetime,
) -> tuple[str, ...]:
    """Return privacy-safe failure codes recorded during a monitoring pass."""
    from database import db_manager

    report_pool = db_manager.get_pool("daily_report")
    report_conn = await report_pool.acquire()
    try:
        async with report_conn.cursor() as cur:
            await cur.execute(
                """
                SELECT DISTINCT error_code
                FROM _txdocs_monitor_runs
                WHERE status='failed' AND started_at >= %s AND error_code<>''
                ORDER BY error_code
                """,
                (started_at,),
            )
            return tuple(
                str(row[0]).strip()[:64]
                for row in await cur.fetchall()
                if row and str(row[0] or "").strip()
            )
    finally:
        report_pool.release(report_conn)


async def run_txdocs_statistics_once(
    target_ids: set[int] | None = None,
) -> int:
    """Run one read-only monitoring pass; return successful source count.

    ``target_ids`` is used only by the scheduler to honor each target's own
    interval.  A manual run leaves it unset and reads every enabled target.
    """
    if not monitoring_environment_allowed():
        return 0
    from database import db_manager
    from services.txdocs_client import TxDocsClient

    report_pool = db_manager.get_pool("daily_report")
    report_conn = await report_pool.acquire()
    lock_acquired = False
    client: Any | None = None
    try:
        async with report_conn.cursor() as cur:
            await cur.execute("SELECT GET_LOCK(%s, 0)", (LOCK_NAME,))
            lock_acquired = bool((await cur.fetchone() or [0])[0])
        if not lock_acquired:
            return 0

        credentials, configs, business_date = await _load_inputs(target_ids)
        if not credentials or not business_date:
            print("[TXDOCS_MONITOR] skipped code=credentials_unavailable")
            return 0
        client = TxDocsClient(**credentials, usage_source=USAGE_SOURCE)
        succeeded = 0
        for config in configs:
            started_at = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                try:
                    rows = await asyncio.wait_for(
                        _read_config(client, config),
                        timeout=max(10, settings.TXDOCS_MONITORING_SHEET_TIMEOUT_SECONDS),
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_read_failed", exc) from exc
                try:
                    snapshot, unkeyed = build_monitor_snapshot(
                        config["id"], config["parser_type"], rows
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_snapshot_failed", exc) from exc
                try:
                    buckets = build_monitor_business_buckets(
                        config["parser_type"], rows, business_date
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_buckets_failed", exc) from exc
                try:
                    task_states, ambiguous_count = build_monitor_task_states(
                        config["id"], config["parser_type"], rows, business_date
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_task_states_failed", exc) from exc
                try:
                    stored_rows = build_monitor_stored_rows(
                        config["id"], config["parser_type"], rows
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_row_snapshots_failed", exc) from exc
                try:
                    await _persist_success(
                        report_conn, config, business_date, started_at,
                        snapshot, unkeyed + ambiguous_count, buckets, task_states,
                        stored_rows,
                    )
                except Exception as exc:
                    raise MonitorStageError("monitor_persist_failed", exc) from exc
                succeeded += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = _safe_error_code(exc)
                await _persist_failure(
                    report_conn, config, business_date, started_at, code
                )
                print(
                    f"[TXDOCS_MONITOR] source={config['id']} "
                    f"status=failed code={code}"
                )
        return succeeded
    finally:
        if client is not None:
            await client.close()
        if lock_acquired:
            try:
                async with report_conn.cursor() as cur:
                    await cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
            except Exception:
                pass
        report_pool.release(report_conn)


async def run_txdocs_statistics_monitor() -> None:
    """Poll database-controlled targets in Production without restart."""
    if not monitoring_environment_allowed():
        return
    loop = asyncio.get_running_loop()
    next_due: dict[int, float] = {}
    while True:
        try:
            from database import db_manager

            pool = db_manager.get_pool("online_data")
            conn = await pool.acquire()
            try:
                async with conn.cursor() as cur:
                    targets = await _load_monitor_targets(cur, enabled_only=True)
            finally:
                pool.release(conn)
            enabled_ids = {int(target["id"]) for target in targets}
            now = loop.time()
            next_due = {
                target_id: due
                for target_id, due in next_due.items()
                if target_id in enabled_ids
            }
            due_targets: list[dict[str, Any]] = []
            for target in targets:
                target_id = int(target["id"])
                due = next_due.setdefault(target_id, now)
                if due <= now:
                    due_targets.append(target)
            for target in due_targets:
                target_id = int(target["id"])
                await run_txdocs_statistics_once({target_id})
                interval = max(60, min(86400, int(target.get("interval_seconds") or 600)))
                next_due[target_id] = loop.time() + interval
        except asyncio.CancelledError:
            raise
        except Exception:
            print("[TXDOCS_MONITOR] status=failed code=scheduler_iteration_failed")
        now = loop.time()
        waits = [due - now for due in next_due.values() if due > now]
        interval = min(waits, default=MONITOR_CONFIG_POLL_SECONDS)
        await asyncio.sleep(
            max(1, min(interval, MONITOR_CONFIG_POLL_SECONDS))
        )


async def _configured_monitor_source_ids(
    parser_types: list[str] | None = None,
    *,
    enabled_only: bool = True,
) -> list[int]:
    """Return configured target IDs in the requested enabled/type scope."""
    from database import db_manager

    pool = db_manager.get_pool("online_data")
    conn = await pool.acquire()
    try:
        async with conn.cursor() as cur:
            query = "SELECT id FROM _txdocs_monitor_target"
            clauses: list[str] = []
            params: tuple[Any, ...] = ()
            if enabled_only:
                clauses.append("enabled=1")
            if parser_types:
                clauses.append("parser_type IN (" + ",".join(
                    ["%s"] * len(parser_types)
                ) + ")")
                params = tuple(parser_types)
            await cur.execute(
                query + (" WHERE " + " AND ".join(clauses) if clauses else "") +
                " ORDER BY id",
                params,
            )
            ids = [int(row[0]) for row in await cur.fetchall()]
    except Exception:
        ids = []
    finally:
        pool.release(conn)
    return ids


async def _versioned_monitor_window(
    cur,
    last_legacy_date: str,
    end_date: str,
    targets: list[tuple[int, str]],
) -> tuple[str, str] | None:
    """Find a shared opening and closing observation across all selected targets."""
    marks = ", ".join(["(%s, %s)"] * len(targets))
    await cur.execute(
        f"""
        WITH versioned_target_days AS (
            SELECT spreadsheet_id, parser_type, observed_date
            FROM _txdocs_monitor_runs
            WHERE status='success'
              AND observed_date BETWEEN %s AND %s
              AND (spreadsheet_id, parser_type) IN ({marks})
            GROUP BY spreadsheet_id, parser_type, observed_date
            HAVING MAX(CASE WHEN row_snapshot_version=1 THEN id END)=MAX(id)
        )
        SELECT observed_date
        FROM (
            SELECT observed_date
            FROM versioned_target_days
            GROUP BY observed_date
            HAVING COUNT(*)=%s
        ) AS common_days
        ORDER BY observed_date
        """,
        (last_legacy_date, end_date, *(part for target in targets for part in target), len(targets)),
    )
    common_dates = [date.fromisoformat(str(row[0])[:10]) for row in await cur.fetchall()]
    if len(common_dates) < 2:
        return None
    closing = common_dates[-1]
    opening = closing
    for previous in reversed(common_dates[:-1]):
        if opening - previous != timedelta(days=1):
            break
        opening = previous
    if opening == closing:
        return None
    return (opening + timedelta(days=1)).isoformat(), closing.isoformat()


async def get_txdocs_business_overlay(
    start_date: str,
    end_date: str,
    parser_types: list[str],
    communities: list[str] | None,
    inspector: str | None = None,
    *,
    configured_source_ids: list[int] | None = None,
    partial_history_targets: list[tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Return retained external task counts for overlaying local statistics.

    The latest successful snapshot before the period establishes opening work
    per source. Latest in-period rows and completion transitions survive
    subsequent removal from the source.
    """
    result = {
        "available": False,
        "history_complete": True,
        "history_blocked_dates": [],
        "total_tasks": 0,
        "carryover_tasks": 0,
        "new_tasks": 0,
        "changed_tasks": 0,
        "pending_tasks": 0,
        "completed_tasks": 0,
        "last_success_at": None,
        "communities": {},
    }
    if not monitoring_environment_allowed():
        return result
    valid_types = [item for item in dict.fromkeys(parser_types) if item in TASK_WORKFLOWS]
    if not valid_types:
        return result
    if communities is not None and not communities:
        return result
    source_ids = configured_source_ids
    if source_ids is not None and not source_ids:
        return result

    from database import db_manager

    type_marks = ", ".join(["%s"] * len(valid_types))
    partial_targets: list[tuple[int, str]] = []

    def source_filter(id_column: str, type_column: str) -> tuple[str, tuple[Any, ...]]:
        if partial_targets:
            marks = ", ".join(["(%s, %s)"] * len(partial_targets))
            return (
                f" AND ({id_column}, {type_column}) IN ({marks})",
                tuple(part for target in partial_targets for part in target),
            )
        if source_ids is not None:
            marks = ", ".join(["%s"] * len(source_ids))
            return f" AND {id_column} IN ({marks})", tuple(source_ids)
        return "", ()

    pool = db_manager.get_pool("daily_report")
    conn = await pool.acquire()
    try:
        async with conn.cursor() as cur:
            # Resolve row communities at read time so historical rows follow
            # current formal-name and alias configuration.
            try:
                alias_lookup = await get_community_alias_lookup(cur)
            except Exception:
                # A rolling deployment may briefly expose the monitor before
                # the organization tables are available.  Keep the raw labels
                # rather than making the whole statistics endpoint fail.
                alias_lookup = {}
            allowed_communities = (
                None
                if communities is None
                else {
                    canonical_monitor_community(value, alias_lookup)
                    for value in communities
                    if str(value or "").strip()
                }
            )
            # A multi-day report needs task identities to preserve a task
            # that completed and disappeared from a later source snapshot.
            # Legacy runs only stored aggregate buckets, so using them here
            # would silently drop completed work or double-count carryover.
            # Keep single-day reports compatible. For the summary UI, recover
            # the shared versioned suffix without treating it as a full period.
            opening_clause = ""
            opening_params: tuple[str, ...] = ()
            if start_date != end_date:
                legacy_clause = ""
                legacy_params: list[Any] = [start_date, end_date, *valid_types]
                if source_ids is not None:
                    legacy_clause = (
                        " AND run.spreadsheet_id IN ("
                        + ", ".join(["%s"] * len(source_ids))
                        + ")"
                    )
                    legacy_params.extend(source_ids)
                try:
                    await cur.execute(
                        """
                        SELECT DISTINCT run.observed_date
                        FROM _txdocs_monitor_runs AS run
                        WHERE run.status='success'
                          AND run.observed_date BETWEEN %s AND %s
                          AND run.parser_type IN ("""
                        + type_marks
                        + ")"
                        + legacy_clause
                        + " AND run.row_snapshot_version=0 ORDER BY run.observed_date",
                        tuple(legacy_params),
                    )
                    legacy_dates = [
                        str(row[0])[:10] for row in await cur.fetchall()
                    ]
                except Exception:
                    # Rolling deployments without the version column cannot
                    # claim a complete multi-day history.
                    return {
                        **result,
                        "history_complete": False,
                        "message": "外部历史快照缺少任务级版本信息，无法安全计算区间汇总",
                    }
                if legacy_dates:
                    result.update({
                        "history_complete": False,
                        "history_blocked_dates": legacy_dates,
                        "message": (
                            "所选区间包含仅保存汇总桶的旧版外部快照，"
                            "无法精确恢复任务状态变化"
                        ),
                    })
                    targets = list(dict.fromkeys(
                        (source_id, kind) for source_id, kind in (partial_history_targets or [])
                        if kind in valid_types and (source_ids is None or source_id in source_ids)
                    ))
                    if not targets:
                        return result
                    last_legacy_date = legacy_dates[-1]
                    try:
                        window = await _versioned_monitor_window(cur, last_legacy_date, end_date, targets)
                    except Exception:
                        # Do not assume coverage if it could not be established.
                        return result
                    if window is None:
                        return result
                    start_date, end_date = window
                    partial_targets = targets
                    # On this shared baseline day, every selected source has
                    # a versioned snapshot. Earlier runs must not fill a gap.
                    opening_clause = "AND source_run.observed_date = %s"
                    opening_params = ((date.fromisoformat(start_date) - timedelta(days=1)).isoformat(),)
            run_source_clause, source_params = source_filter(
                "source_run.spreadsheet_id", "source_run.parser_type"
            )
            try:
                await cur.execute(
                    f"""
                    WITH report_runs AS (
                        SELECT source_run.spreadsheet_id, source_run.parser_type,
                               MAX(source_run.id) AS run_id, 1 AS is_opening
                        FROM _txdocs_monitor_runs source_run
                        WHERE source_run.status='success'
                          AND source_run.row_snapshot_version=1
                          AND source_run.observed_date<%s
                          {opening_clause}
                          AND source_run.parser_type IN ({type_marks})
                          {run_source_clause}
                        GROUP BY source_run.spreadsheet_id, source_run.parser_type
                        UNION ALL
                        SELECT source_run.spreadsheet_id, source_run.parser_type,
                               source_run.id AS run_id, 0 AS is_opening
                        FROM _txdocs_monitor_runs source_run
                        WHERE source_run.status='success'
                          AND source_run.row_snapshot_version=1
                          AND source_run.observed_date BETWEEN %s AND %s
                          AND source_run.parser_type IN ({type_marks})
                          {run_source_clause}
                    ), latest_task_runs AS (
                        SELECT run_row.source_id, run_row.parser_type,
                               run_row.business_key_hash, report_run.is_opening,
                               MAX(report_run.run_id) AS run_id
                        FROM report_runs report_run
                        JOIN _txdocs_monitor_run_rows run_row
                          ON run_row.run_id=report_run.run_id
                         AND run_row.source_id=report_run.spreadsheet_id
                         AND run_row.parser_type=report_run.parser_type
                        GROUP BY run_row.source_id, run_row.parser_type,
                                 run_row.business_key_hash, report_run.is_opening
                    )
                    SELECT run_row.source_id, run_row.parser_type,
                           run_row.business_key_hash, row_version.values_json,
                           run_row.row_count, latest.is_opening
                    FROM latest_task_runs latest
                    JOIN _txdocs_monitor_run_rows run_row
                      ON run_row.run_id=latest.run_id
                     AND run_row.source_id=latest.source_id
                     AND run_row.parser_type=latest.parser_type
                     AND run_row.business_key_hash=latest.business_key_hash
                    JOIN _txdocs_monitor_row_versions row_version
                      ON row_version.source_id=run_row.source_id
                     AND row_version.parser_type=run_row.parser_type
                     AND row_version.business_key_hash=run_row.business_key_hash
                     AND row_version.content_hash=run_row.content_hash
                    """,
                    (
                        start_date, *opening_params, *valid_types, *source_params,
                        start_date, end_date, *valid_types, *source_params,
                    ),
                )
                retained_rows = await cur.fetchall()
            except Exception:
                # Older rolling deployments may not have created the row
                # snapshot tables yet. Keep the report readable until startup
                # completes the idempotent schema creation.
                return result

            try:
                await cur.execute(
                    f"""
                    SELECT run.parser_type, bucket.community,
                           bucket.checker_name, bucket.dispatch_date,
                           bucket.task_state, bucket.unable_to_verify,
                           SUM(bucket.row_count)
                    FROM _txdocs_monitor_runs run
                    JOIN (
                        SELECT source_run.spreadsheet_id,
                               source_run.parser_type, MAX(source_run.id) AS id
                        FROM _txdocs_monitor_runs source_run
                        WHERE source_run.status='success'
                          AND source_run.row_snapshot_version=0
                          AND source_run.observed_date BETWEEN %s AND %s
                          AND source_run.parser_type IN ({type_marks})
                          {run_source_clause}
                          AND NOT EXISTS (
                              SELECT 1
                              FROM _txdocs_monitor_runs versioned_run
                              WHERE versioned_run.spreadsheet_id=source_run.spreadsheet_id
                                AND versioned_run.parser_type=source_run.parser_type
                                AND versioned_run.status='success'
                                AND versioned_run.row_snapshot_version=1
                                AND versioned_run.observed_date<=%s
                          )
                        GROUP BY source_run.spreadsheet_id,
                                 source_run.parser_type
                    ) latest ON latest.id=run.id
                    JOIN _txdocs_monitor_run_buckets bucket
                      ON bucket.run_id=run.id
                    GROUP BY run.parser_type, bucket.community,
                             bucket.checker_name, bucket.dispatch_date,
                             bucket.task_state, bucket.unable_to_verify
                    """,
                    (start_date, end_date, *valid_types, *source_params, end_date),
                )
                legacy_bucket_rows = await cur.fetchall()
            except Exception:
                return result

            def empty_metrics() -> dict[str, Any]:
                return {
                    "total": 0, "carryover": 0, "new": 0,
                    "pending": 0, "unchecked": 0, "checked": 0,
                    "completed": 0, "unable_to_verify": 0, "changed": 0,
                    "sources": ["txdocs_readonly"],
                }

            metrics: dict[str, dict[str, Any]] = defaultdict(empty_metrics)
            assignee_metrics: dict[str, dict[str, dict[str, Any]]] = defaultdict(
                lambda: defaultdict(empty_metrics)
            )
            completion_source_clause, completion_sources = source_filter(
                "source_id", "parser_type",
            )
            await cur.execute(
                """
                SELECT DISTINCT source_id, parser_type, business_key_hash
                FROM _txdocs_monitor_workload_ledger
                WHERE observed_date BETWEEN %s AND %s
                  AND to_state='completed'
                  AND parser_type IN ("""
                + type_marks
                + ")"
                + completion_source_clause,
                (start_date, end_date, *valid_types, *completion_sources),
            )
            completed_task_keys = {
                (int(source_id), str(parser_type), str(business_key_hash))
                for source_id, parser_type, business_key_hash
                in await cur.fetchall()
            }

            grouped_rows: dict[str, list[MonitorReportRow]] = defaultdict(list)
            for (
                source_id, kind, business_key, values_json, row_count, is_opening,
            ) in retained_rows:
                task_key = (int(source_id), str(kind), str(business_key))
                grouped_rows[task_key[1]].append((
                    task_key, values_json, int(row_count), bool(is_opening),
                ))
            for parser_type, rows_for_type in grouped_rows.items():
                type_totals, type_assignees = aggregate_monitor_window_rows(
                    parser_type, rows_for_type, alias_lookup, allowed_communities, inspector,
                    completed_task_keys=completed_task_keys,
                )
                for community, item in type_totals.items():
                    for key in (
                        "total", "carryover", "new", "pending", "unchecked",
                        "checked", "completed", "unable_to_verify", "changed",
                    ):
                        metrics[community][key] += item[key]
                for community, checkers in type_assignees.items():
                    for checker, item in checkers.items():
                        for key in (
                            "total", "carryover", "new", "pending", "unchecked",
                            "checked", "completed", "unable_to_verify", "changed",
                        ):
                            assignee_metrics[community][checker][key] += item[key]

            inspector_filter = _normalize_checker_name(inspector)
            legacy_facts: list[dict[str, Any]] = []
            for (
                _parser_type, community, checker_name, dispatch_date,
                task_state, unable_to_verify, row_count,
            ) in legacy_bucket_rows:
                name = canonical_monitor_community(community, alias_lookup)
                if allowed_communities is not None and name not in allowed_communities:
                    continue
                checker = _normalize_checker_name(checker_name)
                if inspector_filter and checker != inspector_filter:
                    continue
                count = max(0, int(row_count or 0))
                dispatch_text = str(dispatch_date or "")[:10]
                legacy_facts.append({
                    "community": name,
                    "checker": checker,
                    "state": str(task_state or "unchecked"),
                    "count": count,
                    "carryover": bool(dispatch_text and dispatch_text < start_date),
                    "new": start_date <= dispatch_text <= end_date,
                    "changed": False,
                    "unable_to_verify": bool(unable_to_verify),
                })
            legacy_totals, legacy_assignees = aggregate_summary_task_facts(
                legacy_facts, source="txdocs_readonly"
            )
            for community, item in legacy_totals.items():
                for key in (
                    "total", "carryover", "new", "pending", "unchecked",
                    "checked", "completed", "unable_to_verify", "changed",
                ):
                    metrics[community][key] += item[key]
            for community, checkers in legacy_assignees.items():
                for checker, item in checkers.items():
                    for key in (
                        "total", "carryover", "new", "pending", "unchecked",
                        "checked", "completed", "unable_to_verify", "changed",
                    ):
                        assignee_metrics[community][checker][key] += item[key]

            inspector_filter = _normalize_checker_name(inspector)
            workload_source_clause, workload_sources = source_filter(
                "ledger.source_id", "ledger.parser_type",
            )
            checker_filter = ""
            checker_params: list[Any] = []
            if inspector_filter:
                checker_filter = " AND LOWER(TRIM(ledger.checker_name))=LOWER(TRIM(%s))"
                checker_params.append(inspector_filter)
            await cur.execute(
                f"""
                WITH ranked_transitions AS (
                    SELECT ledger.community, ledger.checker_name,
                           ROW_NUMBER() OVER (
                               PARTITION BY ledger.source_id,
                                            ledger.parser_type,
                                            ledger.business_key_hash
                               ORDER BY ledger.observed_date DESC,
                                        ledger.run_id DESC
                           ) AS task_rank
                    FROM _txdocs_monitor_workload_ledger ledger
                    WHERE ledger.observed_date BETWEEN %s AND %s
                      AND ledger.parser_type IN ({type_marks})
                      {workload_source_clause}
                      {checker_filter}
                )
                SELECT community, checker_name, COUNT(*)
                FROM ranked_transitions
                WHERE task_rank=1
                GROUP BY community, checker_name
                """,
                (
                    start_date, end_date, *valid_types, *workload_sources,
                    *checker_params,
                ),
            )
            for community, _checker, changed in await cur.fetchall():
                name = canonical_monitor_community(community, alias_lookup)
                if allowed_communities is not None and name not in allowed_communities:
                    continue
                assignee = _normalize_checker_name(_checker)
                if inspector_filter and assignee != inspector_filter:
                    continue
                metrics[name]["changed"] += int(changed or 0)
                assignee_metrics[name][assignee]["changed"] += int(changed or 0)

            await cur.execute(
                f"""
                SELECT MAX(run.finished_at)
                FROM _txdocs_monitor_runs run
                JOIN (
                    SELECT source_run.spreadsheet_id,
                           source_run.parser_type, MAX(source_run.id) AS id
                    FROM _txdocs_monitor_runs source_run
                    WHERE source_run.status='success'
                      AND source_run.observed_date<=%s
                      AND (source_run.row_snapshot_version=1 OR source_run.observed_date>=%s)
                      AND source_run.parser_type IN ({type_marks})
                      {run_source_clause}
                    GROUP BY source_run.spreadsheet_id,
                             source_run.parser_type
                ) latest ON latest.id=run.id
                """,
                (end_date, start_date, *valid_types, *source_params),
            )
            last_success = (await cur.fetchone() or [None])[0]
    finally:
        pool.release(conn)

    # A successful empty sheet (or a sheet whose rows have no usable business
    # key) is still a valid zero-count overlay.  Only the absence of a
    # successful source run means that the overlay is unavailable.
    if last_success is None:
        return result

    totals = {key: 0 for key in ("total_tasks", "carryover_tasks", "new_tasks", "changed_tasks", "pending_tasks", "completed_tasks", "unable_to_verify_tasks")}
    for community, item in metrics.items():
        if not partial_targets:
            item["assignees"] = dict(assignee_metrics.get(community, {}))
        result["communities"][community] = item
        totals["total_tasks"] += item["total"]
        totals["carryover_tasks"] += item["carryover"]
        totals["new_tasks"] += item["new"]
        totals["changed_tasks"] += item["changed"]
        totals["pending_tasks"] += item["pending"]
        totals["completed_tasks"] += item["completed"]
        totals["unable_to_verify_tasks"] += item["unable_to_verify"]
    result.update(totals)
    result["available"] = True
    if not result["history_complete"]:
        result["history_coverage"] = {"start_date": start_date, "end_date": end_date}
    result["last_success_at"] = (
        last_success.isoformat() + "Z" if last_success is not None else None
    )
    return result


async def get_txdocs_statistics_overview(
    start_date: str,
    end_date: str,
    parser_types: list[str],
    communities: list[str] | None,
    *,
    configuration_ready: bool | None = None,
    monitoring_enabled: bool | None = None,
    environment_allowed: bool | None = None,
) -> dict[str, Any]:
    """Return aggregate monitoring metrics without exposing remote row text."""
    runtime_allowed = (
        monitoring_environment_allowed()
        if environment_allowed is None
        else bool(environment_allowed)
    )
    database_enabled = (
        bool(configuration_ready)
        if monitoring_enabled is None
        else bool(monitoring_enabled)
    )
    base = {
        "enabled": bool(runtime_allowed and database_enabled),
        "configured": bool(configuration_ready) if configuration_ready is not None else False,
        "status": "disabled",
        "start_date": start_date,
        "end_date": end_date,
        "current_rows": 0,
        "added_rows": 0,
        "changed_rows": 0,
        "removed_rows": 0,
        "successful_reads": 0,
        "failed_reads_in_range": 0,
        "failed_sources": 0,
        "last_success_at": None,
        "daily_read_coverage": [],
        "daily_snapshots_by_community": [],
        "is_stale": False,
        "message": "腾讯表只读监控未启用",
    }
    if not runtime_allowed:
        return {
            **base,
            "message": "当前环境不允许启用腾讯表只读监控",
        }
    if not database_enabled:
        return base
    if configuration_ready is False:
        return {
            **base,
            "status": "misconfigured",
            "message": "腾讯表只读监控的固定白名单或只读凭据尚未就绪",
        }
    valid_types = [item for item in dict.fromkeys(parser_types) if item in PARSER_REGISTRY]
    if not valid_types:
        return {**base, "status": "unavailable", "message": "当前业务类型没有外部监控数据"}

    type_marks = ", ".join(["%s"] * len(valid_types))
    source_ids = await _configured_monitor_source_ids(valid_types)
    community_clause = ""
    community_params: list[str] = []
    if communities is not None:
        if not communities:
            return {**base, "status": "healthy", "message": "当前范围没有可见社区"}
        community_marks = ", ".join(["%s"] * len(communities))
        community_clause = f" AND community IN ({community_marks})"
        community_params = communities

    from database import db_manager

    pool = db_manager.get_pool("daily_report")
    conn = await pool.acquire()
    try:
        async with conn.cursor() as cur:
            if not source_ids:
                return {**base, "status": "healthy", "message": "尚未建立外部成功快照"}
            source_marks = ", ".join(["%s"] * len(source_ids))
            await cur.execute(
                f"""
                SELECT COALESCE(SUM(row_count),0)
                FROM _txdocs_monitor_current
                WHERE parser_type IN ({type_marks})
                  AND spreadsheet_id IN ({source_marks})
                  {community_clause}
                """,
                (*valid_types, *source_ids, *community_params),
            )
            current_rows = int((await cur.fetchone() or [0])[0] or 0)
            await cur.execute(
                f"""
                SELECT COALESCE(SUM(c.added_count),0),
                       COALESCE(SUM(c.changed_count),0),
                       COALESCE(SUM(c.removed_count),0)
                FROM _txdocs_monitor_run_communities AS c
                JOIN _txdocs_monitor_runs AS r ON r.id=c.run_id
                WHERE r.status='success'
                  AND r.is_baseline=0
                  AND r.observed_date BETWEEN %s AND %s
                  AND r.parser_type IN ({type_marks})
                  AND r.spreadsheet_id IN ({source_marks})
                  {community_clause}
                """,
                (
                    start_date, end_date, *valid_types, *source_ids,
                    *community_params,
                ),
            )
            aggregate = await cur.fetchone() or (0, 0, 0)
            await cur.execute(
                f"""
                SELECT COALESCE(SUM(status='success'),0),
                       COALESCE(SUM(status='failed'),0)
                FROM _txdocs_monitor_runs
                WHERE observed_date BETWEEN %s AND %s
                  AND parser_type IN ({type_marks})
                  AND spreadsheet_id IN ({source_marks})
                """,
                (start_date, end_date, *valid_types, *source_ids),
            )
            range_run_counts = await cur.fetchone() or (0, 0)
            successful_reads = int(range_run_counts[0] or 0)
            failed_reads_in_range = int(
                range_run_counts[1] if len(range_run_counts) > 1 else 0
            )
            await cur.execute(
                f"""
                SELECT MAX(finished_at), COUNT(*)
                FROM _txdocs_monitor_runs
                WHERE status='success'
                  AND parser_type IN ({type_marks})
                  AND spreadsheet_id IN ({source_marks})
                """,
                (*valid_types, *source_ids),
            )
            success_row = await cur.fetchone() or (None, 0)
            await cur.execute(
                f"""
                SELECT COUNT(*)
                FROM _txdocs_monitor_runs AS latest
                JOIN (
                    SELECT spreadsheet_id, MAX(id) AS id
                    FROM _txdocs_monitor_runs
                    WHERE parser_type IN ({type_marks})
                      AND spreadsheet_id IN ({source_marks})
                    GROUP BY spreadsheet_id
                ) AS selected ON selected.id=latest.id
                WHERE latest.status='failed'
                """,
                (*valid_types, *source_ids),
            )
            failed_sources = int((await cur.fetchone() or [0])[0] or 0)
            daily_read_coverage = []
            daily_snapshots = []
            await cur.execute(
                f"""
                SELECT observed_date,
                       SUM(status='success'), SUM(status='failed'),
                       COUNT(DISTINCT CASE WHEN status='success'
                                           THEN spreadsheet_id END)
                FROM _txdocs_monitor_runs
                WHERE observed_date BETWEEN %s AND %s
                  AND parser_type IN ({type_marks})
                  AND spreadsheet_id IN ({source_marks})
                GROUP BY observed_date ORDER BY observed_date
                """,
                (start_date, end_date, *valid_types, *source_ids),
            )
            daily_read_coverage = build_daily_read_coverage(
                await cur.fetchall(), start_date, end_date, len(source_ids),
            )
            try:
                alias_lookup = await get_community_alias_lookup(cur)
            except Exception:
                alias_lookup = {}
            try:
                alias_branches = []
                alias_params: list[str] = []
                for alias, formal in alias_lookup.items():
                    if alias != formal:
                        alias_branches.append("WHEN bucket.community=%s THEN %s")
                        alias_params.extend((alias, formal))
                community_expression = "CASE "
                if alias_branches:
                    community_expression += " ".join(alias_branches) + " "
                community_expression += (
                    "ELSE COALESCE(NULLIF(TRIM(bucket.community),''),'未分配社区') END"
                )
                await cur.execute(
                    f"""
                    WITH ranked_runs AS (
                        SELECT id, spreadsheet_id, parser_type, observed_date,
                               ROW_NUMBER() OVER (
                                   PARTITION BY spreadsheet_id, parser_type, observed_date
                                   ORDER BY finished_at DESC, id DESC
                               ) AS snapshot_rank
                        FROM _txdocs_monitor_runs
                        WHERE status='success'
                          AND observed_date BETWEEN %s AND %s
                          AND parser_type IN ({type_marks})
                          AND spreadsheet_id IN ({source_marks})
                    ), labeled_buckets AS (
                        SELECT run.observed_date, run.spreadsheet_id,
                               run.parser_type,
                               {community_expression} AS community,
                               bucket.row_count
                        FROM ranked_runs run
                        JOIN _txdocs_monitor_run_buckets bucket
                          ON bucket.run_id=run.id
                        WHERE run.snapshot_rank=1
                    ), snapshot_community AS (
                        SELECT observed_date, spreadsheet_id, parser_type,
                               community, SUM(row_count) AS row_count
                        FROM labeled_buckets
                        GROUP BY observed_date, spreadsheet_id,
                                 parser_type, community
                    )
                    SELECT observed_date, spreadsheet_id, parser_type,
                           community, row_count
                    FROM snapshot_community
                    ORDER BY observed_date, parser_type, community, spreadsheet_id
                    """,
                    (
                        start_date, end_date, *valid_types, *source_ids,
                        *alias_params,
                    ),
                )
                daily_snapshots = canonicalize_daily_snapshot_rows(
                    await cur.fetchall(), alias_lookup, communities,
                )
            except Exception:
                # Keep current monitor status available if historical buckets are absent.
                daily_snapshots = []
    finally:
        pool.release(conn)

    last_success = success_row[0]
    if last_success is None:
        return {
            **base,
            "status": "awaiting_first_snapshot",
            "message": "腾讯表只读监控尚未取得首个成功快照",
            "failed_sources": failed_sources,
        }
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_after = max(300, settings.TXDOCS_MONITORING_INTERVAL_SECONDS * 2)
    is_stale = (now - last_success).total_seconds() > stale_after
    status = "error" if failed_sources else ("stale" if is_stale else "healthy")
    message = {
        "healthy": "腾讯表只读监控正常",
        "stale": "腾讯表监控数据已超过预期刷新时间，当前保留最后成功结果",
        "error": "部分腾讯表读取失败，当前保留最后成功结果",
    }[status]
    return {
        **base,
        "status": status,
        "current_rows": current_rows,
        "added_rows": int(aggregate[0] or 0),
        "changed_rows": int(aggregate[1] or 0),
        "removed_rows": int(aggregate[2] or 0),
        "successful_reads": successful_reads,
        "failed_reads_in_range": failed_reads_in_range,
        "failed_sources": failed_sources,
        "daily_read_coverage": daily_read_coverage,
        "daily_snapshots_by_community": daily_snapshots,
        "last_success_at": last_success.isoformat() + "Z",
        "is_stale": is_stale,
        "message": message,
    }
