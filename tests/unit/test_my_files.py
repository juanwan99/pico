"""T-FILES-PLACE: my-files folders, archive bind, no auto school land."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import Principal, issue_test_token
from app.edu_school import land_generated_artifact
from app.settings import get_settings


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database = tmp_path / "my-files.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "")
    from app import db as dbmod
    from app.main import app
    from app.settings import get_settings as gs

    dbmod._engine = None
    dbmod._Session = None
    gs.cache_clear()
    with TestClient(app) as test_client:
        yield test_client
    dbmod._engine = None
    dbmod._Session = None
    gs.cache_clear()


def _headers(client: TestClient) -> dict[str, str]:
    token = issue_test_token(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        settings=get_settings(),
    )
    return {
        "Authorization": f"Bearer {token}",
        "X-Pico-Membership-Id": "school-a:m-edu",
    }


def test_create_folder_and_bind_archive(client) -> None:
    headers = _headers(client)
    created = client.post("/v1/my/folders", json={"name": "备课"}, headers=headers)
    assert created.status_code == 200, created.text
    folder_id = created.json()["folder"]["id"]
    listed = client.get("/v1/my/folders", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    put = client.put(
        "/v1/my/archive",
        json={"conversation_id": "c1", "folder_id": folder_id},
        headers=headers,
    )
    assert put.status_code == 200, put.text
    assert put.json()["folder_id"] == folder_id
    got = client.get("/v1/my/archive", params={"conversation_id": "c1"}, headers=headers)
    assert got.json()["folder_id"] == folder_id


def test_create_empty_name_defaults_and_unique(client) -> None:
    headers = _headers(client)
    first = client.post("/v1/my/folders", json={"name": ""}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["folder"]["name"] == "新建文件夹"
    assert first.json()["folder"]["parent_id"] == ""
    second = client.post("/v1/my/folders", json={"name": ""}, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["folder"]["name"] == "新建文件夹 (2)"
    renamed = client.patch(
        f"/v1/my/folders/{first.json()['folder']['id']}",
        json={"name": "备课"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["folder"]["name"] == "备课"


def test_delete_empty_folder_only(client) -> None:
    headers = _headers(client)
    empty = client.post("/v1/my/folders", json={"name": "空夹"}, headers=headers)
    assert empty.status_code == 200, empty.text
    empty_id = empty.json()["folder"]["id"]
    parent = client.post("/v1/my/folders", json={"name": "有子"}, headers=headers)
    parent_id = parent.json()["folder"]["id"]
    client.post(
        "/v1/my/folders",
        json={"name": "子", "parent_id": parent_id},
        headers=headers,
    )
    blocked = client.delete(f"/v1/my/folders/{parent_id}", headers=headers)
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"]["code"] == "folder_not_empty"
    deleted = client.delete(f"/v1/my/folders/{empty_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    listed = client.get("/v1/my/folders", headers=headers)
    ids = {row["id"] for row in listed.json()["folders"]}
    assert empty_id not in ids
    assert parent_id in ids


def test_create_nested_folder_under_parent(client) -> None:
    headers = _headers(client)
    parent = client.post("/v1/my/folders", json={"name": "备课"}, headers=headers)
    assert parent.status_code == 200, parent.text
    parent_id = parent.json()["folder"]["id"]
    child = client.post(
        "/v1/my/folders",
        json={"name": "", "parent_id": parent_id},
        headers=headers,
    )
    assert child.status_code == 200, child.text
    body = child.json()["folder"]
    assert body["name"] == "新建文件夹"
    assert body["parent_id"] == parent_id
    listed = client.get("/v1/my/folders", headers=headers)
    assert listed.status_code == 200
    by_id = {row["id"]: row for row in listed.json()["folders"]}
    assert by_id[body["id"]]["parent_id"] == parent_id
    same = client.post(
        "/v1/my/folders",
        json={"name": "新建文件夹", "parent_id": parent_id},
        headers=headers,
    )
    assert same.status_code == 200, same.text
    assert same.json()["folder"]["name"] == "新建文件夹 (2)"
    root_again = client.post(
        "/v1/my/folders",
        json={"name": "新建文件夹", "parent_id": ""},
        headers=headers,
    )
    assert root_again.status_code == 200, root_again.text
    assert root_again.json()["folder"]["name"] == "新建文件夹"
    assert root_again.json()["folder"]["parent_id"] == ""


def test_write_stays_in_archive_folder_and_does_not_auto_land(client) -> None:
    headers = _headers(client)
    created = client.post("/v1/my/folders", json={"name": "教案夹"}, headers=headers)
    folder_id = created.json()["folder"]["id"]
    client.put(
        "/v1/my/archive",
        json={"conversation_id": "c-write", "folder_id": folder_id},
        headers=headers,
    )

    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    store = LedgerArtifactStore(session_factory(), conversation_id="c-write")
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={},
    )

    async def _run() -> dict:
        return await store.write(
            principal,
            title="通知.html",
            content="<p>灰</p>",
            kind="html",
        )

    out = asyncio.run(_run())
    assert "school" not in out
    assert out["folder_id"] == folder_id
    listed = client.get(
        "/v1/artifacts",
        params={"mine": True, "folder_id": folder_id},
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    titles = [row["title"] for row in listed.json()["artifacts"]]
    assert "通知.html" in titles


def test_land_generated_artifact_without_field_is_honest(monkeypatch) -> None:
    monkeypatch.setenv("PICO_EDU_BASE_URL", "https://edu.example")
    get_settings.cache_clear()
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={},
    )

    async def _run() -> dict:
        return await land_generated_artifact(
            principal,
            title="页.html",
            content="<p>灰</p>",
            field_id="",
        )

    body = asyncio.run(_run())
    assert body["landed"] is False
    assert body["code"] == "need_named_field"
    assert "转存到的学校位置" in (body.get("user_message") or "")
    get_settings.cache_clear()


def test_transfer_unconfigured_is_honest(client) -> None:
    headers = _headers(client)
    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    store = LedgerArtifactStore(session_factory(), conversation_id="c-xfer")
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={},
    )
    out = asyncio.run(
        store.write(principal, title="页.html", content="<p>灰</p>", kind="html")
    )
    field = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    res = client.post(
        f"/v1/my/artifacts/{out['artifact_id']}/transfer",
        json={"field_id": field, "mode": "copy"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body.get("landed") is False
    assert body.get("configured") is False or body.get("code") == "edu.unconfigured"
    assert "还留在我的文件" in (body.get("user_message") or "")


def test_transfer_without_field_does_not_write(client) -> None:
    headers = _headers(client)
    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    store = LedgerArtifactStore(session_factory())
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={},
    )
    out = asyncio.run(
        store.write(principal, title="页.html", content="<p>灰</p>", kind="html")
    )
    res = client.post(
        f"/v1/my/artifacts/{out['artifact_id']}/transfer",
        json={"field_id": "", "mode": "copy"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json().get("landed") is False
    assert "转存到的学校位置" in (res.json().get("user_message") or "")


def test_office_write_overwrites_teacher_disk(client, tmp_path, monkeypatch) -> None:
    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory
    from pico_orchestrator.sandbox_persist import read_owner_disk_file

    monkeypatch.setenv("PICO_SANDBOX_DISK", str(tmp_path / "teacher-disks"))
    store = LedgerArtifactStore(session_factory(), conversation_id="c-office-disk")
    principal = Principal(
        school_id="school-a",
        membership_id="m-edu",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={},
    )
    asyncio.run(store.write(principal, title="deck.pptx", content=b"PK-v1", kind="pptx"))
    asyncio.run(store.write(principal, title="deck.pptx", content=b"PK-v2-edit", kind="pptx"))
    asyncio.run(store.write(principal, title="cover.jpg", content=b"JPEG", kind="jpg"))
    assert read_owner_disk_file("school-a", "m-edu", "deck.pptx") == b"PK-v2-edit"
    names = list((tmp_path / "teacher-disks" / "school-a" / "m-edu").iterdir())
    assert [p.name for p in names] == ["deck.pptx"]


def test_list_my_artifacts_paginates_stably_and_isolates_members(client) -> None:
    from datetime import UTC, datetime

    from app.db import ArtifactRow, TaskRow, session_factory

    headers = _headers(client)
    tok = issue_test_token(school_id="school-a", membership_id="m-other", scopes=["ai:read"], settings=get_settings())
    other_headers = {"Authorization": f"Bearer {tok}", "X-Pico-Membership-Id": "school-a:m-other"}
    t1 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC).replace(tzinfo=None)
    t2 = datetime(2026, 11, 2, 8, 0, tzinfo=UTC).replace(tzinfo=None)

    async def _seed() -> None:
        async with session_factory()() as s:
            s.add_all([
                TaskRow(id="t-mine", school_id="school-a", membership_id="m-edu", title="m"),
                TaskRow(id="t-other", school_id="school-a", membership_id="m-other", title="o"),
                *[ArtifactRow(id=f"art-{i:02d}", task_id="t-mine", kind="html", title=f"f-{i}.html", created_at=t1) for i in range(5)],
                ArtifactRow(id="art-skip", task_id="t-mine", kind="doc", title=" 回复摘要 ", created_at=t2),
                ArtifactRow(id="art-other", task_id="t-other", kind="html", title="o.html", created_at=t2),
            ])
            await s.commit()

    asyncio.run(_seed())
    seen_ids, page_sizes, offset = [], [], 0
    for _ in range(5):
        body = client.get("/v1/artifacts", params={"mine": True, "limit": 2, "offset": offset}, headers=headers).json()
        ids = [r["id"] for r in body["artifacts"]]
        page_sizes.append(len(ids))
        seen_ids.extend(ids)
        if not body.get("has_more"):
            assert body.get("next_offset") is None
            break
        assert body["next_offset"] == offset + len(ids)
        offset = body["next_offset"]
    assert page_sizes == [2, 2, 1] and seen_ids == ["art-04", "art-03", "art-02", "art-01", "art-00"]
    other = client.get("/v1/artifacts", params={"mine": True, "limit": 10}, headers=other_headers)
    assert other.status_code == 200 and [r["id"] for r in other.json()["artifacts"]] == ["art-other"]


def test_task_and_conversation_artifacts_include_sort_metadata(client) -> None:
    from datetime import UTC, datetime

    from app.db import ArtifactRow, TaskRow, session_factory

    headers = _headers(client)
    ts = datetime(2026, 11, 20, 9, 30, tzinfo=UTC).replace(tzinfo=None)

    async def _seed() -> None:
        async with session_factory()() as s:
            s.add_all([
                TaskRow(
                    id="t-meta",
                    school_id="school-a",
                    membership_id="m-edu",
                    conversation_id="c-meta",
                    title="m",
                ),
                ArtifactRow(
                    id="a-meta",
                    task_id="t-meta",
                    run_id="r-meta",
                    kind="doc",
                    title="讲义",
                    inline="hello",
                    created_at=ts,
                ),
            ])
            await s.commit()

    asyncio.run(_seed())
    task_arts = client.get("/v1/tasks/t-meta", headers=headers).json()["artifacts"]
    assert task_arts[0]["created_at"] == ts.isoformat() and task_arts[0]["byte_size"] == 5
    convo_arts = client.get(
        "/v1/artifacts", params={"conversation_id": "c-meta"}, headers=headers
    ).json()["artifacts"]
    assert convo_arts[0]["byte_size"] == 5 and convo_arts[0]["run_id"] == "r-meta"
    assert convo_arts[0]["created_at"] == ts.isoformat()
