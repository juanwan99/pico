from __future__ import annotations

import base64
import io
import sqlite3
from types import SimpleNamespace
from uuid import UUID, uuid4

import jwt
import pytest
from app import db, run_service
from app.auth import issue_test_token
from app.main import app
from app.settings import get_settings
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    # Start with the old tasks schema and an existing task.
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE tasks (
                id VARCHAR(36) PRIMARY KEY, school_id VARCHAR(128), membership_id VARCHAR(128),
                title VARCHAR(512), conversation_id VARCHAR(128), workspace_id VARCHAR(36),
                created_at DATETIME, updated_at DATETIME
            );
            INSERT INTO tasks (id, school_id, membership_id, title)
            VALUES ('old-task', 'school-a', 'teacher-a', '旧任务');
        """)
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    get_settings.cache_clear()
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)

    async def no_background(*_args):
        pass

    monkeypatch.setattr(run_service, "start_run_background", no_background)
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _headers(school="school-a", member="teacher-a", scopes=None):
    token = issue_test_token(school_id=school, membership_id=member, scopes=scopes)
    return {"Authorization": f"Bearer {token}"}


def _upload(client, headers, filename="photo.png"):
    if filename.endswith(".png"):
        buf = io.BytesIO()
        Image.new("RGB", (2, 2)).save(buf, format="PNG")
        raw = buf.getvalue()
    else:
        raw = b"notes"
    response = client.post(
        "/v1/files",
        headers=headers,
        json={"filename": filename, "content_b64": base64.b64encode(raw).decode()},
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _tasks(client, headers, **params):
    response = client.get("/v1/tasks", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["tasks"]


@pytest.mark.parametrize("upload_fields", [{}, {"upload_ids": []}])
def test_mobile_task_persists_source_and_uuid(client, upload_fields):
    headers = _headers()
    response = client.post(
        "/v1/tasks", headers=headers, json={"prompt": "整理会议纪要", "source": "mobile", **upload_fields}
    )
    assert response.status_code == 200, response.text
    task = response.json()["task"]
    cid = task["conversation_id"]
    assert cid is not None and UUID(cid).version == 4
    assert task["source"] == "mobile"
    assert _tasks(client, headers, conversation_id=cid)[0]["source"] == "mobile"
    detail = client.get(f"/v1/tasks/{task['id']}", headers=headers).json()["task"]
    assert detail["source"] == "mobile"
    assert detail["conversation_id"] == cid
    assert _tasks(client, _headers(member="teacher-b"), conversation_id=cid) == []
    assert _tasks(client, _headers(school="school-b"), conversation_id=cid) == []


def test_the_same_task_id_is_only_created_once(client):
    """The school page names the task itself: a resend after a lost reply finds the first one."""
    body = {"prompt": "整理会议纪要", "source": "mobile", "task_id": str(uuid4())}
    first = client.post("/v1/tasks", headers=_headers(), json=body).json()
    assert first["task"]["id"] == body["task_id"]
    again = client.post("/v1/tasks", headers=_headers(), json={**body, "upload_ids": [_upload(client, _headers())]})
    assert again.status_code == 200, again.text
    assert again.json() == first
    assert len(_tasks(client, _headers(), source="mobile")) == 1
    for other in (_headers(member="teacher-b"), _headers(school="school-b")):
        taken = client.post("/v1/tasks", headers=other, json=body)
        assert (taken.status_code, taken.json()["detail"]["code"]) == (409, "task.id_taken")
    assert client.post("/v1/tasks", headers=_headers(), json={**body, "task_id": "t1"}).status_code == 422


def test_a_resend_finds_its_task_after_the_allowance_ran_out(client):
    body = {"prompt": "整理会议纪要", "source": "mobile", "task_id": str(uuid4())}
    first = client.post("/v1/tasks", headers=_headers(), json=body).json()
    settings = get_settings()
    claims = jwt.decode(
        _headers()["Authorization"].split()[1], settings.pico_jwt_secret,
        algorithms=["HS256"], audience=settings.pico_jwt_aud,
    )
    spent = jwt.encode({**claims, "allowance_tokens_today": 0}, settings.pico_jwt_secret, algorithm="HS256")
    headers = {"Authorization": f"Bearer {spent}"}
    again = client.post("/v1/tasks", headers=headers, json=body)
    assert (again.status_code, again.json()) == (200, first)
    fresh = client.post("/v1/tasks", headers=headers, json={**body, "task_id": str(uuid4())})
    assert (fresh.status_code, fresh.json()["detail"]["code"]) == (403, "tokens.exhausted")


@pytest.mark.parametrize("upload_fields", [{}, {"upload_ids": []}])
def test_legacy_task_keeps_null_conversation(client, upload_fields):
    headers = _headers()
    response = client.post("/v1/tasks", headers=headers, json={"prompt": "整理", **upload_fields})
    assert response.status_code == 200, response.text
    task, run = response.json()["task"], response.json()["run"]
    assert task["conversation_id"] is None
    assert run["task_id"] == task["id"]
    assert run["status"] == "queued"
    assert run["prompt"] == task["title"] == "整理"


def test_task_schema_migrates_existing_rows(client):
    task = client.get("/v1/tasks/old-task", headers=_headers()).json()["task"]
    assert task["title"] == "旧任务"
    assert task["source"] is None
    assert task["conversation_id"] is None


@pytest.mark.parametrize(
    "invalid", ["other-member", "other-school", "missing", "nine"]
)
def test_invalid_upload_rejects_whole_task(client, invalid):
    headers = _headers()
    good = _upload(client, headers)
    invalid_ids = {
        "other-member": lambda: [_upload(client, _headers(member="teacher-b"))],
        "other-school": lambda: [_upload(client, _headers(school="school-b"))],
        "missing": lambda: ["missing-upload-id"],
        "nine": lambda: [_upload(client, headers, f"photo-{i}.png") for i in range(8)],
    }[invalid]()
    before = _tasks(client, headers)
    response = client.post(
        "/v1/tasks",
        headers=headers,
        json={"prompt": "整理", "source": "mobile", "upload_ids": [good, *invalid_ids]},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "upload.invalid"
    if invalid != "nine":
        assert invalid_ids[-1] in response.json()["detail"]["message"]
    assert _tasks(client, headers) == before


def test_eight_photos_are_all_bound(client):
    headers = _headers()
    ids = [_upload(client, headers, f"photo-{i}.png") for i in range(8)]
    response = client.post(
        "/v1/tasks",
        headers=headers,
        json={"prompt": "整理", "source": "mobile", "upload_ids": ids},
    )
    assert response.status_code == 200, response.text
    cid = response.json()["task"]["conversation_id"]
    assert cid
    items = client.get("/v1/artifacts", headers=headers, params={"conversation_id": cid})
    assert {item["id"] for item in items.json()["artifacts"]} == set(ids)


def test_sidebar_files_go_along_and_stay_in_the_sidebar(client):
    """edu-core#11554: 侧栏问过的附件（表格、文字都算）交给工作台，两边各留一份。"""
    from pico_orchestrator.true_pi import runner

    headers = _headers()
    sidebar = {**headers, "X-Conversation-Id": "sidebar-conversation"}
    asked = _upload(client, sidebar, "错题.csv")
    fresh = _upload(client, headers, "说明.txt")

    def hand_over():
        response = client.post(
            "/v1/tasks", headers=headers, json={"prompt": "整理", "source": "mobile", "upload_ids": [asked, fresh]}
        )
        assert response.status_code == 200, response.text
        return response.json()["task"]["conversation_id"]

    def files(cid):
        items = client.get("/v1/artifacts", headers=headers, params={"conversation_id": cid}).json()["artifacts"]
        return {item["title"]: item["id"] for item in items}

    first, second = hand_over(), hand_over()
    assert files("sidebar-conversation") == {"错题.csv": asked}
    assert files(first)["说明.txt"] == fresh
    ids = {files(cid)["错题.csv"] for cid in (first, second)} | {asked}
    assert len(ids) == 3, "交几次都带得过去，互不抢"

    seen = {}
    principal = SimpleNamespace(school_id="school-a", membership_id="teacher-a")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runner, "runner_enabled", lambda _member: True)
        patch.setattr(runner, "remember_conversation_files", lambda _m, cid, got: seen.update({cid: dict(got)}))
        client.portal.call(run_service.mobile_turn_caps, SimpleNamespace(), principal, second)
    assert seen[second] == {"错题.csv": b"notes", "说明.txt": b"notes"}


def test_upload_requires_mobile_source(client):
    headers = _headers()
    photo = _upload(client, headers)
    before = _tasks(client, headers)
    response = client.post("/v1/tasks", headers=headers, json={"prompt": "整理", "upload_ids": [photo]})
    assert response.status_code == 400, response.text
    assert _tasks(client, headers) == before


@pytest.mark.parametrize("source", ["desktop", "", None, 1])
def test_invalid_source_is_bad_request(client, source):
    headers = _headers()
    before = _tasks(client, headers)
    response = client.post("/v1/tasks", headers=headers, json={"prompt": "整理", "source": source})
    assert response.status_code == 400, response.text
    assert _tasks(client, headers) == before


def test_read_only_principal_cannot_create_mobile_task(client):
    headers = _headers(scopes=["ai:read"])
    response = client.post("/v1/tasks", headers=headers, json={"prompt": "整理", "source": "mobile"})
    assert response.status_code == 403, response.text
    assert [task["id"] for task in _tasks(client, headers)] == ["old-task"]


@pytest.mark.parametrize("skill", [None, "skill-deliverable"])
def test_mobile_has_no_image_generator(client, skill):
    from pico_orchestrator.capability_loading import resolve_visible_tools, visible_tools_env

    body = {"prompt": "画结构图", "source": "mobile", "skill_id": skill}
    run = client.post("/v1/tasks", headers=_headers(), json=body).json()["run"]

    async def snapshot():
        async with db.session_factory()() as session:
            return run_service._run_skill_snapshot(await session.get(db.RunRow, run["id"]))

    saved = client.portal.call(snapshot)
    assert (saved or {}).get("id") == skill
    visible = visible_tools_env(resolve_visible_tools((saved or {}).get("tools"))).split(",")
    assert "generate_diagram" in visible
    assert "generate_image" not in visible
