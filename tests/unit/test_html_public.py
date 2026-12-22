"""T-HTML-PUBLIC: publish/collect plumbing, no scene prompts."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.gateway import ToolError
from pico_orchestrator.html_public import (
    COLLECT_HOOK,
    inject_collect_hook,
    normalize_collect_payload,
    prepare_public_html,
)
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS
from pico_orchestrator.true_pi.runtime import pico_system_text


def test_collect_hook_is_plumbing_not_prompt():
    html = "<html><body><form><input name='n'></form></body></html>"
    out = inject_collect_hook(html)
    assert "__PICO_COLLECT__" in out
    assert "学生" not in out
    assert "教师" not in out
    assert "姓名" not in out
    again = inject_collect_hook(out)
    assert again == out
    assert again.count(COLLECT_HOOK) == 1


def test_collect_payload_caps():
    got = normalize_collect_payload({"n": "ok", "x": 1})
    assert got["n"] == "ok"
    assert got["x"] == 1
    with pytest.raises(ToolError):
        normalize_collect_payload({})
    with pytest.raises(ToolError):
        normalize_collect_payload({f"k{i}": i for i in range(40)})


def test_publish_tools_on_allowlist_and_system_stays_generic():
    assert "publish_html_page" in ALLOWED_GATEWAY_TOOLS
    assert "unpublish_html_page" in ALLOWED_GATEWAY_TOOLS
    assert "bash" not in ALLOWED_GATEWAY_TOOLS
    assert len(ALLOWED_GATEWAY_TOOLS) == 38  # 24 + 7 AI-hands verbs (#1207) + back/hover/tabs (#1217) + fill_form/file_upload (#1219) + page_file/page_fn (#1242) + edu query (edu-core#5147) + enter_workspace (#1522) − school catalog / run_pack (#1813) + edu_save_to_field (#1979)
    assert "generate_diagram" in ALLOWED_GATEWAY_TOOLS
    body = pico_system_text()
    assert "这是什么" not in body
    assert "课件" not in body
    assert "学生端" not in body
    assert "教师看板" not in body
    assert "发布并收表" not in body
    assert "问卷" not in body

    # pico#1320: system.md no longer names publish_html_page by name — the
    # "not a Pico capability" / school-admin-approval rule lives on the tool.
    from pico_orchestrator.tools_builtin import build_default_gateway

    gw = build_default_gateway()
    publish_desc = gw.tools["publish_html_page"].description
    assert "Not a Pico capability" in publish_desc
    assert "school-admin approval" in publish_desc


def test_prepare_public_html_drops_embedded_form_action_none():
    html = (
        "<html><head>"
        "<meta http-equiv=\"Content-Security-Policy\" "
        "content=\"default-src 'none'; form-action 'none';\" />"
        "</head><body><form><input name='n'></form></body></html>"
    )
    out = prepare_public_html(html)
    assert "form-action 'none'" not in out
    assert "__PICO_COLLECT__" in out
    assert "学生" not in out
    assert "问卷" not in out
