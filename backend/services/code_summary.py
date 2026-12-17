"""Read-only Peace Code and Manager Code acquisition and aggregation."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any, Awaitable, Callable

import httpx

from config import settings
from services.qmf_registration import normalize_identity, valid_identity
from services.visit_source import _is_expected_police_station


SOURCE_META = {
    "peace": {
        "endpoint": "/api/wicket/queryWicketRegisterList",
        "identity": "idCard",
        "time": "comparisonTime",
        "update_fields": ("updateDate",),
        # terminal is the scan channel (WeChat/Alipay). location is the
        # collection point used for patrol, hall and social-area metrics.
        "required": ("idCard", "location", "population", "comparisonTime"),
        "station_fields": ("assignJgmc", "jgmc"),
    },
    "manager": {
        "endpoint": "/api/gjm/queryZhUserList",
        "identity": "zhUserIdCard",
        "time": "comparisonTime",
        "update_fields": ("updateDate", "updateTime"),
        "required": ("zhUserIdCard", "gjUserName", "population", "comparisonTime"),
        "station_fields": ("pcsname", "jgmc"),
    },
}

CLASSIFIER_VERSION = "v4"
MANAGER_V2_CLASSIFIER_VERSION = "manager-v2"
MANAGER_V2_INSTRUCTION_RESULTS = {"地址不一致", "手机号码不一致", "未登记"}
PAGE_SIZE = 200
# Manager-code instruction metrics include records that need address
# correction.  Keep this classifier in one place so the dashboard and export
# paths use the same business definition.
INSTRUCTION_RESULTS = {"流口未登记", "流口已注销", "地址待变更"}

# High-confidence location markers. They are intentionally evaluated only
# after the maintained place directory, so a future directory entry can
# override a broad suffix without changing the classifier code.
SOCIAL_LOCATION_MARKERS = (
    "有限公司",
    "有限责任公司",
    "文化娱乐",
    "餐娱馆",
    "歌厅",
    "ktv",
    "酒吧",
    "娱乐会所",
    "休闲会所",
    "商场",
    "超市",
    "酒店",
    "宾馆",
    "饭店",
    "餐厅",
    "网吧",
    "足浴",
    "棋牌室",
    "洗浴",
    "医院",
    "学校",
    "幼儿园",
    "园区",
    "市场",
    "银行",
    "营业厅",
    "体育馆",
    "影城",
    "影院",
)


class CodeSummaryError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _text(value: Any) -> str:
    return str(value or "").strip()


def normalize_label(value: Any) -> str:
    text = unicodedata.normalize("NFKC", _text(value)).lower()
    return re.sub(r"[\s\u3000,，。．.、;；:：()（）\[\]【】\-—_]+", "", text)


def parse_source_datetime(value: Any, field: str) -> datetime:
    text = _text(value).replace("T", " ").removesuffix("Z")
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise CodeSummaryError("schema_changed", f"来源字段 {field} 不是有效时间") from exc


def _stable_id(value: Any) -> tuple[int, int | str]:
    text = _text(value)
    return (0, int(text)) if text.isdigit() else (1, text)


def classify_location(
    value: Any,
    *,
    personnel_names: set[str],
    place_names: set[str],
    manual_labels: dict[str, str] | None = None,
) -> str:
    raw = _text(value)
    normalized = normalize_label(raw)
    manual_key = normalized or "__empty__"
    if manual_labels and manual_key in manual_labels:
        return manual_labels[manual_key]
    if normalized == normalize_label("滨湖所接警大厅"):
        return "dispatch_hall"
    if normalized == normalize_label("苏州湾大厦"):
        return "household_hall"
    place_match = normalized in place_names
    if place_match:
        return "social"
    # Social locations are more reliably identified by a maintained
    # directory or an organization/venue marker than by the weak name-shape
    # fallback used for patrol. Evaluate them before personnel matching.
    if any(marker in normalized for marker in SOCIAL_LOCATION_MARKERS):
        return "social"
    if normalized in personnel_names:
        return "patrol"
    if re.fullmatch(r"[\u4e00-\u9fff]{2}", raw):
        return "patrol"
    if re.fullmatch(r"[\u4e00-\u9fff]{6}", raw):
        return "social"
    return "unclassified"


def classify_terminal(
    value: Any,
    *,
    personnel_names: set[str],
    place_names: set[str],
    manual_labels: dict[str, str] | None = None,
) -> str:
    """Backward-compatible alias for callers using the old function name."""
    return classify_location(
        value,
        personnel_names=personnel_names,
        place_names=place_names,
        manual_labels=manual_labels,
    )


def _date_rows(start_date: date, end_date: date) -> dict[date, dict[str, int]]:
    result: dict[date, dict[str, int]] = {}
    current = start_date
    while current <= end_date:
        result[current] = {
            "raw_count": 0,
            "total_people": 0,
            "patrol_scan_count": 0,
            "dispatch_hall_scan_count": 0,
            "household_hall_scan_count": 0,
            "social_scan_count": 0,
            "unclassified_scan_count": 0,
            "active_accounts": 0,
            "instruction_count": 0,
            "new_registration_count": 0,
            "excluded_identity_count": 0,
            "duplicate_removed_count": 0,
        }
        current += timedelta(days=1)
    return result


def validate_source_scope(kind: str, row: dict[str, Any]) -> None:
    station_values = [_text(row.get(field)) for field in SOURCE_META[kind]["station_fields"]]
    if not any(_is_expected_police_station(value) for value in station_values if value):
        raise CodeSummaryError("scope_mismatch", "来源记录不属于滨湖新城派出所")


def aggregate_rows(
    kind: str,
    rows: list[dict[str, Any]],
    start_date: date,
    end_date: date,
    *,
    personnel_names: set[str] | None = None,
    place_names: set[str] | None = None,
    manual_labels: dict[str, str] | None = None,
    new_registration_counts: dict[date, int] | None = None,
    skip_out_of_range: bool = False,
    manager_lookup: Callable[[Any, datetime], set[str]] | None = None,
) -> dict[str, Any]:
    if kind not in SOURCE_META:
        raise CodeSummaryError("invalid_source", "不支持的码数据来源")
    meta = SOURCE_META[kind]
    manager_v2 = kind == "manager" and manager_lookup is not None
    required = ("zhUserIdCard", "residenceAddress", "population", "comparisonTime") if manager_v2 else meta["required"]
    personnel_names = personnel_names or set()
    place_names = place_names or set()
    manual_labels = manual_labels or {}
    new_registration_counts = new_registration_counts or {}
    daily = _date_rows(start_date, end_date)
    candidates: dict[tuple[date, str], tuple[tuple, dict[str, Any]]] = {}
    valid_rows_by_date: defaultdict[date, int] = defaultdict(int)
    invalid_time_count = 0
    out_of_range_count = 0
    in_range_raw_count = 0

    for row in rows:
        if not isinstance(row, dict):
            raise CodeSummaryError("schema_changed", "来源记录结构无效")
        missing_keys = [field for field in required if field not in row]
        if missing_keys:
            raise CodeSummaryError("schema_changed", "来源必填字段发生变化")
        validate_source_scope(kind, row)
        try:
            business_time = parse_source_datetime(row.get(meta["time"]), meta["time"])
        except CodeSummaryError:
            invalid_time_count += 1
            continue
        business_date = business_time.date()
        if business_date < start_date or business_date > end_date:
            if not skip_out_of_range:
                raise CodeSummaryError("date_out_of_range", "来源记录超出请求日期范围")
            out_of_range_count += 1
            continue
        in_range_raw_count += 1
        daily[business_date]["raw_count"] += 1
        identity = normalize_identity(row.get(meta["identity"]))
        if not valid_identity(identity):
            daily[business_date]["excluded_identity_count"] += 1
            continue
        valid_rows_by_date[business_date] += 1
        update_values = tuple(_text(row.get(field)) for field in meta["update_fields"])
        order_key = (business_time, *update_values, _stable_id(row.get("id")))
        key = (business_date, identity)
        existing = candidates.get(key)
        if existing is None or order_key > existing[0]:
            candidates[key] = (order_key, row)

    if rows and invalid_time_count == len(rows):
        raise CodeSummaryError("schema_changed", f"来源字段 {meta['time']} 全部不是有效时间")

    managers_by_date: defaultdict[date, set[str]] = defaultdict(set)
    location_counts: defaultdict[tuple[date, str], dict[str, Any]] = defaultdict(
        lambda: {"display_name": "", "row_count": 0}
    )
    for (business_date, _identity), (_order, row) in candidates.items():
        metrics = daily[business_date]
        metrics["total_people"] += 1
        population = _text(row.get("population"))
        if population in (MANAGER_V2_INSTRUCTION_RESULTS if manager_v2 else INSTRUCTION_RESULTS):
            metrics["instruction_count"] += 1
        if kind == "peace":
            classification = classify_location(
                row.get("location"),
                personnel_names=personnel_names,
                place_names=place_names,
                manual_labels=manual_labels,
            )
            metric_key = {
                "patrol": "patrol_scan_count",
                "dispatch_hall": "dispatch_hall_scan_count",
                "household_hall": "household_hall_scan_count",
                "social": "social_scan_count",
                "unclassified": "unclassified_scan_count",
            }.get(classification)
            if metric_key:
                metrics[metric_key] += 1
            raw_location = _text(row.get("location"))
            location_key = normalize_label(raw_location) or "__empty__"
            item = location_counts[(business_date, location_key)]
            item["display_name"] = raw_location or "（未填写）"
            item["classification"] = classification
            item["row_count"] += 1
        elif manager_v2:
            managers = manager_lookup(row.get("residenceAddress"), _order[0])
            managers_by_date[business_date].update(managers)
            if not managers:
                metrics["unassigned_manager_count"] = metrics.get("unassigned_manager_count", 0) + 1
        else:
            manager = normalize_label(row.get("gjUserName"))
            if manager:
                managers_by_date[business_date].add(manager)

    for business_date, metrics in daily.items():
        metrics["active_accounts"] = len(managers_by_date[business_date])
        metrics["duplicate_removed_count"] = max(
            0,
            valid_rows_by_date[business_date] - metrics["total_people"],
        )
        if kind == "peace":
            metrics["new_registration_count"] = max(
                0, int(new_registration_counts.get(business_date, 0) or 0)
            )

    canonical = [
        {
            "date": business_date.isoformat(),
            **metrics,
        }
        for business_date, metrics in sorted(daily.items())
    ]
    raw_fingerprints = sorted(
        json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        for row in rows
    )
    source_hash = sha256("\n".join(raw_fingerprints).encode("utf-8")).hexdigest()
    return {
        "kind": kind,
        "rows": canonical,
        "source_hash": source_hash,
        "raw_count": len(rows),
        "in_range_raw_count": in_range_raw_count,
        "out_of_range_count": out_of_range_count,
        "valid_count": sum(item["total_people"] for item in canonical),
        "excluded_count": sum(item["excluded_identity_count"] for item in canonical),
        "duplicate_count": sum(item["duplicate_removed_count"] for item in canonical),
        "unclassified_count": sum(item["unclassified_scan_count"] for item in canonical),
        "invalid_time_count": invalid_time_count,
        "classifier_version": MANAGER_V2_CLASSIFIER_VERSION if manager_v2 else CLASSIFIER_VERSION,
        **({"unassigned_manager_count": sum(item.get("unassigned_manager_count", 0) for item in canonical)}
           if manager_v2 else {}),
        "location_counts": [
            {
                "date": business_date.isoformat(),
                "location_key": location_key,
                "display_name": values["display_name"],
                "classification": values["classification"],
                "row_count": values["row_count"],
            }
            for (business_date, location_key), values in sorted(
                location_counts.items(), key=lambda item: (item[0][0], item[0][1])
            )
        ],
    }


def _created_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value).replace("T", " ").removesuffix("Z")
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


async def count_fullchain_registrations(
    conn,
    start_date: date,
    end_date: date,
) -> dict[date, int]:
    """Count current full-chain rows marked 已登记 by their 创建时间 date."""
    counts: dict[date, int] = {}
    current = start_date
    while current <= end_date:
        counts[current] = 0
        current += timedelta(days=1)

    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT `创建时间` FROM t_fullchain "
                "WHERE TRIM(COALESCE(`核查结果`,''))=%s "
                "AND LEFT(TRIM(COALESCE(`创建时间`,'')),10)>=%s "
                "AND LEFT(TRIM(COALESCE(`创建时间`,'')),10)<=%s",
                ("已登记", start_date.isoformat(), end_date.isoformat()),
            )
            rows = await cur.fetchall()
    except Exception as exc:
        raise CodeSummaryError("fullchain_query_failed", "全链条新增登记数据暂时无法读取") from exc

    for row in rows:
        value = row[0] if isinstance(row, (tuple, list)) else row.get("创建时间")
        business_date = _created_date(value)
        if business_date in counts:
            counts[business_date] += 1
    return counts


async def _authenticate(client: httpx.AsyncClient) -> None:
    if settings.VISIT_SOURCE_AUTHORIZATION:
        client.headers["Authorization"] = settings.VISIT_SOURCE_AUTHORIZATION
        return
    if not settings.VISIT_SOURCE_USERNAME or not settings.VISIT_SOURCE_PASSWORD:
        raise CodeSummaryError("authentication_required", "旧平台认证信息尚未配置")
    try:
        response = await client.post(
            settings.VISIT_SOURCE_LOGIN_PATH,
            params={
                "username": settings.VISIT_SOURCE_USERNAME,
                "password": settings.VISIT_SOURCE_PASSWORD,
            },
        )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("data") if isinstance(payload, dict) and str(payload.get("code")) == "200" else None
        if not isinstance(token, str) or not token.strip():
            raise CodeSummaryError("authentication_failed", "旧平台认证失败")
        client.headers["Authorization"] = token.strip()
    except CodeSummaryError:
        raise
    except httpx.TimeoutException as exc:
        raise CodeSummaryError("timeout", "旧平台认证请求超时") from exc
    except httpx.HTTPStatusError as exc:
        raise CodeSummaryError("authentication_failed", "旧平台认证失败") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise CodeSummaryError("authentication_failed", "旧平台认证响应无法读取") from exc


async def _fetch_kind(
    client: httpx.AsyncClient,
    kind: str,
    start_date: date,
    end_date: date,
    progress_callback: Callable[[str, int, int, int, int], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    meta = SOURCE_META[kind]
    rows: list[dict[str, Any]] = []
    fingerprints: set[str] = set()
    expected_total: int | None = None
    for page in range(1, settings.VISIT_SOURCE_MAX_PAGES + 1):
        params: dict[str, Any] = {
            "startTime": start_date.isoformat(),
            "endTime": end_date.isoformat(),
            "jgbm": settings.VISIT_SOURCE_POLICE_CODE,
            "pageNum": page,
            "pageSize": PAGE_SIZE,
        }
        if kind == "peace":
            params["assignJgbm"] = settings.VISIT_SOURCE_POLICE_CODE
        else:
            params["pcsdm"] = settings.VISIT_SOURCE_POLICE_CODE
        try:
            response = await client.get(meta["endpoint"], params=params)
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise CodeSummaryError("timeout", "旧平台码数据请求超时") from exc
        except httpx.HTTPStatusError as exc:
            code = "forbidden" if exc.response.status_code in {401, 403} else "http_error"
            raise CodeSummaryError(code, f"旧平台返回 HTTP {exc.response.status_code}") from exc
        except (httpx.RequestError, ValueError) as exc:
            raise CodeSummaryError("request_error", "旧平台码数据响应无法读取") from exc
        if not isinstance(payload, dict) or str(payload.get("code")) != "200":
            raise CodeSummaryError("upstream_error", "旧平台返回业务错误")
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise CodeSummaryError("schema_changed", "旧平台分页结构发生变化")
        try:
            page_total = int(data.get("total", 0))
        except (TypeError, ValueError) as exc:
            raise CodeSummaryError("schema_changed", "旧平台分页总数结构发生变化") from exc
        if page_total < 0:
            raise CodeSummaryError("schema_changed", "旧平台分页总数结构发生变化")
        if expected_total is None:
            expected_total = page_total
            if expected_total > settings.VISIT_SOURCE_MAX_RECORDS:
                raise CodeSummaryError("too_many_records", "旧平台码数据超过记录数保护阈值")
        elif page_total != expected_total:
            raise CodeSummaryError("pagination_changed", "旧平台数据在分页读取期间发生变化")
        page_rows = [item for item in data["list"] if isinstance(item, dict)]
        if len(page_rows) == PAGE_SIZE:
            fingerprint = sha256(
                json.dumps(page_rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            if fingerprint in fingerprints:
                raise CodeSummaryError("pagination_repeated", "旧平台重复返回同一分页")
            fingerprints.add(fingerprint)
        rows.extend(page_rows)
        if len(rows) > settings.VISIT_SOURCE_MAX_RECORDS:
            raise CodeSummaryError("too_many_records", "旧平台码数据超过记录数保护阈值")
        if progress_callback:
            pages = max(1, (expected_total + PAGE_SIZE - 1) // PAGE_SIZE)
            await progress_callback(kind, page, max(page, pages), len(rows), expected_total)
        if len(page_rows) < PAGE_SIZE:
            if len(rows) != expected_total:
                raise CodeSummaryError("pagination_incomplete", "旧平台分页记录数与总数不一致")
            return rows
    raise CodeSummaryError("too_many_pages", "旧平台码数据超过分页保护阈值")


async def fetch_sources(
    start_date: date,
    end_date: date,
    progress_callback: Callable[[str, int, int, int, int], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    if not settings.VISIT_SOURCE_BASE_URL:
        raise CodeSummaryError("not_configured", "旧平台地址尚未配置")
    async with httpx.AsyncClient(
        base_url=settings.VISIT_SOURCE_BASE_URL.rstrip("/"),
        timeout=settings.VISIT_SOURCE_TIMEOUT_SECONDS,
        headers={"Accept": "application/json"},
    ) as client:
        await _authenticate(client)
        results: dict[str, Any] = {}
        for kind in ("peace", "manager"):
            try:
                results[kind] = {"rows": await _fetch_kind(
                    client, kind, start_date, end_date, progress_callback,
                )}
            except CodeSummaryError as exc:
                results[kind] = {"error": exc}
        return results
