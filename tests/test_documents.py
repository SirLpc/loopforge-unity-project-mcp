import plistlib
from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from test_spreadsheet import MAIN, REL, fixture_xlsx


@pytest.fixture
def document_project(settings, reference):
    from conftest import git
    from unity_project_mcp.project import Project

    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 14 Tf 20 80 Td (Camera fixture) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_blank_page(200, 200)
    output = BytesIO()
    writer.write(output)
    (reference / "client/Docs/Manual.pdf").write_bytes(output.getvalue())
    (reference / "client/Docs/Broken.pdf").write_bytes(b"%PDF-1.4\ninvalid")
    (reference / "client/Docs/Pointer.pdf").write_bytes(b"version https://git-lfs.github.com/spec/v1\n")
    (reference / "client/Docs/Info.plist").write_bytes(plistlib.dumps(
        {"BundleDisplayName": "Unity fixture", "DeviceFamily": [1, 2]}, fmt=plistlib.FMT_BINARY,
    ))
    (reference / "client/Docs/Broken.plist").write_bytes(b"bplist00" + b"\0" * 32)
    names = [f"工作表{i}" * 6 for i in range(12)]
    tabs = "".join(f'<sheet name="{name}" sheetId="{i}" r:id="alpha"/>' for i, name in enumerate(names, 1))
    workbook = f'<workbook xmlns="{MAIN}" xmlns:r="{REL}"><sheets>{tabs}</sheets></workbook>'
    worksheet = f"""<worksheet xmlns="{MAIN}"><sheetData>
        <row r="1"><c t="inlineStr"><is><t>{'文' * 400}</t></is></c><c><v>7</v></c></row>
        <row r="3"><c><v>9</v></c></row>
        </sheetData></worksheet>"""
    (reference / "client/Docs/Budget.xlsx").write_bytes(fixture_xlsx(
        worksheet=worksheet, extra={"xl/workbook.xml": workbook},
    ))
    git(reference, "add", "client/Docs")
    git(reference, "commit", "-qm", "Add document fixtures")
    return Project(settings)


def test_pdf_text_pagination_and_blank_page(document_project):
    result = document_project.invoke("read_document", path="client/Docs/Manual.pdf", limit=1)
    assert result["success"]
    assert result["data"][0]["page"] == 1
    assert "Camera fixture" in result["data"][0]["text"]
    assert result["meta"]["next_start"] == 2 and result["meta"]["page_count"] == 2
    last = document_project.invoke("read_document", path="client/Docs/Manual.pdf", start=2)
    assert last["success"] and last["data"][0]["status"] == "no_extractable_text"
    assert last["meta"]["next_start"] is None


@pytest.mark.parametrize(("basename", "code"), [("Pointer", "GIT_LFS_POINTER"), ("Broken", "INVALID_DOCUMENT")])
def test_pdf_reports_bad_or_unavailable_content(document_project, basename, code):
    result = document_project.invoke("read_document", path=f"client/Docs/{basename}.pdf")
    assert result["error"]["code"] == code


def test_read_file_points_to_document_tool(document_project):
    result = document_project.invoke("read_file", path="client/Docs/Manual.pdf")
    assert result["error"]["code"] == "DOCUMENT_REQUIRED"
    assert "read_document" in result["error"]["message"]


def test_binary_plist_reports_keys_and_paginates(document_project):
    path = "client/Docs/Info.plist"
    text = document_project.invoke("read_file", path=path)
    assert text["error"]["code"] == "DOCUMENT_REQUIRED"
    result = document_project.invoke("read_document", path=path, limit=1)
    assert result["success"] and result["data"] == [
        {"entry": 1, "key": "BundleDisplayName", "value": "Unity fixture"},
    ]
    assert result["meta"]["next_start"] == 2
    last = document_project.invoke("read_document", path=path, start=2)
    assert last["success"] and last["data"][0]["value"] == [1, 2]
    assert last["meta"]["next_start"] is None


def test_bad_plist_has_a_controlled_error(document_project):
    bad = document_project.invoke("read_document", path="client/Docs/Broken.plist")
    assert bad["error"]["code"] == "INVALID_DOCUMENT"


def test_spreadsheet_preserves_small_cells_and_pagination_when_response_is_tight(document_project):
    document_project.limits = document_project.limits.model_copy(update={"max_response_bytes": 1024})
    path = "client/Docs/Budget.xlsx"
    result = document_project.invoke("read_document", path=path, limit=1)
    assert result["success"]
    assert result["data"] == [{"row": 1, "cells": {"B": 7}, "truncated": True}]
    assert result["meta"]["sheets_truncated"] and result["meta"]["sheet_count"] == 12
    assert result["meta"]["next_start"] == 3
    last = document_project.invoke("read_document", path=path, start=3)
    assert last["success"] and last["data"] == [{"row": 3, "cells": {"A": 9}}]
