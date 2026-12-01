import math
import posixpath
import re
import zlib
from collections.abc import Iterator
from io import BytesIO
from struct import Struct
from time import monotonic
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from .errors import ProjectError
from .models import json_bytes
from .process import QUERY_DEADLINE


SPREADSHEET_NAMESPACES = {
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
}
DOCUMENT_RELATIONSHIPS = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
PACKAGE_RELATIONSHIPS = {"http://schemas.openxmlformats.org/package/2006/relationships"}
CONTENT_TYPES = {"http://schemas.openxmlformats.org/package/2006/content-types"}
WORKBOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"

MAX_ARCHIVE_BYTES = 32 * 1024**2
MAX_ZIP_DIRECTORY_BYTES = 1024**2
MAX_UNCOMPRESSED_BYTES = 128 * 1024**2
MAX_MEMBERS = 4096
MAX_XML_BYTES = 16 * 1024**2
MAX_XML_ELEMENTS = 1_000_000
MAX_XML_DEPTH = 64
MAX_SHEETS = 256
MAX_SHARED_STRINGS = 200_000
MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384
MAX_CELL_CHARS = 32_767
MAX_PAGE_BYTES = 1024**2
CELL_REFERENCE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})\Z")
INTEGER = re.compile(r"[+-]?[0-9]+\Z")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
ZIP_DIRECTORY_END = Struct("<4s4H2IH")


def _invalid() -> ProjectError:
    return ProjectError("INVALID_DOCUMENT", "The file is not a supported XLSX workbook or contains invalid workbook data")


def _too_large() -> ProjectError:
    return ProjectError("FILE_TOO_LARGE", "The workbook exceeds the spreadsheet parsing limits")


def _check_deadline() -> None:
    deadline = QUERY_DEADLINE.get()
    if deadline is not None and monotonic() >= deadline:
        raise ProjectError("SEARCH_TIMEOUT", "Query exceeded its time limit")


def _check_zip_directory(raw: bytes) -> None:
    # ZipFile loads the entire directory on open. Bound its allocation first.
    start = max(0, len(raw) - ZIP_DIRECTORY_END.size - 0xffff)
    end = raw.rfind(b"PK\x05\x06", start)
    if end < 0 or len(raw) - end < ZIP_DIRECTORY_END.size:
        raise _invalid()
    _, disk, directory_disk, disk_entries, entries, size, _, comment = ZIP_DIRECTORY_END.unpack_from(raw, end)
    if disk or directory_disk or disk_entries != entries or len(raw) - end != ZIP_DIRECTORY_END.size + comment:
        raise _invalid()
    if end >= 20 and raw[end - 20:end - 16] == b"PK\x06\x07":
        raise _invalid()
    if entries > MAX_MEMBERS or size > MAX_ZIP_DIRECTORY_BYTES:
        raise _too_large()


def _xml_elements(archive: ZipFile, member: str, namespaces: set[str], *path: str) -> Iterator[Element]:
    """Read one package member while retaining only the requested subtrees."""
    info = archive.getinfo(member)
    if info.file_size > MAX_XML_BYTES:
        raise _too_large()
    if info.compress_type not in {ZIP_STORED, ZIP_DEFLATED} or info.flag_bits & 1:
        raise _invalid()

    parser = expat.ParserCreate(namespace_separator="}")
    stack: list[str] = []
    ready: list[Element] = []
    target_path: list[str] = []
    builder: TreeBuilder | None = None
    found_parent = False
    nodes = 0

    def reject_doctype(*_args) -> None:
        raise _invalid()

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal builder, found_parent, nodes, target_path
        nodes += 1
        if nodes > MAX_XML_ELEMENTS or len(stack) >= MAX_XML_DEPTH:
            raise _too_large()
        if not stack:
            namespace, _, tag = name.rpartition("}")
            if tag != path[0] or namespace not in namespaces:
                raise _invalid()
            target_path = [f"{namespace}}}{tag}" for tag in path]
        stack.append(name)
        if len(stack) == len(path) - 1 and stack == target_path[:-1]:
            found_parent = True
        if stack == target_path:
            builder = TreeBuilder()
            parser.CharacterDataHandler = builder.data
        if builder is not None:
            expanded_attrs = {f"{{{key}" if "}" in key else key: value for key, value in attrs.items()}
            builder.start(f"{{{name}" if "}" in name else name, expanded_attrs)

    def end(name: str) -> None:
        nonlocal builder
        if builder is not None:
            builder.end(f"{{{name}" if "}" in name else name)
            if stack == target_path:
                ready.append(builder.close())
                builder = None
                parser.CharacterDataHandler = None
        stack.pop()

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.ExternalEntityRefHandler = reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parsed = 0
    with archive.open(info) as stream:
        while True:
            _check_deadline()
            block = stream.read(64 * 1024)
            parsed += len(block)
            if parsed > MAX_XML_BYTES:
                raise _too_large()
            parser.Parse(block, not block)
            yield from ready
            ready.clear()
            if not block:
                break
    if not found_parent:
        raise _invalid()


def _member_name(parent: str, relationship: Element) -> str:
    if relationship.get("TargetMode", "Internal") != "Internal":
        raise _invalid()
    target = urlsplit(relationship.attrib["Target"])
    if target.scheme or target.netloc or target.query or target.fragment:
        raise _invalid()
    path = unquote(target.path, errors="strict")
    if not path or "\\" in path or any(ord(char) < 32 for char in path):
        raise _invalid()
    if path.startswith("/"):
        member = posixpath.normpath(path[1:])
    else:
        member = posixpath.normpath(posixpath.join(posixpath.dirname(parent), path))
    if member in {".", ".."} or member.startswith(("/", "../")):
        raise _invalid()
    return member


def _relationship_is(relationship: Element, role: str) -> bool:
    return any(relationship.get("Type") == f"{namespace}/{role}" for namespace in DOCUMENT_RELATIONSHIPS)


def _relationships(archive: ZipFile, member: str) -> dict[str, Element]:
    relations = {}
    for relation in _xml_elements(archive, member, PACKAGE_RELATIONSHIPS, "Relationships", "Relationship"):
        key = relation.attrib["Id"]
        if key in relations or len(relations) >= MAX_MEMBERS:
            raise _invalid()
        relations[key] = relation
    return relations


def _workbook(archive: ZipFile) -> tuple[str, dict[str, str], dict[str, Element]]:
    root_relationships = _relationships(archive, "_rels/.rels")
    documents = [item for item in root_relationships.values() if _relationship_is(item, "officeDocument")]
    if len(documents) != 1:
        raise _invalid()
    document = _member_name("", documents[0])
    content_types = _xml_elements(archive, "[Content_Types].xml", CONTENT_TYPES, "Types", "Override")
    if [item.get("ContentType") for item in content_types if item.get("PartName") == f"/{document}"] != [WORKBOOK_TYPE]:
        raise _invalid()

    parent, filename = posixpath.split(document)
    relationships = _relationships(archive, posixpath.join(parent, "_rels", f"{filename}.rels"))
    sheets = {}
    for sheet in _xml_elements(archive, document, SPREADSHEET_NAMESPACES, "workbook", "sheets", "sheet"):
        name = sheet.attrib["name"]
        if not name or len(name) > 31 or name in sheets:
            raise _invalid()
        if len(sheets) >= MAX_SHEETS:
            raise _too_large()
        ids = [sheet.get(f"{{{namespace}}}id") for namespace in DOCUMENT_RELATIONSHIPS]
        relation = relationships[next((key for key in ids if key), "")]
        if _relationship_is(relation, "worksheet"):
            sheets[name] = _member_name(document, relation)
    if not sheets:
        raise _invalid()
    return document, sheets, relationships


def _bounded_text(value: str) -> str:
    if len(value) > MAX_CELL_CHARS:
        raise _too_large()
    return value


def _string_value(element: Element, ns: str) -> str:
    parts = [child.text or "" for child in element if child.tag == f"{ns}t"]
    parts.extend(child.text or "" for child in element.iterfind(f"{ns}r/{ns}t"))
    return _bounded_text("".join(parts))


def _shared_strings(archive: ZipFile, workbook: str, relationships: dict[str, Element]) -> list[str]:
    relations = [item for item in relationships.values() if _relationship_is(item, "sharedStrings")]
    if not relations:
        return []
    if len(relations) != 1:
        raise _invalid()
    member = _member_name(workbook, relations[0])
    strings = []
    for element in _xml_elements(archive, member, SPREADSHEET_NAMESPACES, "sst", "si"):
        if len(strings) >= MAX_SHARED_STRINGS:
            raise _too_large()
        namespace = element.tag.rpartition("}")[0] + "}"
        strings.append(_string_value(element, namespace))
    return strings


def _cell_value(cell: Element, ns: str, strings: list[str]) -> str | int | float | bool | None:
    value = cell.findtext(f"{ns}v")
    formula = cell.findtext(f"{ns}f")
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        inline = cell.find(f"{ns}is")
        return _string_value(inline, ns) if inline is not None else None
    if formula and (value is None or (not value and kind != "str")):
        return _bounded_text(f"={formula}")
    if value is None or (not value and kind != "str"):
        return None
    if kind in {"str", "e", "d"}:
        return _bounded_text(value)
    if len(value) > 64:
        raise _invalid()
    if kind == "s" and re.fullmatch(r"[0-9]{1,6}", value):
        index = int(value)
        if index < len(strings):
            return strings[index]
    elif kind == "b" and value in {"0", "1", "true", "false"}:
        return value in {"1", "true"}
    elif kind == "n" and NUMBER.fullmatch(value):
        number = int(value) if INTEGER.fullmatch(value) else float(value)
        if math.isfinite(number):
            return number
    raise _invalid()


def _column_number(label: str) -> int:
    number = 0
    for char in label:
        number = number * 26 + ord(char) - ord("A") + 1
    return number


def _column_label(number: int) -> str:
    label = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        label = chr(ord("A") + remainder) + label
    return label


def _row_cells(row: Element, ns: str, row_number: int, strings: list[str]) -> tuple[dict, bool]:
    cells = {}
    seen = set()
    column = 0
    used = 0
    for cell in row.iterfind(f"{ns}c"):
        ref = cell.get("r")
        if ref is None:
            column += 1
            label = _column_label(column)
        else:
            match = CELL_REFERENCE.fullmatch(ref)
            if not match or int(match[2]) != row_number:
                raise _invalid()
            label = match[1]
            column = _column_number(label)
        if column > MAX_COLUMNS or label in seen:
            raise _invalid()
        seen.add(label)
        value = _cell_value(cell, ns, strings)
        if value is not None:
            used += len(json_bytes({label: value}))
            if used > MAX_PAGE_BYTES:
                return cells, True
            cells[label] = value
    return cells, False


def _worksheet_rows(archive: ZipFile, member: str, strings: list[str], start: int, limit: int) -> list[dict]:
    rows = []
    previous = 0
    used = 0
    for row in _xml_elements(archive, member, SPREADSHEET_NAMESPACES, "worksheet", "sheetData", "row"):
        _check_deadline()
        coordinate = row.get("r")
        if coordinate is not None and not re.fullmatch(r"[1-9][0-9]{0,6}", coordinate):
            raise _invalid()
        number = int(coordinate) if coordinate is not None else previous + 1
        if not previous < number <= MAX_ROWS:
            raise _invalid()
        previous = number
        if number < start:
            continue
        if len(rows) == limit:
            rows.append({"row": number})
            break
        namespace = row.tag.rpartition("}")[0] + "}"
        cells, truncated = _row_cells(row, namespace, number, strings)
        records = {"row": number, "cells": cells}
        if truncated:
            records["truncated"] = True
        used += len(json_bytes(records))
        if rows and used > MAX_PAGE_BYTES:
            rows.append({"row": number})
            break
        rows.append(records)
    return rows


def read_spreadsheet(raw: bytes, sheet: str | None, start: int, limit: int) -> tuple[dict, list[dict]]:
    """Read literal or cached XLSX values from one worksheet, with a lookahead row."""
    if start < 1 or limit < 1:
        raise ProjectError("INVALID_ARGUMENT", "Use a positive spreadsheet row and row limit")
    _check_deadline()
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
        raise ProjectError("GIT_LFS_POINTER", "The baseline contains a Git LFS pointer for this file")
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise _too_large()
    _check_zip_directory(raw)
    try:
        with ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS or sum(info.file_size for info in members) > MAX_UNCOMPRESSED_BYTES:
                raise _too_large()
            if len({info.filename for info in members}) != len(members):
                raise _invalid()
            workbook, sheets, relationships = _workbook(archive)
            name = next(iter(sheets)) if sheet is None else sheet
            if name not in sheets:
                raise ProjectError("SHEET_NOT_FOUND", "The workbook does not contain the requested worksheet")
            strings = _shared_strings(archive, workbook, relationships)
            rows = _worksheet_rows(archive, sheets[name], strings, start, limit)
            _check_deadline()
            return {"sheet": name, "sheets": list(sheets)}, rows
    except (BadZipFile, EOFError, LookupError, OSError, OverflowError, RuntimeError, ValueError, expat.ExpatError, zlib.error):
        raise _invalid() from None
