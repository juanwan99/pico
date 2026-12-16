from __future__ import annotations

import base64
import io
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import issue_test_token
from app.main import app
from app.settings import get_settings


def _xlsx_bytes(rows: list[list[str]]) -> bytes:
    shared: list[str] = []
    cells_xml: list[str] = []
    for r, row in enumerate(rows, start=1):
        parts = []
        for c, val in enumerate(row):
            idx = len(shared)
            shared.append(val)
            col = chr(ord("A") + c)
            parts.append(f'<c r="{col}{r}" t="s"><v>{idx}</v></c>')
        cells_xml.append(f'<row r="{r}">{"".join(parts)}</row>')
    sst = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared)
    sheet_xml = (
        '<?xml version="1.0"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(cells_xml)}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="课时" sheetId="1" r:id="rId1" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
        "</sheets></workbook>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{sst}</sst>",
        )
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database = tmp_path / "edu-files.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    with TestClient(app) as test_client:
        yield test_client


def _token() -> str:
    return issue_test_token(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        settings=get_settings(),
    )


def test_post_files_requires_bearer(client: TestClient) -> None:
    res = client.post("/v1/files", json={"filename": "a.csv", "content_b64": "YQ=="})
    assert res.status_code == 401


def test_post_and_get_xlsx_excerpt(client: TestClient) -> None:
    raw = _xlsx_bytes([["班", "周课时"], ["一班", "5"]])
    token = _token()
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}"},
        json={
            "filename": "课时.xlsx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "ok"
    assert body["headline"] == "读到 2 行 / 2 列"
    assert body["id"]
    got = client.get(
        f"/v1/files/{body['id']}",
        headers={"authorization": f"Bearer {token}"},
    )
    assert got.status_code == 200
    assert got.json()["headline"] == "读到 2 行 / 2 列"


def test_post_pptx_persists_original_bytes(client: TestClient) -> None:
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "封面"
    buf = io.BytesIO()
    deck.save(buf)
    raw = buf.getvalue()
    token = _token()
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}"},
        json={
            "filename": "封面.pptx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "ok"
    assert body["id"]
    assert "页" in body["headline"]


def test_post_markdown_is_workspace_readable(client: TestClient, tmp_path, monkeypatch) -> None:
    """T-AGENT-PLAIN-V1 F2: composer .md must land as utf8 Artifact the agent can read."""
    import asyncio

    from app.artifact_store import LedgerArtifactStore
    from app.auth import Principal

    token = _token()
    body_text = "年级：三年级二班。人数：42。学情：识字两极分化。\n"
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": "convo-lesson",
        },
        json={
            "filename": "班情.md",
            "content_b64": base64.b64encode(body_text.encode("utf-8")).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    posted = res.json()
    assert posted["status"] == "ok"
    assert posted["id"]
    assert "三年级二班" in (posted.get("text") or "")

    store = LedgerArtifactStore(
        __import__("app.db", fromlist=["session_factory"]).session_factory(),
        conversation_id="convo-lesson",
    )
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _check() -> None:
        listed = await store.list(principal, limit=20)
        titles = [str(row.get("title") or "") for row in listed]
        assert "班情.md" in titles
        got = await store.read(principal, artifact_id=None, title="班情.md")
        assert got is not None
        assert got.get("content_encoding") == "utf8"
        assert "三年级二班" in str(got.get("content") or "")
        assert "42" in str(got.get("content") or "")

    fetched = client.get(
        f"/v1/files/{posted['id']}",
        headers={"authorization": f"Bearer {token}"},
    )
    assert fetched.status_code == 200, fetched.text
    assert "三年级二班" in (fetched.json().get("text") or "")

    asyncio.run(_check())


def _workspace_bytes(conversation_id: str, pending_id: str | None = None) -> dict[str, bytes]:
    import asyncio

    from app.auth import Principal
    from app.db import session_factory
    from app.edu_files import uploads_for_conversation, workspace_files_from_rows

    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _go() -> tuple[dict[str, bytes], list[dict]]:
        async with session_factory()() as session:
            rows = await uploads_for_conversation(session, principal, conversation_id, pending_id)
            return dict(await workspace_files_from_rows(session, rows)), rows

    files, rows = asyncio.run(_go())
    return files, {r["title"]: r for r in rows}


def test_box_gets_original_bytes_of_csv_and_gbk_text(client: TestClient) -> None:
    """#1090 LC1: the box read a csv as extracted k=v rows. It must get the file."""
    token = _token()
    csv_raw = "姓名,组别,数学\n甲,A,90\n乙,B,缺考\n".encode()
    gbk_raw = "姓名,状态\n王五,出勤\n".encode("gbk")
    md_raw = "# 班情\n人数 42\n".encode()
    for name, raw in (("成绩.csv", csv_raw), ("考勤.txt", gbk_raw), ("班情.md", md_raw)):
        res = client.post(
            "/v1/files",
            headers={"authorization": f"Bearer {token}", "X-Conversation-Id": "convo-box"},
            json={"filename": name, "content_b64": base64.b64encode(raw).decode("ascii")},
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "ok"
    files, rows = _workspace_bytes("convo-box")
    assert files == {"成绩.csv": csv_raw, "考勤.txt": gbk_raw, "班情.md": md_raw}
    # The model's prompt still gets the extract (k=v rows, decoded GBK).
    assert "数学=90" in rows["成绩.csv"]["excerpt"]
    assert "王五" in rows["考勤.txt"]["excerpt"]
    assert rows["班情.md"]["kind"] == "file" and "人数 42" in rows["班情.md"]["excerpt"]


def test_foreign_membership_cannot_read(client: TestClient) -> None:
    raw = _xlsx_bytes([["a", "b"]])
    owner = _token()
    posted = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {owner}"},
        json={
            "filename": "课时.xlsx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    file_id = posted.json()["id"]
    other = issue_test_token(
        school_id="school-a",
        membership_id="m-other",
        scopes=["ai:read"],
        settings=get_settings(),
    )
    res = client.get(
        f"/v1/files/{file_id}",
        headers={"authorization": f"Bearer {other}"},
    )
    assert res.status_code == 404


def test_unread_pdf_still_lands_in_cabinet(client: TestClient) -> None:
    token = _token()
    headers = {"authorization": f"Bearer {token}"}
    res = client.post(
        "/v1/files",
        headers=headers,
        json={
            "filename": "坏.pdf",
            "content_b64": base64.b64encode(b"%PDF-1.4\n%not-a-real-pdf").decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"]
    listed = client.get("/v1/artifacts", params={"mine": True}, headers=headers)
    assert listed.status_code == 200, listed.text
    rows = listed.json()["artifacts"]
    titles = [row["title"] for row in rows]
    assert "坏.pdf" in titles
    kinds = {row["kind"] for row in rows}
    assert "edu_excerpt" not in kinds
    assert "kb_text" not in kinds


def test_paperclip_png_stores_pixel_kind_and_images(client: TestClient) -> None:
    import asyncio

    from app.artifact_store import decode_artifact_payload
    from app.auth import Principal
    from app.db import ArtifactRow, session_factory
    from app.edu_files import images_from_upload_rows, uploads_for_conversation

    png = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02"
        b"\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
        b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    token = _token()
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": "convo-png",
        },
        json={
            "filename": "口令图.png",
            "content_b64": base64.b64encode(png).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    file_id = res.json()["id"]

    async def _check() -> None:
        factory = session_factory()
        principal = Principal(
            school_id="school-a",
            membership_id="m-edu",
            scopes=["ai:run", "ai:read"],
            iss="test",
            aud="test",
            exp=0,
            raw={},
        )
        async with factory() as session:
            src = await session.get(ArtifactRow, file_id)
            assert src is not None
            assert src.kind == "png"
            raw = decode_artifact_payload(src.inline, src.content_encoding)
            assert raw.startswith(b"\x89PNG")
            items = await uploads_for_conversation(session, principal, "convo-png")
            assert any(row["id"] == file_id for row in items)
            images = await images_from_upload_rows(session, items)
        assert images and images[0]["mimeType"] == "image/png"

    asyncio.run(_check())


def test_read_by_title_skips_unread_excerpt(client: TestClient) -> None:
    """Title lookup must hit edu_office, not the later unread JSON sidecar."""
    import asyncio

    from app.artifact_store import LedgerArtifactStore
    from app.auth import Principal
    from app.db import ArtifactRow, session_factory
    from sqlalchemy import select

    token = _token()
    title = "地理答案（XLM1）含补充说明.pdf"
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": "convo-geo",
        },
        json={
            "filename": title,
            "content_b64": base64.b64encode(b"%PDF-1.4\n%scan").decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    office_id = res.json()["id"]

    async def _check() -> None:
        factory = session_factory()
        async with factory() as session:
            kinds = {
                str(row.kind)
                for row in (await session.execute(select(ArtifactRow))).scalars().all()
            }
        assert "edu_office" in kinds
        assert "edu_excerpt" in kinds
        store = LedgerArtifactStore(factory, conversation_id="convo-geo")
        principal = Principal(
            school_id="school-a",
            membership_id="m-edu",
            scopes=["ai:run", "ai:read"],
            iss="test",
            aud="test",
            exp=0,
            raw={},
        )
        got = await store.read(principal, artifact_id=None, title=title)
        assert got is not None
        assert got["kind"] == "edu_office"
        assert got["artifact_id"] == office_id

    asyncio.run(_check())


def test_upload_into_folder_via_multipart(client: TestClient) -> None:
    token = _token()
    headers = {"authorization": f"Bearer {token}"}
    folder = client.post("/v1/my/folders", json={"name": "备课"}, headers=headers)
    assert folder.status_code == 200, folder.text
    folder_id = folder.json()["folder"]["id"]
    res = client.post(
        "/v1/files",
        headers=headers,
        files={"file": ("班情.md", "年级：三班\n".encode(), "text/markdown")},
        data={"folder_id": folder_id},
    )
    assert res.status_code == 200, res.text
    assert res.json()["id"]
    listed = client.get(
        "/v1/artifacts",
        params={"mine": True, "folder_id": folder_id},
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    titles = [row["title"] for row in listed.json()["artifacts"]]
    assert "班情.md" in titles
    kinds = [row["kind"] for row in listed.json()["artifacts"]]
    assert "edu_excerpt" not in kinds


def test_unknown_folder_fails_closed(client: TestClient) -> None:
    token = _token()
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}"},
        json={
            "filename": "a.md",
            "content_b64": base64.b64encode(b"hi").decode("ascii"),
            "folder_id": "00000000-0000-4000-8000-000000000001",
        },
    )
    assert res.status_code == 404


def test_xlsx_cabinet_lists_one_row(client: TestClient) -> None:
    raw = _xlsx_bytes([["班", "周课时"], ["一班", "5"]])
    token = _token()
    headers = {"authorization": f"Bearer {token}"}
    res = client.post(
        "/v1/files",
        headers=headers,
        json={
            "filename": "课时.xlsx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    listed = client.get("/v1/artifacts", params={"mine": True}, headers=headers)
    rows = [row for row in listed.json()["artifacts"] if row["title"] == "课时.xlsx"]
    assert len(rows) == 1
    assert rows[0]["kind"] == "edu_office"


def test_system_tells_pi_to_read_paperclip_documents() -> None:
    """pico#1320: system.md only says attachments are available; the paperclip /
    model-file-channel / re-save detail now lives on workspace_read_file (TS)."""
    system = (
        ROOT / "services" / "orchestrator" / "pico_orchestrator" / "agent_assets" / "system.md"
    ).read_text(encoding="utf-8")
    assert "Files and images the teacher attached this turn are available to you" in system
    assert "没抽出正文" not in system
    bridge = (ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts").read_text(
        encoding="utf-8"
    )
    assert "this-turn chat paperclip documents" in bridge
    assert "model file channel" in bridge
    assert "already on this-turn images" not in bridge
    assert "do not say the file is unreadable" not in bridge
    assert "re-save" in bridge


def test_inject_conversation_uploads_noop_when_empty() -> None:
    from app.edu_files import inject_conversation_uploads

    prompt = "这是什么"
    assert inject_conversation_uploads(prompt, []) == prompt
    assert inject_conversation_uploads(prompt, None) == prompt
    assert "回形针" not in inject_conversation_uploads(prompt, [])


def test_inject_conversation_uploads_cites_excerpt() -> None:
    """#865: names + ids only. Excerpt stays off the teacher turn."""
    from app.edu_files import inject_conversation_uploads

    prompt = "这是什么"
    out = inject_conversation_uploads(
        prompt,
        [
            {
                "id": "art-pdf-1",
                "title": "生物答案.pdf",
                "excerpt": "口令 PICO860-LANTERN 这是 PDF 正文",
            }
        ],
    )
    assert "生物答案.pdf" in out
    assert "PICO860-LANTERN" not in out
    assert "art-pdf-1" in out
    assert out.endswith(prompt)
    assert "学校库" in out


def test_inject_scan_pdf_does_not_weld_unreadable() -> None:
    from app.edu_files import inject_conversation_uploads

    out = inject_conversation_uploads(
        "这是什么",
        [
            {
                "id": "art-scan-1",
                "title": "地理答案（XLM1）含补充说明.pdf",
                "excerpt": "",
                "error": "没抽出正文",
                "page_count": 8,
            }
        ],
    )
    assert "地理答案" in out
    assert "art-scan-1" in out
    assert "直接看图" not in out
    assert "没有文字层" not in out
    assert "把相关页截图上传" not in out
    assert "另存为能复制文字" not in out
    assert "没抽出正文" not in out
    assert "读不了" not in out
    assert out.endswith("这是什么")


def test_inject_ocr_text_only_when_file_channel_missed() -> None:
    from app.edu_files import inject_conversation_uploads

    passed = inject_conversation_uploads(
        "这是什么",
        [
            {
                "id": "art-ok",
                "title": "讲义.pdf",
                "excerpt": "不该出现的摘录",
                "ocr_text": "",
            }
        ],
    )
    assert "不该出现的摘录" not in passed
    assert "OCR 文本" not in passed
    missed = inject_conversation_uploads(
        "这是什么",
        [
            {
                "id": "art-miss",
                "title": "扫描件.pdf",
                "status": "unread",
                "ocr_text": "口令 LANTERN-OCR 出现在扫描页",
            }
        ],
    )
    assert "LANTERN-OCR" in missed
    assert "原件未进文件口" in missed
    assert missed.endswith("这是什么")


def test_inject_conversation_uploads_legacy_doc_is_honest() -> None:
    from app.edu_files import inject_conversation_uploads

    out = inject_conversation_uploads(
        "看看这是什么",
        [
            {
                "id": "art-doc-1",
                "title": "教师教学计划.doc",
                "excerpt": "",
                "status": "unsupported",
                "error": "旧版文档转不开",
            }
        ],
    )
    assert "教师教学计划.doc" in out
    assert "另存为" not in out
    assert "没抽出正文" not in out
    assert "没收到" not in out
    assert "文件口没有" in out


def test_paperclip_pdf_injects_into_this_conversation(client: TestClient) -> None:
    import asyncio

    from app.auth import Principal
    from app.db import session_factory
    from app.edu_files import inject_conversation_uploads, uploads_for_conversation

    token = _token()
    body_text = "年级：三年级二班。人数：42。\n"
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": "convo-paperclip",
        },
        json={
            "filename": "班情.md",
            "content_b64": base64.b64encode(body_text.encode("utf-8")).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _load() -> list:
        factory = session_factory()
        async with factory() as session:
            mine = await uploads_for_conversation(session, principal, "convo-paperclip")
            other = await uploads_for_conversation(session, principal, "convo-other")
        return mine, other

    mine, other = asyncio.run(_load())
    assert other == []
    assert any("三年级二班" in str(row.get("excerpt") or "") for row in mine)
    injected = inject_conversation_uploads("这是什么", mine)
    assert "班情.md" in injected
    assert "三年级二班" not in injected
    assert injected.endswith("这是什么")


def test_empty_content_b64_is_400_not_500(client: TestClient) -> None:
    """Live 2026-09-13 (#985): empty content_b64 raised a pydantic traceback → 500."""
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {_token()}"},
        json={"filename": "空.doc", "content_b64": ""},
    )
    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "file.invalid"
    assert "没有上传" in detail["message"]
    assert "ValidationError" not in res.text


def test_legacy_doc_convert_failure_is_not_a_green_paperclip(
    client: TestClient, monkeypatch
) -> None:
    """#985: OLE that never became OOXML used to answer 200 and ride into the turn
    behind a green paperclip; the teacher only learned from the model. Now the
    upload fails with a human line, the original stays in the cabinet, and the
    conversation does not list it."""
    from pico_orchestrator.gateway import ToolError

    async def boom(*_a, **_k):
        raise ToolError("sandbox.office_unavailable", "旧版文档转不开")

    monkeypatch.setattr("pico_orchestrator.sandbox_sidecar.sidecar_json", boom)
    import asyncio

    from app.auth import Principal
    from app.db import session_factory
    from app.edu_files import load_edu_file, uploads_for_conversation

    token = _token()
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": "convo-legacy-doc",
        },
        json={
            "filename": "教师教学计划.doc",
            "content_b64": base64.b64encode(b"OLE-not-ooxml").decode("ascii"),
        },
    )
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "file.legacy_unconvertible"
    assert detail["id"]
    human = detail["user_message"]
    assert "教师教学计划.doc" in human
    assert "没有附进本轮对话" in human
    assert "我的文件" in human
    assert "OLE" not in human
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _load() -> tuple[list, dict | None]:
        factory = session_factory()
        async with factory() as session:
            rows = await uploads_for_conversation(session, principal, "convo-legacy-doc")
        return rows, await load_edu_file(principal, detail["id"])

    rows, kept = asyncio.run(_load())
    assert not [r for r in rows if r.get("title") == "教师教学计划.doc"]
    assert kept is not None
    assert kept["status"] != "ok"


def _visible_scan_pdf(token: str) -> bytes:
    from io import BytesIO

    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (800, 1000), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
    except OSError:
        font = ImageFont.load_default()
    draw.text((40, 80), token, fill=(0, 0, 0), font=font)
    buf = BytesIO()
    img.save(buf, format="PDF", resolution=72.0)
    return buf.getvalue()


def test_scan_pdf_paperclip_pages_go_to_vision(client: TestClient) -> None:
    import asyncio
    import json

    import pytest
    from sqlalchemy import select

    pytest.importorskip("pypdfium2")
    pytest.importorskip("PIL")

    from app.auth import Principal
    from app.db import ArtifactRow, session_factory
    from app.edu_files import (
        ensure_paperclip_pdf_pages,
        inject_conversation_uploads,
        uploads_for_conversation,
    )
    from pico_orchestrator.vision import clear_conversation_images, conversation_images

    token_text = "PICO860-GEO-SCAN"
    raw = _visible_scan_pdf(token_text)
    token = _token()
    cid = "convo-scan-pdf"
    clear_conversation_images(cid)
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": cid,
        },
        json={
            "filename": "地理答案（XLM1）含补充说明.pdf",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"]
    assert "page_pngs" not in body
    pending = conversation_images(cid)
    assert pending == []
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _round() -> tuple[list, dict]:
        factory = session_factory()
        async with factory() as session:
            rows = await uploads_for_conversation(session, principal, cid)
            excerpt = (
                (
                    await session.execute(
                        select(ArtifactRow).where(ArtifactRow.kind == "edu_excerpt")
                    )
                )
                .scalars()
                .first()
            )
            sidecar = json.loads(excerpt.inline) if excerpt and excerpt.inline else {}
        return rows, sidecar

    rows, sidecar = asyncio.run(_round())
    assert "page_pngs" not in sidecar
    assert len(json.dumps(sidecar)) < 20_000
    injected = inject_conversation_uploads("这是什么", rows)
    assert "地理答案" in injected
    assert "直接看图" not in injected
    assert "没有文字层" not in injected
    assert "把相关页截图上传" not in injected
    assert "没抽出正文" not in injected
    assert "读不了" not in injected

    clear_conversation_images(cid)
    assert conversation_images(cid) == []

    async def _ensure() -> list:
        factory = session_factory()
        async with factory() as session:
            items = await uploads_for_conversation(session, principal, cid)
            await ensure_paperclip_pdf_pages(session, principal, cid, items)
            return items

    items = asyncio.run(_ensure())
    assert conversation_images(cid) == []
    assert items
    injected_again = inject_conversation_uploads("这是什么", items)
    assert "地理答案" in injected_again
    assert "直接看图" not in injected_again
    assert "没抽出正文" not in injected_again
    clear_conversation_images(cid)


def test_new_chat_pdf_is_claimed_by_its_draft_id(client: TestClient) -> None:
    """The first send explicitly identifies the pending upload from /c/new."""
    import asyncio

    import pytest

    pytest.importorskip("pypdfium2")
    pytest.importorskip("PIL")

    from app.auth import Principal
    from app.db import session_factory
    from app.edu_files import (
        ensure_paperclip_pdf_pages,
        inject_conversation_uploads,
        uploads_for_conversation,
    )
    from pico_orchestrator.vision import clear_conversation_images, conversation_images

    raw = _visible_scan_pdf("PICO860-CLAIM-NEW")
    token = _token()
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}", "X-Conversation-Id": "pending_scan"},
        json={
            "filename": "地理答案扫描.pdf",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    assert res.json().get("id")
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )
    cid = "convo-after-new"
    clear_conversation_images(cid)

    async def _claim() -> list:
        factory = session_factory()
        async with factory() as session:
            items = await uploads_for_conversation(session, principal, cid, "pending_scan")
            await ensure_paperclip_pdf_pages(session, principal, cid, items)
            other = await uploads_for_conversation(session, principal, "convo-other-tab")
        return items, other

    items, other = asyncio.run(_claim())
    assert items
    assert items[0]["title"] == "地理答案扫描.pdf"
    assert other == []
    assert conversation_images(cid) == []
    injected = inject_conversation_uploads("这份里面写了什么", items)
    assert "地理答案扫描.pdf" in injected
    assert "直接看图" not in injected
    assert "把相关页截图上传" not in injected
    assert "没抽出正文" not in injected
    clear_conversation_images(cid)


@pytest.mark.parametrize("bridge_first", [True, False])
def test_removed_paperclip_stays_out_of_first_workspace(client: TestClient, bridge_first) -> None:
    pending = "pending_first"
    owner = {"authorization": f"Bearer {_token()}"}
    ids = []
    for raw in (b"remove", b"keep"):
        upload = client.post(
            "/v1/files",
            headers={**owner, "X-Conversation-Id": pending},
            json={"filename": "same.txt", "content_b64": base64.b64encode(raw).decode()},
        )
        assert upload.status_code == 200, upload.text
        ids.append(upload.json()["id"])

    def detach(index, headers=owner, cid=pending):
        return client.delete(
            f"/v1/files/{ids[index]}/draft", headers=headers, params={"conversation_id": cid},
        )

    other = issue_test_token(
        school_id="school-a", membership_id="m-other", scopes=["ai:run"], settings=get_settings(),
    )
    assert detach(1, {"authorization": f"Bearer {other}"}).status_code == 404
    assert detach(1, cid="pending_other").status_code == 404
    removed = detach(0)
    assert removed.status_code == 200, removed.text
    assert client.get(f"/v1/files/{ids[0]}", headers=owner).status_code == 200
    if bridge_first:
        bound = client.post(
            "/v1/tasks/rebind-conversation", headers=owner,
            json={"from_conversation_id": pending, "to_conversation_id": "chat-a"},
        )
        assert bound.json()["updated"] == 1
    files, rows = _workspace_bytes("chat-a", pending)
    assert files == {"same.txt": b"keep"}
    assert rows["same.txt"]["id"] == ids[1]
    assert detach(1, cid="chat-a").status_code == 404
    assert _workspace_bytes("chat-a")[0] == files


def test_pending_draft_paperclip_is_claimed(client: TestClient) -> None:
    """/c/new upload bound to pending_* must ride the first real conversation."""
    import asyncio

    from app.auth import Principal
    from app.db import session_factory
    from app.edu_files import uploads_for_conversation

    token = _token()
    pending = "pending_aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    res = client.post(
        "/v1/files",
        headers={
            "authorization": f"Bearer {token}",
            "X-Conversation-Id": pending,
        },
        json={
            "filename": "本轮草稿.pdf",
            "content_b64": base64.b64encode(b"%PDF-1.4 draft").decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _claim() -> list:
        factory = session_factory()
        async with factory() as session:
            assert not await uploads_for_conversation(session, principal, "another-chat")
            return await uploads_for_conversation(session, principal, "convo-after-new", pending)

    items = asyncio.run(_claim())
    assert items
    assert items[0]["title"] == "本轮草稿.pdf"


@pytest.mark.parametrize("has_run", [False, True])
def test_school_material_before_pending_upload_claim(client: TestClient, has_run: bool) -> None:
    """A saved school original is a file task, not a previous chat turn."""
    import asyncio

    from app.auth import Principal
    from app.db import RunRow, TaskRow, session_factory
    from app.edu_files import uploads_for_conversation, workspace_files_from_rows
    from app.edu_school import _workspace_named_file

    principal = Principal(
        school_id="school-a", membership_id="m-edu", scopes=["ai:run", "ai:read"],
        iss="test", aud="test", exp=0, raw={},
    )
    pending = "pending_local"
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {_token()}", "X-Conversation-Id": pending},
        json={"filename": "local.txt", "content_b64": base64.b64encode(b"local").decode()},
    )
    assert res.status_code == 200, res.text

    async def _read():
        cid = "chat-a"
        await _workspace_named_file(
            principal, filename="school.txt", data=b"school", conversation_id=cid,
        )
        async with session_factory()() as session:
            if has_run:
                session.add(TaskRow(
                    school_id=principal.school_id, membership_id=principal.membership_id,
                    conversation_id=cid, runs=[RunRow(status="succeeded")],
                ))
                await session.commit()
            rows = await uploads_for_conversation(session, principal, cid, pending)
            return dict(await workspace_files_from_rows(session, rows))

    expected = {"school.txt": b"school"}
    if not has_run:
        expected["local.txt"] = b"local"
    assert asyncio.run(_read()) == expected


@pytest.mark.parametrize("minutes", [0, 10])
def test_unbound_paperclip_is_not_stolen(client: TestClient, minutes: int) -> None:
    """A recent upload without a draft ID does not belong to any chat."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from app.auth import Principal
    from app.db import ArtifactRow, session_factory
    from app.edu_files import inject_conversation_uploads, uploads_for_conversation

    token = _token()
    leftover = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}"},
        json={
            "filename": "geo-scan-xlm1.pdf",
            "content_b64": base64.b64encode(b"%PDF-1.4 leftover").decode("ascii"),
        },
    )
    assert leftover.status_code == 200, leftover.text
    leftover_id = leftover.json()["id"]
    fresh = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {token}", "X-Conversation-Id": "pending_fresh"},
        json={
            "filename": "地理答案本轮.md",
            "content_b64": base64.b64encode("本轮正文 PICO860-FRESH\n".encode()).decode("ascii"),
        },
    )
    assert fresh.status_code == 200, fresh.text
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="test",
        aud="test",
        exp=0,
        raw={},
    )

    async def _age_and_claim() -> list:
        factory = session_factory()
        async with factory() as session:
            row = await session.get(ArtifactRow, leftover_id)
            assert row is not None
            row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=minutes)
            await session.commit()
            assert not await uploads_for_conversation(session, principal, "another-chat")
            return await uploads_for_conversation(
                session, principal, "convo-fresh-turn", "pending_fresh"
            )

    items = asyncio.run(_age_and_claim())
    titles = [str(row.get("title") or "") for row in items]
    assert "地理答案本轮.md" in titles
    assert "geo-scan-xlm1.pdf" not in titles
    injected = inject_conversation_uploads("这份里面写了什么", items)
    assert "地理答案本轮.md" in injected
    assert "PICO860-FRESH" not in injected
    assert "geo-scan-xlm1.pdf" not in injected


def test_native_input_file_pdf_rasters_to_images() -> None:
    """#865: native PDF parts are names, not a Pico raster reader."""
    from app.edu_files import images_from_native_pdf_parts
    from app.openai_compat import ChatMessage, _content_text, _last_user_prompt

    raw = _visible_scan_pdf("PICO860-NATIVE")
    payload = base64.b64encode(raw).decode("ascii")
    parts = [
        {"type": "text", "text": "这份是什么"},
        {
            "type": "input_file",
            "filename": "地理答案（XLM1）含补充说明.pdf",
            "file_data": f"data:application/pdf;base64,{payload}",
        },
    ]
    assert "地理答案（XLM1）含补充说明.pdf" in _content_text(parts)
    msg = ChatMessage.model_validate({"role": "user", "content": parts})
    assert "地理答案" in _last_user_prompt([msg])
    images = images_from_native_pdf_parts([msg])
    assert images == []


def test_upload_projects_to_meili_after_commit_off_the_loop(client: TestClient, monkeypatch) -> None:
    """#1135: Meili HTTP never runs on the event loop or under the SQLite write lock.
    edu-core#5619: the upload answers before the projection lands (each Meili write waits ~50 s)."""
    import asyncio
    import os
    import sqlite3
    import threading

    from app import edu_files

    db_file = os.environ["PICO_DATABASE_URL"].split(":///", 1)[1]
    seen: list[tuple[str, bool, bool]] = []
    answered = threading.Event()
    projected = threading.Event()

    def fake_project(_principal, *, artifact_id, title, kind, content):
        assert answered.wait(5), "upload waited for the Meili projection"
        try:
            asyncio.get_running_loop()
            off_loop = False
        except RuntimeError:
            off_loop = True
        conn = sqlite3.connect(db_file, timeout=0.2)
        try:
            conn.execute("BEGIN IMMEDIATE")  # fails fast if a writer holds the lock
            conn.rollback()
            free = True
        except sqlite3.OperationalError:
            free = False
        finally:
            conn.close()
        seen.append((kind, off_loop, free))
        if kind != "kb_text":
            projected.set()
        return True

    monkeypatch.setattr(edu_files, "project_material_artifact", fake_project)
    raw = _xlsx_bytes([["班", "周课时"], ["一班", "5"]])
    res = client.post(
        "/v1/files",
        headers={"authorization": f"Bearer {_token()}"},
        json={"filename": "课时.xlsx", "content_b64": base64.b64encode(raw).decode("ascii")},
    )
    assert res.status_code == 200, res.text
    answered.set()
    assert projected.wait(5)
    assert seen and all(off and free for _, off, free in seen), seen
    assert {k for k, _, _ in seen} >= {"kb_text"}


def test_background_projections_queue_one_at_a_time(client: TestClient, monkeypatch) -> None:
    """pico#1406 review: Meili runs tasks one at a time, so uploads in a row must not
    project side by side (later deletes would time out and hog the shared thread pool)."""
    import threading
    import time

    from app import edu_files

    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "done": 0}

    def fake_project(_principal, *, artifact_id, title, kind, content):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
            state["done"] += 1
        return True

    monkeypatch.setattr(edu_files, "project_material_artifact", fake_project)
    for i in range(3):
        raw = _xlsx_bytes([["班", "周课时"], [f"{i}班", "5"]])
        res = client.post(
            "/v1/files",
            headers={"authorization": f"Bearer {_token()}"},
            json={"filename": f"课时{i}.xlsx", "content_b64": base64.b64encode(raw).decode("ascii")},
        )
        assert res.status_code == 200, res.text
    deadline = time.monotonic() + 5
    while state["done"] < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert state["done"] >= 3, state
    assert state["peak"] == 1, state
