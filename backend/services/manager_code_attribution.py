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


def _read_reference(content, suffix, columns, *, alternative=()):
    try:
        with table_rows(content, suffix) as rows:
            header, formulas = next(rows)
            header = [person_name(v) for v in header]
            if alternative and not all(col in header for col in columns):
                columns = alternative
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


NAME = r"[\u3400-\u9fff]{2,4}(?:·[\u3400-\u9fff]{2,10})?"
CONTACT_SEPARATOR = r"[\s;；,，:/：、|]*"
ROSTER_NAME = re.compile(rf"^\s*(?:\([^()]*\)\s*)*({NAME})(?={CONTACT_SEPARATOR}\d|\s*$)")
ROSTER_CONTACT = re.compile(rf"{CONTACT_SEPARATOR}(?P<document>{IDENTITY.pattern})|{CONTACT_SEPARATOR}(?P<phone>{PHONE.pattern})")
ROSTER_PERSON_BREAK = re.compile(rf"[;；,，、/|+&\n]+(?=\s*(?:\([^()]*\)\s*)*{NAME}{CONTACT_SEPARATOR}\d)")
REGISTRATION_COLUMNS = ("姓名", "手机号", "证件号", "派出所", "状态")
MANAGER_LIST_COLUMNS = ("管家姓名", "管家联系方式", "管家身份证号")
CODE_COLUMNS = ("派出所名称", "管理人员姓名", "管理人员证件号码", "管理人员手机号")


def _roster_people(label, directory):
    for entry in ROSTER_PERSON_BREAK.split(text(label)):
        match = ROSTER_NAME.match(entry)
        if not match:
            # Some roster cells put a building or role label before the person's name.
            # Recover it only when one name in the roster matches the same phone in the identity sources.
            phones = list(PHONE.finditer(entry))
            if len(phones) != 1:
                continue
            phone = phones[0][0]
            documents = list(IDENTITY.finditer(entry))
            if len(documents) > 1:
                continue
            first_contact = min(phones[0].start(), documents[0].start()) if documents else phones[0].start()
            document = _identity(documents[0][0]) if documents else ""
            prefix = person_name(entry[:first_contact])
            names = [name for name in directory.get(phone, {}) if name in prefix]
            if len(names) == 1 and (not document or directory[phone][names[0]] == {document}):
                yield names[0], phone, document
            continue
        phones, documents = set(), set()
        end = match.end()
        # Contact values precede remarks. A number in a remark is not an identifier.
        while contact := ROSTER_CONTACT.match(entry, end):
            end = contact.end()
            if phone := contact["phone"]:
                phones.add(phone)
            if document := _identity(contact["document"]):
                documents.add(document)
        if len(phones) <= 1 and len(documents) <= 1:
            yield match[1], next(iter(phones), ""), next(iter(documents), "")


class ManagerResolver:
    def __init__(self, *, codes=None, registrations=None, roster=None, coordinators="", addresses=()):
        self.excluded_names = {person_name(v) for v in _split(coordinators)}
        self.excluded_ids = set()
        self.directory = defaultdict(lambda: defaultdict(set))
        self.has_roster = roster is not None
        self.roster_accounts = defaultdict(set)
        self.registry_houses = defaultdict(set)
        self.registry_people = defaultdict(set)
        if registrations:
            for row in _read_reference(*registrations, REGISTRATION_COLUMNS, alternative=MANAGER_LIST_COLUMNS):
                name, phone, document, *scope = row
                if scope:
                    station, status = scope
                    validate_source_scope("manager", {"pcsname": station})
                    if text(status) != "正常":
                        continue
                self._index_identity(name, phone, document)
        if codes:
            for station, names, documents, phones in _read_reference(*codes, CODE_COLUMNS):
                validate_source_scope("manager", {"pcsname": station})
                names, documents, phones = map(_split, (names, documents, phones))
                if len(names) == len(documents) == len(phones):
                    for name, document, phone in zip(names, documents, phones):
                        self._index_identity(name, phone, document)
        if roster:
            wanted = {address_key(address) for address in addresses} - {""}
            relations = []
            roster_identities = set()
            for label, address in _read_reference(*roster, ("二房东", "房屋地址")):
                key = address_key(address)
                if not key:
                    continue
                for name, phone, document in _roster_people(label, self.directory):
                    if document:
                        roster_identities.add((name, phone, document))
                    if key in wanted:
                        relations.append((key, name, phone, document))
            for name, phone, document in roster_identities:
                self._index_identity(name, phone, document)
            for key, name, phone, document in relations:
                if self._excluded(name, document):
                    continue
                if document:
                    self.roster_accounts[key].add(document)
                elif phone:
                    candidates = self.directory.get(phone, {}).get(name, set())
                    if not candidates:
                        self.roster_accounts[key].add(f"contact:{name}:{phone}")
                    elif len(candidates) == 1:
                        candidate = next(iter(candidates))
                        if candidate not in self.excluded_ids:
                            self.roster_accounts[key].add(candidate)

    def _index_identity(self, name, phone, document):
        name, phone, document = person_name(name), text(phone), _identity(document)
        if name in self.excluded_names and document:
            self.excluded_ids.add(document)
        if name and PHONE.fullmatch(phone) and document:
            self.directory[phone][name].add(document)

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
        if self.has_roster:
            return self.roster_accounts.get(key, set())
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
        return set()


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
