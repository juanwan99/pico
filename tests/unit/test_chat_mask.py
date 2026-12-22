"""edu-core#11313: the workbench's own copy of a chat, masked once its turn is over."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_ask_mask import ASK, CLEAN, PASSWORD, ledger  # noqa: F401

COPY = {
    "title": "登录练习站…",
    "messages": [
        {"messageId": "m1", "text": ASK},
        {"messageId": "m2", "text": "好的", "content": [{"type": "text", "text": "好的"}]},
        {
            "messageId": PASSWORD,
            "text": "",
            "content": [
                {"type": "think", "think": f"用 {PASSWORD} 登录"},
                {"type": "steer", "steer": PASSWORD, "steerId": PASSWORD},
                {"type": "image_file", "image_file": {"file_id": PASSWORD}},
            ],
        },
    ],
}


@pytest.fixture
def ask():
    from app.main import app

    client = TestClient(app)

    def post(member: str = "member-a", chat: str = "conv", copy: dict = COPY):
        return client.post(
            "/v1/chat/mask",
            json=copy,
            headers={
                "Authorization": "Bearer pico-dev",
                "X-Pico-Membership-Id": f"school-a:{member}",
                "X-Conversation-Id": chat,
            },
        )

    return post


@pytest.mark.asyncio
async def test_only_this_chat_is_masked_and_only_what_was_said(ledger, ask) -> None:  # noqa: F811
    from app import ask_mask

    assert ask().status_code == 204
    await ask_mask.mask_ask("r-two", {PASSWORD})
    ask_mask.take_typed("r-two")  # the run has ended: the workbench asks after that

    body = ask().json()
    assert body == {
        "title": "登录练习站…",
        "messages": [
            {"messageId": "m1", "text": CLEAN},
            {
                "messageId": PASSWORD,
                "text": "",
                "content": [
                    {"type": "think", "think": "用 *** 登录"},
                    {"type": "steer", "steer": "***", "steerId": PASSWORD},
                    {"type": "image_file", "image_file": {"file_id": PASSWORD}},
                ],
            },
        ],
    }
    assert ask(member="member-b").status_code == ask(chat="other").status_code == 204
    ask_mask._chats.clear()


@pytest.mark.asyncio
async def test_the_passwords_are_dropped_after_a_while(ledger, monkeypatch) -> None:  # noqa: F811
    import asyncio

    from app import ask_mask

    monkeypatch.setattr(ask_mask, "CHAT_KEEP_S", 0)
    chat = ("school-a", "member-a", "conv")
    await ask_mask.mask_ask("r-two", {PASSWORD})
    await asyncio.sleep(0.01)
    assert ask_mask.typed_in_chat(chat) == {PASSWORD}  # still running
    ask_mask.take_typed("r-two")
    await asyncio.sleep(0.01)
    assert not ask_mask._chats


@pytest.mark.parametrize(
    ("title", "clean"),
    [
        (f"密码 {PASSWORD}", "密码 ***"),
        (f"密码 {PASSWORD}，填好第…", "密码 ***，填好第…"),
        (f"登录练习站，密码 {PASSWORD[:4]}…", "登录练习站，密码 ***…"),
        ("登录练习站，再把…", "登录练习站，再把…"),
        (f"登录 {PASSWORD[:4]}", f"登录 {PASSWORD[:4]}"),
    ],
)
def test_a_password_cut_by_the_title(title: str, clean: str) -> None:
    from app.ask_mask import mask_chat

    assert mask_chat(title, [], {PASSWORD}) == {"title": clean, "messages": []}
