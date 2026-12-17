"""Read a Peace Code or Manager Code workbook without retaining the source rows."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from itertools import chain
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from services.code_summary import SOURCE_META, CodeSummaryError, parse_source_datetime, validate_source_scope
from services.manager_code_attribution import table_rows
from services.qmf_registration import normalize_identity, valid_identity


MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_ROWS = 100_000
PEACE_HEADERS = {
    "idCard": ("idCard", "身份证号", "证件号码", "身份证"),
    "comparisonTime": ("comparisonTime", "比对时间", "采集时间"),
    "location": ("location", "采集位置", "采集地点", "采集窗口"),
    "population": ("population", "人员类型", "登记情况"),
    "assignJgmc": ("assignJgmc", "分配机构名称"),
    "jgmc": ("jgmc", "机构名称", "所属单位"),
    "updateDate": ("updateDate", "更新时间"),
    "id": ("id",),
}
MANAGER_HEADERS = {
    "zhUserIdCard": ("zhUserIdCard", "住户身份证号", "住户证件号码", "住户身份证", "身份证号", "证件号码"),
    "comparisonTime": ("comparisonTime", "比对时间", "采集时间"),
    "gjUserName": ("gjUserName", "管家姓名", "管家名称", "采集管家"),
    "population": ("population", "人员类型", "登记情况"),
    "pcsname": ("pcsname", "派出所名称", "所属派出所"),
    "jgmc": ("jgmc", "机构名称"),
    "updateDate": ("updateDate", "更新日期时间"),
    "updateTime": ("updateTime", "更新时间"),
    "id": ("id",),
}
MANAGER_V2_HEADERS = {
    "zhUserIdCard": ("身份证号码", "住户身份证号码", "住户身份证号"),
    "comparisonTime": ("申报时间",),
    "residenceAddress": ("现居住地址",),
    "pcsname": ("派出所", "派出所名称"),
    "population": ("比对结果", "人员类型"),
}
SOURCE_LABELS = {"peace": "平安码", "manager": "管家码"}
SOURCE_HEADERS = {"peace": PEACE_HEADERS, "manager": MANAGER_HEADERS}
WORKBOOK_FORMAT_HINTS = {
    "peace": (
        "未识别到窗口登记数据。请上传带表头或保留原列顺序的无表头窗口登记原始 XLSX。"
        "如使用自制表，请在首张工作表的第一个非空行填写身份证号、比对时间、采集位置、人员类型及机构名称。"
    ),
    "manager": (
        "未识别到管家码登记数据。请上传原始 XLS 或 XLSX，保留首行表头。"
        "新版需有身份证号码、申报时间、现居住地址、派出所和比对结果；旧版按原字段导入。"
    ),
}
# In the original window export, column G is the collection point and D
# is the residential address. The scan channel and trailing columns are optional.
PEACE_EXPORT_COLUMNS = {"idCard": 1, "location": 6, "jgmc": 7, "comparisonTime": 8, "population": 9}

@dataclass(frozen=True)
class WorkbookRows:
    rows: list[dict]
    invalid_count: int
    manager_v2: bool = False



def _read_time(value: object, row_number: int, label: str) -> datetime:
    try:
        parsed = parse_source_datetime(value, "comparisonTime")
        if parsed.tzinfo is not None or (
            not isinstance(value, datetime)
            and (not isinstance(value, str) or len(value.strip()) <= 10 or value.strip().endswith("Z"))
        ):
            raise ValueError
        return parsed
    except (CodeSummaryError, ValueError):
        raise CodeSummaryError("invalid_time", f"第 {row_number} 行的{label}无效，请使用本地日期和时间") from None


def _has_window_station(cells) -> bool:
    station = cells[PEACE_EXPORT_COLUMNS["jgmc"]].value
    return isinstance(station, str) and station.strip().endswith("派出所")


def _is_peace_window_export(cells, row_number: int) -> bool:
    if not cells or not _has_window_station(cells):
        return False
    identity = cells[PEACE_EXPORT_COLUMNS["idCard"]].value
    if isinstance(identity, str) and re.fullmatch(r"[0-9]{17}[0-9X]", normalize_identity(identity)):
        return True
    # Station and collection time can identify the layout even when the
    # first identity is invalid. The row will still be validated on import.
    try:
        _read_time(cells[PEACE_EXPORT_COLUMNS["comparisonTime"]].value, row_number, "采集时间")
    except CodeSummaryError:
        return False
    return True


def _header_key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"[\s\u200b\ufeff]+", "", text)


def _header_positions(source: str, header, *, manager_v2=False) -> dict[str, int]:
    fields = MANAGER_V2_HEADERS if manager_v2 else SOURCE_HEADERS[source]
    aliases = {alias: field for field, names in fields.items() for alias in names}
    positions = {}
    for index, cell in enumerate(header):
        field = aliases.get(_header_key(cell.value))
        if field is None:
            continue
        if field in positions:
            raise CodeSummaryError("duplicate_header", f"{SOURCE_LABELS[source]}表头有重复列，请为每个字段保留一列")
        positions[field] = index
    meta = SOURCE_META[source]
    required = MANAGER_V2_HEADERS if manager_v2 else meta["required"]
    if not set(required).issubset(positions) or not set(meta["station_fields"]).intersection(positions):
        raise CodeSummaryError("missing_header", WORKBOOK_FORMAT_HINTS[source])
    return positions


def _read_rows(source: str, cells_by_row) -> WorkbookRows:
    rows = enumerate(cells_by_row, start=1)
    first_row_number, first_row = next(rows, (1, ()))
    while source == "peace" and first_row and all(cell.value in (None, "") for cell in first_row):
        if first_row_number > MAX_ROWS:
            raise CodeSummaryError("too_many_rows", "每份工作簿最多 10 万行，请按日期拆分")
        first_row_number, first_row = next(rows, (first_row_number, ()))
    manager_v2 = source == "manager" and any(_header_key(c.value) == "申报时间" for c in first_row)
    try:
        positions = _header_positions(source, first_row, manager_v2=manager_v2)
        window_export = False
        data_rows = rows
    except CodeSummaryError as error:
        if (
            error.code != "missing_header" or source != "peace"
            or not _is_peace_window_export(first_row, first_row_number)
        ):
            raise
        positions = PEACE_EXPORT_COLUMNS
        window_export = True
        data_rows = chain(((first_row_number, first_row),), rows)

    meta = SOURCE_META[source]
    result = []
    invalid_count = 0
    last_allowed_row = MAX_ROWS if window_export else MAX_ROWS + 1
    for row_number, cells in data_rows:
        if row_number > last_allowed_row:
            raise CodeSummaryError("too_many_rows", "每份工作簿最多 10 万行，请按日期拆分")
        if window_export:
            if all(cell.value in (None, "") for cell in cells):
                continue
        elif all(cells[index].value in (None, "") for index in positions.values()):
            continue
        if any(cells[index].data_type == "f" for index in positions.values()):
            raise CodeSummaryError("formula_cell", f"第 {row_number} 行包含公式，请粘贴为值后重试")
        if window_export and not _has_window_station(cells):
            raise CodeSummaryError(
                "invalid_export_layout", f"第 {row_number} 行的 H 列不是派出所名称，请检查窗口登记原始列顺序"
            )
        row = {field: cells[index].value for field, index in positions.items()}
        validate_source_scope(source, row)
        identity = row[meta["identity"]]
        if (
            not isinstance(identity, str) or not valid_identity(identity)
            or len(str(row.get("location") or "").strip()) > 255
            or len(str(row.get("residenceAddress") or "").strip()) > 500
        ):
            invalid_count += 1
            continue
        try:
            row["comparisonTime"] = _read_time(row["comparisonTime"], row_number, "申报时间" if manager_v2 else "比对时间")
            for field in meta["update_fields"]:
                if str(row.get(field) or "").strip():
                    row[field] = _read_time(row[field], row_number, "更新时间")
        except CodeSummaryError as error:
            if error.code != "invalid_time":
                raise
            invalid_count += 1
            continue
        result.append(row)
    if not result:
        if invalid_count:
            raise CodeSummaryError("no_valid_rows", f"未导入：无效 {invalid_count} 条，没有可用记录，已有汇总未更新。")
        raise CodeSummaryError("empty_workbook", f"{SOURCE_LABELS[source]}工作簿没有数据行")
    return WorkbookRows(rows=result, invalid_count=invalid_count, manager_v2=manager_v2)


def read_code_summary_workbook(source: str, content: bytes, suffix: str = ".xlsx") -> WorkbookRows:
    if suffix == ".xls" and source == "manager":
        try:
            with table_rows(content, suffix) as rows:
                return _read_rows(source, (
                    tuple(SimpleNamespace(value=value, data_type=None) for value in row) for row, _ in rows
                ))
        except CodeSummaryError:
            raise
        except Exception:
            raise CodeSummaryError("invalid_workbook", "文件不是可读取的 XLS 工作簿，请重新导出") from None
    try:
        with ZipFile(BytesIO(content)) as archive:
            if len(archive.infolist()) > 200 or sum(item.file_size for item in archive.infolist()) > 250 * 1024 * 1024:
                raise CodeSummaryError("workbook_too_large", "工作簿解压后过大，请按日期拆分")
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if not workbook.worksheets or workbook.worksheets[0].sheet_state != "visible":
                raise CodeSummaryError("missing_sheet", f"请把{SOURCE_LABELS[source]}明细放在第一个可见工作表")
            sheet = workbook.worksheets[0]
            sheet.reset_dimensions()
            return _read_rows(source, sheet.iter_rows(max_col=100))
        finally:
            workbook.close()
    except CodeSummaryError:
        raise
    except (BadZipFile, InvalidFileException, OSError, KeyError, RuntimeError, ValueError, IndexError, TypeError, ParseError):
        raise CodeSummaryError("invalid_workbook", "文件不是可读取的 XLSX 工作簿，请重新另存或导出") from None
