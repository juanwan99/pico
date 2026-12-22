"""Run page changes on the teacher's open page and wait for what it really did (edu-core#11560).

Only the page can change itself. Pico streams the actions out (``pico_page_action``) and the
page answers POST /v1/runs/{run_id}/page-result, so the model reads the outcome in this turn.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

RESULT_TIMEOUT_SEC = 45.0

_WAITING: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}


def answer(run_id: str, action_id: str, receipt: dict[str, Any]) -> bool:
    """False when nobody is waiting: timed out, already answered, or not this run's action."""
    waiting = _WAITING.get((run_id, action_id))
    if waiting is None or waiting.done():
        return False
    waiting.set_result(receipt)
    return True


async def run_on_page(run_id: str, actions: list[dict[str, Any]], emit: Any) -> dict[str, Any]:
    """The page's receipt ``{results, image_png_base64?}``; empty when it never answered."""
    action_id = uuid.uuid4().hex
    waiting: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    _WAITING[(run_id, action_id)] = waiting
    try:
        await emit("page.action", {"action_id": action_id, "actions": actions})
        await asyncio.wait({waiting}, timeout=RESULT_TIMEOUT_SEC)
        receipt = waiting.result() if waiting.done() else {}
    finally:
        _WAITING.pop((run_id, action_id), None)
    await emit(
        "page.result",
        {
            "action_id": action_id,
            "answered": bool(receipt),
            "results": receipt.get("results", []),
            "image": bool(receipt.get("image_png_base64")),
        },
    )
    return receipt
