import json
import math
import plistlib
import sys
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from .errors import ProjectError
from .models import Page, Pagination, json_bytes
from .process import command_environment, run_bounded
from .spreadsheet import read_spreadsheet
from .textfiles import clip

if TYPE_CHECKING:
    from .project import Project


DOCUMENT_EXTENSIONS = frozenset({".pdf", ".xlsx"})
PLIST_MAGIC = b"bplist00"


class _PlistValueTooLarge(Exception):
    pass


def _plist_value(value, budget: list[int], depth: int = 0):
    budget[0] -= 32
    if budget[0] < 0 or depth > 20:
        raise _PlistValueTooLarge
    if isinstance(value, str):
        budget[0] -= len(value.encode("utf-8", errors="replace"))
        if budget[0] < 0:
            raise _PlistValueTooLarge
        return value
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ProjectError("INVALID_DOCUMENT", "A plist dictionary must have string keys")
        return {_plist_value(key, budget, depth + 1): _plist_value(item, budget, depth + 1)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_plist_value(item, budget, depth + 1) for item in value]
    if isinstance(value, bytes):
        return {"data_bytes": len(value)}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, plistlib.UID):
        return {"uid": value.data}
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, int) and value.bit_length() > 128:
        raise _PlistValueTooLarge
    return value


def _binary_plist(raw: bytes, start: int, limit: int) -> tuple[dict, list[dict]]:
    if not raw.startswith(PLIST_MAGIC):
        raise ProjectError("INVALID_ARGUMENT", "Use read_file for an XML plist")
    if len(raw) > 32 * 1024 or int.from_bytes(raw[-24:-16], "big") > 512:
        raise ProjectError("FILE_TOO_LARGE", "The binary plist exceeds the parsing limits")
    try:
        value = plistlib.loads(raw, fmt=plistlib.FMT_BINARY)
    except (plistlib.InvalidFileException, RecursionError, TypeError):
        raise ProjectError("INVALID_DOCUMENT", "Could not read the binary plist") from None
    entries = list(value.items()) if isinstance(value, dict) else [(None, value)]
    rows = []
    for pos, (key, item) in enumerate(entries[start - 1:start + limit - 1], start):
        if key is not None and not isinstance(key, str):
            raise ProjectError("INVALID_DOCUMENT", "A plist dictionary must have string keys")
        budget = [8192]
        try:
            row = {"entry": pos, "key": _plist_value(key, budget), "value": _plist_value(item, budget)}
        except _PlistValueTooLarge:
            row = {"entry": pos, "status": "entry_too_large", "truncated": True}
        rows.append(row)
    if start + limit <= len(entries):
        rows.append({"entry": start + limit})
    return {"entry_count": len(entries)}, rows


def _pdf(raw: bytes, start: int, limit: int, timeout: float) -> tuple[dict, list[dict]]:
    package = find_spec("pypdf")
    if package is None or package.origin is None:
        raise ProjectError("DEPENDENCY_UNAVAILABLE", "Install the locked pypdf dependency")
    executable = Path(sys.executable)
    worker = Path(__file__).with_name("pdf_worker.py")
    environment = command_environment(executable)
    environment["PYTHONPATH"] = str(Path(package.origin).resolve().parent.parent)
    output = run_bounded(
        [str(executable), "-B", "-s", str(worker), str(start), str(limit)],
        worker.parent, environment, timeout=timeout, cap=3 * 1024**2, input_bytes=raw,
    )
    if output.returncode or output.truncated:
        raise ProjectError("INVALID_DOCUMENT", "PDF extraction failed or exceeded its output limit")
    result = json.loads(output.stdout)
    if result.get("error") == "PDF_ENCRYPTED":
        raise ProjectError("PDF_ENCRYPTED", "Use an authorized unencrypted project copy")
    if result.get("error"):
        raise ProjectError("INVALID_DOCUMENT", "Could not read PDF text")
    count = result["page_count"]
    rows = result["rows"]
    if start + limit <= count:
        rows.append({"page": start + limit})
    return {"page_count": count}, rows


def _bounded_row(row: dict, index_key: str, limit: int) -> dict:
    if len(json_bytes(row)) <= limit:
        return row
    if "text" in row:
        clipped = {**row, "text": "", "truncated": True}
        budget = (limit - len(json_bytes(clipped))) // 6
        if budget > 0:
            clipped["text"], _ = clip(row["text"], budget)
            return clipped
    if "cells" in row:
        clipped = {**row, "cells": {}, "truncated": True}
        used = len(json_bytes(clipped))
        for column, value in row["cells"].items():
            size = len(json_bytes({column: value}))
            if used + size <= limit:
                clipped["cells"][column] = value
                used += size
        if clipped["cells"]:
            return clipped
    return {index_key: row[index_key], "status": "result_too_large", "truncated": True}


def _document_page(project: "Project", details: dict, rows: list[dict], count: int, index_key: str) -> Page:
    limit = project.limits.max_response_bytes
    if (sheets := details.get("sheets")) is not None and len(json_bytes(sheets)) > limit // 3:
        shown = []
        used = 2
        for name in sheets:
            used += len(json_bytes(name)) + 1
            if used > limit // 3:
                break
            shown.append(name)
        details.update(sheets=shown, sheet_count=len(sheets), sheets_truncated=True)
    pagination = Pagination(project.commit, limit - len(json_bytes(details)) - 48)
    content = rows[:-1] if rows and rows[-1].keys() == {index_key} else rows
    fitted = (_bounded_row(row, index_key, pagination.byte_limit - 385) for row in content)
    page = pagination.page(fitted, count)
    next_start = rows[len(page.data)][index_key] if len(page.data) < len(rows) else None
    page.truncated |= (
        next_start is not None or details.get("sheets_truncated", False)
        or any(row.get("truncated", False) for row in page.data)
    )
    page.details.update(details, next_start=next_start)
    return page


def read_document(project: "Project", path: str, start: int = 1, limit: int | None = None,
                  sheet: str | None = None) -> Page:
    if start < 1:
        raise ProjectError("INVALID_ARGUMENT", "start is a 1-based page, worksheet row or plist entry")
    entry = project.entry(path)
    suffix = PurePosixPath(entry.path.casefold()).suffix
    if suffix not in DOCUMENT_EXTENSIONS | {".plist"} or (suffix != ".xlsx" and sheet is not None):
        raise ProjectError("INVALID_ARGUMENT", "Use a PDF, XLSX or binary plist path. Only XLSX supports sheet")
    count = project._limit(limit)
    if suffix != ".xlsx":
        count = min(count, 25)
    raw = project.git.blob(entry)
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
        raise ProjectError("GIT_LFS_POINTER", "The baseline contains a Git LFS pointer for this document")
    if suffix == ".pdf":
        details, rows = _pdf(raw, start, count, project.limits.query_timeout_seconds)
        index_key = "page"
    elif suffix == ".plist":
        details, rows = _binary_plist(raw, start, count)
        index_key = "entry"
    else:
        details, rows = read_spreadsheet(raw, sheet, start, count)
        index_key = "row"
    details.update(path=entry.path, format=suffix[1:])
    return _document_page(project, details, rows, count, index_key)
