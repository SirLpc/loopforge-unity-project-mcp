from io import BytesIO
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from unity_project_mcp.errors import ProjectError
from unity_project_mcp.process import QUERY_DEADLINE
from unity_project_mcp.spreadsheet import read_spreadsheet


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"


def fixture_xlsx(*, worksheet=None, target="worksheets/sheet1.xml", target_mode="", extra=None):
    if worksheet is None:
        worksheet = f'''<worksheet xmlns="{MAIN}"><sheetData>
        <row r="1"><c r="A1" t="s"><v>0</v></c>
        <c r="C1" t="inlineStr"><is><r><t>你好</t></r><r><t xml:space="preserve"> 世界</t></r></is></c>
        <c r="D1" t="b"><v>0</v></c><c r="E1" t="b"><v>1</v></c></row>
        <row r="3"><c r="B3"><f>1+1</f><v>2</v></c><c r="C3"><f>2+2</f><v/></c>
        <c r="D3"><v>-1.25e2</v></c><c r="E3" t="e"><v>#REF!</v></c><c r="F3" s="1"/></row>
        <row r="9"><c r="AA9" t="str"><f>"cached"</f><v>cached</v></c></row>
        </sheetData></worksheet>'''
    files = {
        "[Content_Types].xml": '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Override PartName="/xl/workbook.xml"
              ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
            </Types>''',
        "_rels/.rels": f'''<Relationships xmlns="{PACKAGE}">
            <Relationship Id="book" Type="{REL}/officeDocument" Target="xl/workbook.xml"/>
            </Relationships>''',
        "xl/workbook.xml": f'''<workbook xmlns="{MAIN}" xmlns:r="{REL}"><sheets>
            <sheet name="配置" sheetId="2" r:id="alpha"/>
            <sheet name="Index" sheetId="1" r:id="beta"/></sheets></workbook>''',
        "xl/_rels/workbook.xml.rels": f'''<Relationships xmlns="{PACKAGE}">
            <Relationship Id="beta" Type="{REL}/worksheet" Target="/xl/worksheets/sheet2.xml"/>
            <Relationship Id="alpha" Type="{REL}/worksheet" Target="{target}" {target_mode}/>
            <Relationship Id="words" Type="{REL}/sharedStrings" Target="strings.xml"/>
            <Relationship Id="link" Type="{REL}/externalLink" TargetMode="External" Target="https://invalid.test"/>
            </Relationships>''',
        "xl/strings.xml": f'''<sst xmlns="{MAIN}">
            <si><r><t>config</t></r><rPh sb="0" eb="1"><t>phonetic</t></rPh><r><t>字</t></r></si>
            </sst>''',
        "xl/worksheets/sheet1.xml": worksheet,
        "xl/worksheets/sheet2.xml": f'''<worksheet xmlns="{MAIN}"><sheetData>
            <row><c t="inlineStr"><is><t>second</t></is></c><c><v>7</v></c></row>
            </sheetData></worksheet>''',
    }
    files.update(extra or {})
    data = BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as archive:
        for path, value in files.items():
            archive.writestr(path, value)
    return data.getvalue()


def test_default_sheet_reads_literals_and_preserves_workbook_coordinates():
    meta, rows = read_spreadsheet(fixture_xlsx(), None, 1, 1)

    assert meta["sheet"] == "配置"
    assert meta["sheets"] == ["配置", "Index"]
    assert rows == [
        {"row": 1, "cells": {"A": "config字", "C": "你好 世界", "D": False, "E": True}},
        {"row": 3},
    ]
    assert rows[0]["cells"]["D"] is False and rows[0]["cells"]["E"] is True
    assert read_spreadsheet(fixture_xlsx(), None, 3, 1)[1][0] == {
        "row": 3, "cells": {"B": 2, "C": "=2+2", "D": -125.0, "E": "#REF!"},
    }


def test_row_start_uses_sheet_row_numbers():
    _, rows = read_spreadsheet(fixture_xlsx(), "配置", 4, 5)

    assert rows == [{"row": 9, "cells": {"AA": "cached"}}]
    assert read_spreadsheet(fixture_xlsx(), "配置", 10, 5)[1] == []


def test_lookahead_keeps_coordinate_without_requiring_next_rows_cells():
    xml = f'''<worksheet xmlns="{MAIN}"><sheetData>
        <row r="1"><c><v>42</v></c></row>
        <row r="3"><c t="s"><v>9</v></c></row>
        </sheetData></worksheet>'''
    raw = fixture_xlsx(worksheet=xml)
    assert read_spreadsheet(raw, None, 1, 1)[1] == [{"row": 1, "cells": {"A": 42}}, {"row": 3}]
    with pytest.raises(ProjectError) as error:
        read_spreadsheet(raw, None, 3, 1)
    assert error.value.code == "INVALID_DOCUMENT"


def test_named_sheet_accepts_implicit_row_and_column_references():
    meta, rows = read_spreadsheet(fixture_xlsx(), "Index", 1, 5)

    assert meta["sheet"] == "Index"
    assert rows == [{"row": 1, "cells": {"A": "second", "B": 7}}]


def test_unknown_sheet_has_a_sheet_error():
    with pytest.raises(ProjectError) as error:
        read_spreadsheet(fixture_xlsx(), "missing", 1, 2)
    assert error.value.code == "SHEET_NOT_FOUND"


@pytest.mark.parametrize("raw", [
    b"not a ZIP",
    fixture_xlsx(target="https://invalid.test/out.xml", target_mode='TargetMode="External"'),
    fixture_xlsx(worksheet=f'<!DOCTYPE worksheet [<!ENTITY test "data">]><worksheet xmlns="{MAIN}"/>'),
    fixture_xlsx(worksheet=f'<worksheet xmlns="{MAIN}"><sheetData><row r="1">'),
    fixture_xlsx(worksheet=f'<worksheet xmlns="{MAIN}"><sheetData><row r="1"><c t="s"><v>9</v></c></row>'
                           '</sheetData></worksheet>'),
], ids=["zip", "external-sheet", "doctype", "incomplete-xml", "missing-string"])
def test_invalid_workbook_has_a_data_error(raw):
    with pytest.raises(ProjectError) as error:
        read_spreadsheet(raw, None, 1, 2)
    assert error.value.code == "INVALID_DOCUMENT"


def test_bounds_decompressed_worksheet_size():
    xml = f'<worksheet xmlns="{MAIN}"><sheetData/></worksheet>' + ' ' * (17 * 1024 * 1024)
    with pytest.raises(ProjectError) as error:
        read_spreadsheet(fixture_xlsx(worksheet=xml), None, 1, 1)
    assert error.value.code == "FILE_TOO_LARGE"


def test_reused_shared_string_cannot_expand_page_without_limit():
    rows = ''.join(f'<row r="{row}"><c t="s"><v>0</v></c></row>' for row in range(1, 101))
    xml = f'<worksheet xmlns="{MAIN}"><sheetData>{rows}</sheetData></worksheet>'
    words = f'<sst xmlns="{MAIN}"><si><t>{"x" * 32000}</t></si></sst>'

    _, rows = read_spreadsheet(fixture_xlsx(worksheet=xml, extra={"xl/strings.xml": words}), None, 1, 100)

    assert rows[0] == {"row": 1, "cells": {"A": "x" * 32000}}
    assert len(rows) == 33


def test_bounds_zip_directory_size_even_for_small_uncompressed_parts():
    extras = {f"other/{number}/" + "x" * 62000: "" for number in range(17)}

    with pytest.raises(ProjectError) as error:
        read_spreadsheet(fixture_xlsx(extra=extras), None, 1, 1)
    assert error.value.code == "FILE_TOO_LARGE"


def test_formula_preserves_an_explicit_empty_string_cache():
    xml = f'''<worksheet xmlns="{MAIN}"><sheetData>
        <row><c t="str"><f>""</f><v/></c><c t="str"><f>"no cache"</f></c></row>
        </sheetData></worksheet>'''

    _, rows = read_spreadsheet(fixture_xlsx(worksheet=xml), None, 1, 2)

    assert rows == [{"row": 1, "cells": {"A": "", "B": '="no cache"'}}]


def test_workbook_read_checks_query_deadline():
    raw = fixture_xlsx()
    token = QUERY_DEADLINE.set(monotonic() - 1)
    try:
        with pytest.raises(ProjectError) as error:
            read_spreadsheet(raw, None, 1, 2)
    finally:
        QUERY_DEADLINE.reset(token)
    assert error.value.code == "SEARCH_TIMEOUT"
