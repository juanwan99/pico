"""T-AGENT-EXT-V1: python-docx/pptx edit originals + tool visibility."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.artifact_types import is_valid_ooxml_package
from pico_orchestrator.document_generators import build_docx_document
from pico_orchestrator.office_editors import edit_docx_bytes, edit_pptx_title_bytes
from pico_orchestrator.skill_policy import snapshot_for_skill
from pico_orchestrator.tools_builtin import build_default_gateway, openai_tool_schemas
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS


def _three_para_docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph("第一段保持")
    doc.add_paragraph("第二段也在")
    doc.add_paragraph("第三段很长很长很长很长很长很长很长很长")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _two_slide_pptx() -> bytes:
    from pptx import Presentation

    deck = Presentation()
    first = deck.slides.add_slide(deck.slide_layouts[0])
    first.shapes.title.text = "原标题"
    second = deck.slides.add_slide(deck.slide_layouts[1])
    second.shapes.title.text = "第二页还在"
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def test_edit_docx_keeps_other_paragraphs() -> None:
    raw = _three_para_docx()
    assert is_valid_ooxml_package(raw, ".docx")
    edited = edit_docx_bytes(raw, paragraph_index=3, text="第三段短")
    assert is_valid_ooxml_package(edited, ".docx")
    from docx import Document

    doc = Document(io.BytesIO(edited))
    texts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    assert texts[0] == "第一段保持"
    assert texts[1] == "第二段也在"
    assert texts[2] == "第三段短"
    assert "很长很长" not in texts[2]
    with zipfile.ZipFile(io.BytesIO(edited)) as zf:
        assert "word/document.xml" in zf.namelist()
        assert "word/styles.xml" in zf.namelist()
    generated = build_docx_document(title="x.docx", marker="MARK", body="另造")
    with zipfile.ZipFile(io.BytesIO(generated)) as zf:
        generated_names = set(zf.namelist())
    with zipfile.ZipFile(io.BytesIO(edited)) as zf:
        edited_names = set(zf.namelist())
    assert "word/styles.xml" in edited_names
    assert "word/styles.xml" in generated_names
    assert "MARK" in zf_document_xml(generated)


def zf_document_xml(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        return zf.read("word/document.xml").decode("utf-8")


def test_edit_pptx_keeps_other_slides() -> None:
    raw = _two_slide_pptx()
    edited = edit_pptx_title_bytes(raw, slide_index=1, new_title="课堂导入")
    assert is_valid_ooxml_package(edited, ".pptx")
    from pptx import Presentation

    deck = Presentation(io.BytesIO(edited))
    assert deck.slides[0].shapes.title.text.strip() == "课堂导入"
    assert deck.slides[1].shapes.title.text.strip() == "第二页还在"
    assert len(deck.slides) == 2


def test_sidebar_chat_has_no_edit_or_image_tools() -> None:
    chat = snapshot_for_skill("skill.chat")
    assert chat is not None
    assert chat["tools"] == []
    assert openai_tool_schemas(build_default_gateway(), allowed_tools=[]) == []
    chat_forbidden = {
        "edit_docx_document",
        "edit_pptx_document",
        "generate_diagram",
        "generate_docx_document",
    }
    assert chat_forbidden.isdisjoint(chat["tools"])
    deliver = snapshot_for_skill("skill-deliverable")
    assert deliver is not None
    assert {
        "generate_diagram",
        "sandbox_office_lib",
        "read_office_skill",
    } <= set(deliver["tools"])
    assert "generate_docx_document" not in deliver["tools"]
    assert "sandbox_pptx_lib" not in deliver["tools"]
    assert "edit_docx_document" not in deliver["tools"]
    live = {
        "generate_diagram",
        "sandbox_office_lib",
    }
    gone = {
        "generate_image",
        "edit_docx_document",
        "edit_pptx_document",
        "generate_docx_document",
    }
    assert live <= ALLOWED_GATEWAY_TOOLS
    assert gone.isdisjoint(ALLOWED_GATEWAY_TOOLS)
    gw_names = set(build_default_gateway().tools)
    assert live <= gw_names
    assert gone.isdisjoint(gw_names)
    ts = (ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts").read_text(
        encoding="utf-8"
    )
    for name in live:
        assert f'"{name}"' in ts
    for name in gone:
        assert f'registerTool(\n    pi,\n    "{name}"' not in ts
