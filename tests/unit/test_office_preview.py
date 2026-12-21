"""Content-box HTML projection of Office files (Codex-style page/slide)."""

from __future__ import annotations

import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.document_generators import build_docx_document
from pico_orchestrator.office.preview import preview_office_html
from pico_orchestrator.office.render import render_spec
from pico_orchestrator.office.spec import parse_spec

ONE_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc``\x00\x00\x00\x04\x00\x01\xa3\x0a\x0d\xe4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_docx_preview_is_page_not_writer_chrome():
    raw = build_docx_document(title="通知", marker="PREVIEW-DOCX-1", body="第一段\n第二段")
    html = preview_office_html(raw, ".docx")
    assert "第一段" in preview_office_html(raw, ".doc")
    assert "class='page'" in html or 'class="page"' in html
    assert "LibreOffice" not in html
    assert "Writer" not in html
    assert "第一段" in html
    assert "<h1>" in html
    assert "<script" not in html.lower()


def test_pptx_preview_is_slide_cards_with_image():
    spec = parse_spec(
        {
            "kind": "pptx",
            "title": "汇报",
            "blocks": [
                {"type": "slide", "title": "封面", "bullets": ["要点一"]},
                {
                    "type": "slide",
                    "title": "配图",
                    "bullets": ["见图"],
                    "image_artifact_id": "img-1",
                },
            ],
        }
    )
    raw = render_spec(spec, images={"img-1": ONE_PNG})
    html = preview_office_html(raw, ".pptx")
    assert "class='slide" in html or 'class="slide' in html
    assert "封面" in html
    assert "data:image/png" in html
    assert "Impress" not in html
    assert "LibreOffice" not in html
    assert html.count("aria-label") >= 2
    assert "deck-card" in html


def test_xlsx_preview_is_page_table():
    spec = parse_spec(
        {
            "kind": "xlsx",
            "title": "成绩",
            "sheets": [{"name": "Sheet1", "rows": [["科目", "分"], ["语文", "90"]]}],
        }
    )
    raw = render_spec(spec)
    html = preview_office_html(raw, ".xlsx")
    assert "class='page'" in html or 'class="page"' in html
    assert "语文" in html
    assert "<script" not in html.lower()


def test_preview_rejects_fake_office():
    import pytest

    with pytest.raises(ValueError):
        preview_office_html(b"not-zip", ".docx")


def test_preview_doc_name_with_ooxml_bytes_renders():
    raw = build_docx_document(title="计划.docx", marker="DOC-NAME", body="春游名单")
    html = preview_office_html(raw, ".doc")
    assert "春游名单" in html
    assert "class='page'" in html or 'class="page"' in html


def _make_pptx(slide_count: int) -> bytes:
    from pptx import Presentation

    prs = Presentation()
    blank = prs.slide_layouts[6]
    for idx in range(slide_count):
        slide = prs.slides.add_slide(blank)
        box = slide.shapes.add_textbox(100000, 100000, 4000000, 1000000)
        box.text_frame.text = f"幻灯片-{idx + 1}"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_xlsx(sheets: list[tuple[str, list[list[object]]]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    first = True
    for name, rows in sheets:
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_pptx_preview_truncation_notice_and_boundary():
    html24 = preview_office_html(_make_pptx(24), ".pptx")
    assert html24.count("aria-label='第 ") == 24
    assert "完整内容请下载" not in html24
    assert "幻灯片-24" in html24

    html25 = preview_office_html(_make_pptx(25), ".pptx")
    assert html25.count("aria-label='第 ") == 24
    assert "幻灯片-24" in html25
    assert "幻灯片-25" not in html25
    assert "共 25 页，这里只显示前 24 页，完整内容请下载" in html25
    assert "<script" not in html25.lower()


def test_xlsx_preview_truncation_and_multisheet_notices():
    exact_rows = [[f"r{r}c{c}" for c in range(16)] for r in range(40)]
    html_exact = preview_office_html(_make_xlsx([("Sheet1", exact_rows)]), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" not in html_exact
    assert "本文件共" not in html_exact

    # Empty sheet keeps 空表 and does not report truncation.
    html_empty = preview_office_html(_make_xlsx([("Sheet1", [])]), ".xlsx")
    assert "空表" in html_empty
    assert "只显示前 40 行、16 列" not in html_empty
    assert "本文件共" not in html_empty

    # >16 columns with trailing empty cells must NOT report truncation.
    trailing_empty = [[*(f"c{c}" for c in range(16)), None, "", "   "] for _ in range(5)]
    html_trail = preview_office_html(_make_xlsx([("Sheet1", trailing_empty)]), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" not in html_trail

    # >40 rows reports truncation and only renders 40 rows.
    rows41 = [[f"row-{r}"] for r in range(41)]
    html_r41 = preview_office_html(_make_xlsx([("Sheet1", rows41)]), ".xlsx")
    assert "row-39" in html_r41 and "row-40" not in html_r41
    assert "只显示前 40 行、16 列，完整内容请下载" in html_r41
    assert "本文件共" not in html_r41

    # >16 non-empty columns (including falsy 0) reports truncation and clips at 16 cols.
    cols17 = [[*(f"v{c}" for c in range(16)), "col17-hidden"]]
    html_c17 = preview_office_html(_make_xlsx([("Sheet1", cols17)]), ".xlsx")
    assert "v15" in html_c17 and "col17-hidden" not in html_c17
    assert "只显示前 40 行、16 列，完整内容请下载" in html_c17
    html_c17_zero = preview_office_html(_make_xlsx([("Sheet1", [[*(f"v{c}" for c in range(16)), 0]])]), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" in html_c17_zero

    # Multi-sheet workbook without truncation shows only sheet count; with truncation shows both.
    html_two = preview_office_html(_make_xlsx([("主表", [["a"]]), ("副表", [["b"]])]), ".xlsx")
    assert "本文件共 2 张表，这里只显示当前一张" in html_two
    assert "只显示前 40 行、16 列" not in html_two
    html_multi = preview_office_html(
        _make_xlsx([("总表", rows41), ("附表一", [["x"]]), ("附表二", [["y"]])]),
        ".xlsx",
    )
    assert "本文件共 3 张表，这里只显示当前一张" in html_multi
    assert "只显示前 40 行、16 列，完整内容请下载" in html_multi
    assert "<script" not in html_multi.lower()


def test_xlsx_preview_formula_and_styled_empty_rows():
    from openpyxl import Workbook
    from openpyxl.styles import Border, Side

    thin = Side(style="thin")

    # 40 rows of data + styled empty rows 41..45 must NOT report truncation.
    wb_styled = Workbook()
    ws_styled = wb_styled.active
    for r in range(40):
        ws_styled.append([f"r{r}c{c}" for c in range(16)])
    for r in range(41, 46):
        ws_styled.cell(row=r, column=1).border = Border(left=thin)
    buf = io.BytesIO()
    wb_styled.save(buf)
    html_styled = preview_office_html(buf.getvalue(), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" not in html_styled

    # Styled empty row 41 followed by real data on row 42 MUST report truncation.
    ws_styled.cell(row=42, column=1, value="row-42")
    buf2 = io.BytesIO()
    wb_styled.save(buf2)
    html_row42 = preview_office_html(buf2.getvalue(), ".xlsx")
    assert "row-42" not in html_row42
    assert "只显示前 40 行、16 列，完整内容请下载" in html_row42

    # Uncached formula in col 17 (openpyxl without Excel recalc) MUST report truncation.
    wb_formula = Workbook()
    ws_formula = wb_formula.active
    ws_formula.append([*(f"v{c}" for c in range(16)), "=SUM(A1:A2)"])
    buf3 = io.BytesIO()
    wb_formula.save(buf3)
    html_formula = preview_office_html(buf3.getvalue(), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" in html_formula

    # Uncached formula on row 41 MUST also report truncation.
    wb_formula_r41 = Workbook()
    ws_f41 = wb_formula_r41.active
    for r in range(40):
        ws_f41.append([f"r{r}"])
    ws_f41.cell(row=41, column=1, value="=COUNT(A1:A40)")
    buf4 = io.BytesIO()
    wb_formula_r41.save(buf4)
    html_f41 = preview_office_html(buf4.getvalue(), ".xlsx")
    assert "只显示前 40 行、16 列，完整内容请下载" in html_f41
