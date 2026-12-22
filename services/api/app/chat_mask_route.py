"""The workbench has its own copy of a chat masked here (edu-core#11313)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel

from app.ask_mask import mask_chat, typed_in_chat
from app.auth import Principal, require_scope

router = APIRouter(tags=["conversations"])


class ChatCopy(BaseModel):
    title: str = ""
    messages: list[dict[str, Any]] = []


@router.post("/v1/chat/mask")
async def chat_mask(
    body: ChatCopy,
    x_conversation_id: str = Header(alias="X-Conversation-Id"),
    principal: Principal = Depends(require_scope("ai:run")),
) -> Any:
    """204: nothing was typed in this chat. The password itself never leaves this process."""
    typed = typed_in_chat((principal.school_id, principal.membership_id, x_conversation_id))
    return mask_chat(body.title, body.messages, typed) if typed else Response(status_code=204)
