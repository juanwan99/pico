"""Workbench edit-original + image download (real OOXML and ledger)."""

from __future__ import annotations

import base64
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.main import app
from pico_orchestrator.artifact_types import is_valid_ooxml_package
from pico_orchestrator.sandbox_s2 import encode_rgb_png

ONE_PNG = encode_rgb_png(2, 2, b"abc" * 4)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database = tmp_path / "edit-office.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    from app import db as dbmod
    from app.settings import get_settings

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    with TestClient(app) as test_client:
        yield test_client


def _headers(client: TestClient, member="member-a") -> dict[str, str]:
    response = client.post(
        "/v1/dev/token",
        json={"school_id": "school-a", "membership_id": member},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _invoke(client: TestClient, headers: dict[str, str], name: str, arguments: dict):
    return client.post(
        "/v1/tools/invoke",
        headers=headers,
        json={"name": name, "arguments": arguments},
    )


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


def test_upload_edit_docx_download(client) -> None:
    headers = _headers(client)
    raw = _three_para_docx()
    uploaded = client.post(
        "/v1/files",
        headers=headers,
        json={
            "filename": "三段.docx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert uploaded.status_code == 200, uploaded.text
    src_id = uploaded.json()["id"]
    assert src_id
    edited = _invoke(
        client,
        headers,
        "sandbox_office_lib",
        {
            "kind": "docx",
            "title": "三段.docx",
            "artifact_id": src_id,
            "source": (
                "from docx import Document\n"
                "old = load_doc()\n"
                "texts = [p.text for p in old.paragraphs if p.text.strip()]\n"
                "doc = Document()\n"
                "doc.add_paragraph(texts[0])\n"
                "doc.add_paragraph(texts[1])\n"
                "doc.add_paragraph('第三段短，并保留足够长的正文内容。')\n"
                "save_doc(doc)\n"
            ),
        },
    )
    assert edited.status_code == 200, edited.text
    result = edited.json()["result"]
    aid = result["artifact_id"]
    content = client.get(
        f"/v1/artifacts/{aid}/content?download=true",
        headers=headers,
    )
    assert content.status_code == 200
    blob = content.content
    assert is_valid_ooxml_package(blob, ".docx")
    from docx import Document

    doc = Document(io.BytesIO(blob))
    texts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    assert texts[0] == "第一段保持"
    assert texts[1] == "第二段也在"
    assert texts[2].startswith("第三段短")


def test_upload_edit_pptx_download(client) -> None:
    headers = _headers(client)
    raw = _two_slide_pptx()
    uploaded = client.post(
        "/v1/files",
        headers=headers,
        json={
            "filename": "两页.pptx",
            "content_b64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert uploaded.status_code == 200, uploaded.text
    src_id = uploaded.json()["id"]
    edited = _invoke(
        client,
        headers,
        "sandbox_office_lib",
        {
            "kind": "pptx",
            "title": "两页.pptx",
            "artifact_id": src_id,
            "source": (
                "prs = load_deck()\n"
                "prs.slides[0].shapes.title.text = '课堂导入'\n"
                "save_deck(prs)\n"
            ),
        },
    )
    assert edited.status_code == 200, edited.text
    aid = edited.json()["result"]["artifact_id"]
    content = client.get(
        f"/v1/artifacts/{aid}/content?download=true",
        headers=headers,
    )
    blob = content.content
    assert is_valid_ooxml_package(blob, ".pptx")
    from pptx import Presentation

    deck = Presentation(io.BytesIO(blob))
    assert deck.slides[0].shapes.title.text.strip() == "课堂导入"
    assert deck.slides[1].shapes.title.text.strip() == "第二页还在"


def test_retired_image_tool_is_denied_in_chinese(client):
    response = _invoke(client, _headers(client), "generate_image", {"prompt": "插画"})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "tool.not_allowlisted"
    assert detail["message"] == "这里画不了照片、插画，可以做结构图、统计图、网页图形。"


def test_old_picture_open_download_and_embed_with_upload(client):
    from zipfile import ZipFile

    from app.artifact_store import LedgerArtifactStore
    from app.auth import decode_token
    from app.db import session_factory

    headers = _headers(client)
    other = _headers(client, "member-b")

    async def old_picture():
        owner = decode_token(headers["Authorization"].split()[1])
        return await LedgerArtifactStore(session_factory()).write(
            owner, title="旧图.png", content=ONE_PNG, kind="png"
        )

    old = client.portal.call(old_picture)
    for url in (f"/v1/artifacts/{old['artifact_id']}/content", old["download_path"]):
        opened = client.get(url, headers=headers)
        assert opened.status_code == 200 and opened.content == ONE_PNG
        assert client.get(url, headers=other).status_code == 404
    upload = client.post("/v1/files", headers=headers, json={
        "filename": "上传.png", "content_b64": base64.b64encode(ONE_PNG).decode(),
    })
    assert upload.status_code == 200
    for image_id in (old["artifact_id"], upload.json()["id"]):
        doc = _invoke(client, headers, "sandbox_office_lib", {
            "kind": "docx", "title": "带图.docx", "image_artifact_ids": [image_id],
            "source": (
                "from docx import Document\n"
                "doc = Document()\n"
                "doc.add_paragraph('本次教研活动围绕课堂提问开展。各组讨论学生回答的特点，并在下周五前提交本组课堂观察记录。配图如下。')\n"
                "doc.add_picture(IMAGE_PATHS[0])\n"
                "save_doc(doc)"
            ),
        })
        assert doc.status_code == 200, doc.text
        data = client.get(doc.json()["result"]["download_path"], headers=headers)
        with ZipFile(io.BytesIO(data.content)) as package:
            assert package.read("word/media/image1.png") == ONE_PNG
