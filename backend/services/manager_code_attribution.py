"""Resolve manager-code declarants' addresses to distinct managers, in memory only."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import contextmanager
from io import BytesIO
import re
import unicodedata
from zipfile import ZipFile

from openpyxl import load_workbook
import xlrd

from services.code_summary import CodeSummaryError, validate_source_scope
from services.qmf_registration import normalize_identity, valid_identity
from services.registry_import import normalize_address as registry_address

MAX_CODE_BYTES = 32 * 1024 * 1024
MAX_REFERENCE_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BYTES = 55 * 1024 * 1024
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
IDENTITY = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
SEPARATORS = re.compile(r"[、,;/|+&\n]")


def text(value):
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def address_key(value):
    address = re.sub(r"[\s\u200b\ufeff]+", "", text(value))
    address = re.sub(r"^松陵松陵", "松陵", address)
    return re.sub(r"(?<=\d)室$", "", address)


def person_name(value):
    return re.sub(r"\s+", "", text(value))


def _split(value):
    return [item.strip() for item in SEPARATORS.split(text(value)) if item.strip()]


def _identity(value):
    if not isinstance(value, str):
        return ""
    value = normalize_identity(value)
    return value if valid_identity(value) else ""


@contextmanager
def table_rows(content, suffix):
    """Yield an iterator of bounded cell tuples. No macros or formulas execute."""
    if suffix == ".xls":
        book = xlrd.open_workbook(file_contents=content, on_demand=True)
        try:
            sheet = book.sheet_by_index(0)
            if sheet.visibility or sheet.nrows > 100_001 or sheet.ncols > 100:
                raise ValueError
            # BIFF exposes exported cell values, including cached formula results.
            def biff_values(index):
                return tuple(
                    xlrd.xldate_as_datetime(cell.value, book.datemode) if cell.ctype == xlrd.XL_CELL_DATE else cell.value
                    for cell in sheet.row(index)
                )

            yield ((biff_values(index), frozenset()) for index in range(sheet.nrows))
        finally:
            book.release_resources()
        return
    with ZipFile(BytesIO(content)) as archive:
        if len(archive.infolist()) > 200 or sum(i.file_size for i in archive.infolist()) > 250 * 1024 * 1024:
            raise ValueError
    book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
    try:
        sheet = book.worksheets[0]
        if sheet.sheet_state != "visible":
            raise ValueError
        sheet.reset_dimensions()
        yield (
            (tuple(c.value for c in cells), frozenset(i for i, c in enumerate(cells) if c.data_type == "f"))
            for cells in sheet.iter_rows(max_col=100)
        )
    finally:
        book.close()


def _read_reference(content, suffix, columns):
    try:
        with table_rows(content, suffix) as rows:
            header, formulas = next(rows)
            header = [person_name(v) for v in header]
            if any(header.count(col) != 1 for col in columns):
                raise ValueError
            positions = [header.index(col) for col in columns]
            if formulas.intersection(positions):
                raise ValueError
            for index, (values, formulas) in enumerate(rows, 1):
                if index > 100_000 or formulas.intersection(positions):
                    raise ValueError
                row = tuple(values[i] for i in positions)
                if any(text(v) for v in row):
                    yield row
    except CodeSummaryError:
        raise
    except (ValueError, IndexError, StopIteration, OSError, RuntimeError, KeyError, TypeError):
        raise CodeSummaryError("invalid_manager_reference", "管家码参考文件无法读取或缺少原始表头，请重新导出") from None
    except Exception:
        # Parser exceptions can include cell text. Send only a fixed message.
        raise CodeSummaryError("invalid_manager_reference", "管家码参考文件无法读取，请重新导出") from None


class ManagerResolver:
    def __init__(self, *, codes=None, registrations=None, roster=None, coordinators="", addresses=()):
        self.excluded_names = {person_name(v) for v in _split(coordinators)}
        self.excluded_ids = set()
        self.directory = defaultdict(set)
        self.code_people = {}
        self.ambiguous_codes = set()
        self.roster_people = defaultdict(set)
        self.registry_houses = defaultdict(set)
        self.registry_people = defaultdict(set)
        wanted = {address_key(v) for v in addresses if address_key(v)}
        if registrations:
            for nm, phone, doc, station, status in _read_reference(
                *registrations, ("姓名", "手机号", "证件号", "派出所", "状态"),
            ):
                validate_source_scope("manager", {"pcsname": station})
                nm, phone, doc = person_name(nm), text(phone), _identity(doc)
                if nm in self.excluded_names and doc:
                    self.excluded_ids.add(doc)
                if nm and PHONE.fullmatch(phone) and doc and text(status) == "正常":
                    self.directory[nm, phone].add(doc)
        if codes:
            for address, station, names, docs, phones in _read_reference(
                *codes, ("业务码名称", "派出所名称", "管理人员姓名", "管理人员证件号码", "管理人员手机号"),
            ):
                validate_source_scope("manager", {"pcsname": station})
                key = address_key(address)
                if key not in wanted:
                    continue
                names, docs, phones = map(_split, (names, docs, phones))
                accounts = set()
                people = zip(names, docs, phones) if len(names) == len(docs) == len(phones) else ()
                for nm, doc, phone in people:
                    nm, doc = person_name(nm), _identity(doc)
                    if self._excluded(nm, doc) or not doc or not PHONE.fullmatch(phone):
                        continue
                    if self.directory.get((nm, phone)) == {doc}:
                        accounts.add(doc)
                if key in self.code_people and self.code_people[key] != accounts:
                    self.ambiguous_codes.add(key)
                self.code_people[key] = accounts
        if roster:
            for label, address in _read_reference(*roster, ("二房东", "房屋地址")):
                key = address_key(address)
                if key not in wanted:
                    continue
                label = text(label)
                names = _split(PHONE.sub("/", IDENTITY.sub("/", label)))
                phones = set(PHONE.findall(label))
                docs = {doc for v in IDENTITY.findall(label) if (doc := _identity(v))}
                # A free-text cell containing several names cannot pair names and IDs reliably.
                if len(names) != 1 or not re.fullmatch(r"[\u3400-\u9fff]{2,4}(?:·[\u3400-\u9fff]{2,10})?", names[0]):
                    continue
                nm = person_name(names[0])
                if len(phones) == 1:
                    docs |= self.directory.get((nm, next(iter(phones))), set())
                if len(docs) == 1:
                    doc = next(iter(docs))
                    if not self._excluded(nm, doc):
                        self.roster_people[key].add(doc)

    def _excluded(self, name, doc):
        return name in self.excluded_names or doc in self.excluded_ids

    def add_registry_rows(self, rows):
        for prop_id, address, person_id, nm, doc, since, until in rows:
            key = address_key(address)
            self.registry_houses[key].add(prop_id)
            doc = _identity(doc)
            if person_id and not self._excluded(person_name(nm), doc):
                self.registry_people[key].add((doc or f"registry:{person_id}", since, until))

    def resolve(self, address, scan_time):
        key = address_key(address)
        houses = self.registry_houses.get(key, ())
        if len(houses) > 1:
            return set()
        if len(houses) == 1:
            # Registry validity proposals are stored as wall-clock business times.
            active = {
                ident for ident, since, until in self.registry_people[key]
                if (since is None or since <= scan_time) and (until is None or until >= scan_time)
            }
            if active:
                return active
            if self.registry_people[key]:
                return set()  # Do not revive expired verified relations from a static export.
        code_accounts = None if key in self.ambiguous_codes else self.code_people.get(key)
        return code_accounts or self.roster_people.get(key) or set()


async def load_manager_registry_rows(pool, addresses):
    """Read exact normalized-address candidates in batches, including ambiguous empty houses."""
    keys = set()
    for address in addresses:
        clean = address_key(address)
        if clean:
            keys.update(registry_address(v) for v in (address, clean, clean + "室"))
    if not keys:
        return []
    result = []
    total = sorted(keys)
    async with asyncio.timeout(20):
        async with pool.acquire() as conn, conn.cursor() as cur:
            for offset in range(0, len(total), 500):
                chunk = tuple(total[offset:offset + 500])
                await cur.execute(
                    "SELECT prop.id, prop.natural_address, person.id, person.name, person.identity_number, "
                    "rel.valid_from, rel.valid_to FROM registry_properties prop "
                    "LEFT JOIN registry_property_person_roles rel ON rel.property_id=prop.id AND rel.verified=1 "
                    "AND rel.role_type_id IN (SELECT id FROM registry_role_types WHERE code IN ('sub_landlord','manager')) "
                    "LEFT JOIN registry_housing_people person ON person.id=rel.person_id AND person.status='active' "
                    "AND person.merged_into_id IS NULL "
                    "WHERE prop.status='active' AND prop.normalized_address IN ("
                    + ",".join(["%s"] * len(chunk)) + ")", chunk,
                )
                result.extend(await cur.fetchall())
    return result
