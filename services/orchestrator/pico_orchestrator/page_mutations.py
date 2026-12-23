"""Left-page mutation proposals for the edu sidebar (T-PICO-WIRE · Pico half).

edu-core#604: every school page reports ``affordances[]`` (what a human can
fill / tick / click, with the command behind it). The model may *propose* a
mutation against one of those ids; the school shell shows the confirm card and
runs its own command after the teacher confirms. Pico only owns the proposal
ledger and hands the ``mutations`` envelope back. It never executes, never
interprets ``params``, never invents an affordance the page did not report.
Hands marked ``receipt`` run on the open page during the turn, and their real
outcome is the tool's result (edu-core#11560).

Thin adapter: parse → validate id → record. No page model, no rules engine.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pico_orchestrator import page_results
from pico_orchestrator.gateway import Principal, ToolError, ToolSpec
from pico_orchestrator.usage_hook import current_usage_bind

TOOL_NAME = "propose_page_mutation"
_MAX_AFFORDANCES = 400
_MAX_MUTATIONS = 200
_MAX_LABEL = 120
_MAX_PARAMS_CHARS = 20_000
_ACTIONS_SCHEMA_PATH = (
    Path(__file__).resolve().parents[3] / "packages/contracts/schemas/page-mutation-actions.schema.json"
)

TOOL_DESCRIPTION = (
    "Propose changes to the school page open on the left (fill / tick / click / go to a page). "
    "Only ids from this page's affordances are accepted. Hands marked receipt run on the page "
    "now: only done: true in the result means changed. The rest wait for the teacher to confirm "
    "in the school shell; nothing is written for them by this call. "
    "Args: actions, all changes in one call: [{ command, object, summary, idempotency_key, "
    "action?, rows?, cells?, params? }]. command is the affordance's command name; object is that "
    "command's params.object for ctl.*, otherwise the affordance id. ctl.click needs action, "
    "ctl.fill needs cells, ctl.add needs rows (objects); other values go in params. "
    "idempotency_key is unique per action. The old single form affordance_id, params, label "
    "still works; never mix the two forms in one call."
)

TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "object": {"type": "string"},
                    "summary": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                    "action": {"type": "string"},
                    "rows": {"type": "array", "items": {}},
                    "cells": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "row": {"type": "string"},
                                "field": {"type": "string"},
                                "value": {},
                            },
                            "required": ["row", "field", "value"],
                        },
                    },
                    "params": {"type": "object"},
                },
                "required": ["command", "object", "summary", "idempotency_key"],
            },
        },
        "affordance_id": {"type": "string"},
        "params": {"type": "object"},
        "label": {"type": "string"},
    },
}

# The confirm card sits in the sidebar under the chat, not on the page (edu-core#12009).
WAIT_CONFIRM = "等老师点侧栏对话下方的「确认执行」"
NO_RESULT = "没收到左边页面的结果，不能确认改没改成，别重复提，请看左边这一页"

SIDEBAR_NO_HANDS_HINT = (
    "左边这一页今天没有报能力表（affordances）：这轮不能代填、代勾、代点，也没有 propose_page_mutation 这只手。"
    "老师要改左页，如实说这页今天没有手，把要填的内容用文字给出让老师自己填。"
    "不要在正文里写 JSON、affordanceId 或「请确认」装作提案；没有确认条，学校什么都不会改。"
)

SIDEBAR_PAGE_HANDS_HINT = (
    "左边这一页报了能力表（affordances）：人能填、能勾、能点的都在里面，带 id 和当前值（current）。"
    "要改左页，用 propose_page_mutation 提案：优先按 `actions` 一次提交（每项填 `command`、控件或手 `object`、`summary`、`idempotency_key` 及所需参数），也兼容单条 `affordance_id`；人确认后由学校执行，你不要当成已改。"
    "标了 direct 的手（如跳页）网页拿到就做，不出确认条，回话不要叫人点确认；标了 receipt 的当场做完再回你，返回里 done 为 true 才算改好，其余以下一轮最新快照为准。"
    "回答当前页面状态或确认改动是否生效前，先核对本轮最新页面快照和各手 current，本轮 receipt 手返回过的以返回为准；旧值仍在或未生效就如实说明，不要沿用上一轮对话说已改好或已删除。"
    "撤销类操作只在用户明确要求撤销或退回时单独提出，不要与填写、修改等写操作混在同一批。"
    "给出多个互斥方案而用户未指明选哪一项时，先问清楚再动手。"
    "改左页不要用 workspace_write_file / 生成文件冒充。一句话要改几处，同一轮里按先后一起提完，别提一条等一条；部分做不了逐条说原因。"
    "能力表里没有的东西，如实说这页今天没有这只手，缺的是什么。"
)


def normalize_affordances(raw: Any) -> list[dict[str, Any]]:
    """Keep only what Pico needs to validate a proposal. Unknown keys pass through."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or item.get("affordanceId") or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        row = dict(item)
        row["id"] = aid
        out.append(row)
        if len(out) >= _MAX_AFFORDANCES:
            break
    return out


def _from_json_text(text: str | None) -> Any:
    raw = str(text or "").strip()
    if not raw:
        return None
    # System / user payloads may wrap JSON in prose; take the first object.
    start = raw.find("{")
    if start < 0:
        return None
    try:
        return json.loads(raw[start:])
    except json.JSONDecodeError:
        return None


def affordances_from_request(
    metadata: dict[str, Any] | None,
    client_system: str | None,
    prompt: str | None,
) -> list[dict[str, Any]]:
    """edu may carry the page's affordances in metadata, the 附属 system JSON,
    or the json_only user JSON. First non-empty source wins."""
    if isinstance(metadata, dict):
        found = normalize_affordances(metadata.get("affordances"))
        if found:
            return found
    for text in (client_system, prompt):
        parsed = _from_json_text(text)
        if isinstance(parsed, dict):
            found = normalize_affordances(parsed.get("affordances"))
            if found:
                return found
            page = parsed.get("page")
            if isinstance(page, dict):
                found = normalize_affordances(page.get("affordances"))
                if found:
                    return found
    return []


def page_title_from_request(client_system: str | None) -> str:
    parsed = _from_json_text(client_system)
    if isinstance(parsed, dict):
        page = parsed.get("page")
        if isinstance(page, dict):
            return str(page.get("title") or "").strip()[:120]
        return str(parsed.get("title") or "").strip()[:120]
    return ""


def _hand_command(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """edu sends ``command`` as a name beside ``params``, or as ``{name, params}``."""
    command = row.get("command")
    name, params = (
        (command.get("name"), command.get("params"))
        if isinstance(command, dict)
        else (command, row.get("params"))
    )
    return str(name or ""), params if isinstance(params, dict) else {}


def _required_keys(row: dict[str, Any]) -> list[str]:
    raw = row.get("required")
    if not isinstance(raw, list):
        return []
    return [str(k) for k in raw if isinstance(k, str) and k.strip()]


def _drop_repeated_target(action: Any) -> Any:
    """Models copy the action's own object / action into params; the same value twice says nothing new."""
    params = action.get("params") if isinstance(action, dict) else None
    if not isinstance(params, dict):
        return action
    repeated = [k for k in ("object", "action") if k in params and params[k] == action.get(k)]
    if not repeated:
        return action
    return {**action, "params": {k: v for k, v in params.items() if k not in repeated}}


def _schema_error_message(error: Any) -> str:
    """Identify the offending field relative to this action."""
    if "propertyNames" in error.schema_path and isinstance(error.instance, str):
        return f"params 不得包含 {error.instance}"
    if error.validator == "not" and isinstance(error.instance, dict):
        params = error.instance.get("params")
        if isinstance(params, dict):
            for key in ("rows", "cells"):
                if key in error.instance and key in params:
                    return f"{key} 不能同时出现在顶层和 params"
    if error.path:
        return f"{error.json_path.removeprefix('$.')}：{error.message}"
    return error.message


@dataclass
class PageMutationBook:
    """One run's proposals against one page. Lives only for the run."""

    affordances: list[dict[str, Any]]
    page_title: str = ""
    mutations: list[dict[str, Any]] = field(default_factory=list)
    proposal_actions: list[dict[str, Any]] = field(default_factory=list)
    # Actions the open page ran this turn, or may have run (it never answered).
    ran: list[dict[str, Any]] = field(default_factory=list)
    unknown: list[dict[str, Any]] = field(default_factory=list)
    # What the page refused, by the change asked for; doing the same change again replaces it.
    missed: dict[str, str] = field(default_factory=dict)

    def _lookup(self, affordance_id: str) -> dict[str, Any] | None:
        for row in self.affordances:
            if row.get("id") == affordance_id:
                return row
        return None

    def _matching_hand(self, action: dict[str, Any]) -> dict[str, Any] | None:
        command = action["command"]
        object_id = action["object"]
        for row in self.affordances:
            name, command_params = _hand_command(row)
            if name != command:
                continue
            if command.startswith("ctl."):
                if command_params.get("object") != object_id:
                    continue
                if command == "ctl.click" and command_params.get("action") != action.get("action"):
                    continue
            elif row.get("id") != object_id:
                continue
            return row
        return None

    def _taken(self) -> int:
        return sum(map(len, (self.mutations, self.proposal_actions, self.ran, self.unknown)))

    @staticmethod
    def _merged_action_params(action: dict[str, Any]) -> dict[str, Any]:
        params = dict(action.get("params") or {})
        for key in ("action", "rows", "cells"):
            if key in action:
                params[key] = action[key]
        if str(action["command"]).startswith("ctl."):
            params["object"] = action["object"]
        return params

    def _propose_actions(self, args: dict[str, Any]) -> dict[str, Any]:
        extra_keys = [key for key in args if key != "actions"]
        if extra_keys:
            if any(key in args for key in ("affordance_id", "affordanceId", "label")):
                raise ToolError("tool.invalid_arguments", "actions 新形态不能和旧单条字段混用。")
            raise ToolError("tool.invalid_arguments", "actions 新形态只接受 actions 字段。")
        actions = args.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ToolError("tool.invalid_arguments", "actions 必须是非空数组。")

        # Sandbox and office images import the legacy tool without packages/contracts.
        from jsonschema import Draft202012Validator

        schema = json.loads(_ACTIONS_SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema).evolve(
            schema=schema["properties"]["actions"]["items"]
        )
        results: list[dict[str, Any]] = []
        staged = 0
        for action in map(_drop_repeated_target, actions):
            key = action.get("idempotency_key") if isinstance(action, dict) else None
            error = next(validator.iter_errors(action), None)
            if error is not None:
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": f"该项不符合提案合同：{_schema_error_message(error)}",
                    }
                )
                continue

            hand = self._matching_hand(action)
            if hand is None:
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": "当前手不存在或 command 与 object 不匹配",
                    }
                )
                continue
            if hand.get("writable") is False:
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": f"「{hand.get('label') or hand.get('id')}」这个人现在没有写权，只能看。",
                    }
                )
                continue

            merged = self._merged_action_params(action)
            missing = [
                k
                for k in _required_keys(hand)
                if k not in merged
                or merged[k] is None
                or (isinstance(merged[k], str) and not merged[k].strip())
            ]
            if missing:
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": f"「{hand.get('label') or hand.get('id')}」要在 params 里填 {'、'.join(missing)}，照这只手的 hint 填好再提。",
                    }
                )
                continue

            # No answer may still mean done, so a new key does not make it a new change.
            same = {"idempotency_key": "", "summary": ""}
            if any(Draft202012Validator({"const": a}).is_valid(action) for a in self.ran) or any(
                Draft202012Validator({"const": {**a, **same}}).is_valid({**action, **same}) for a in self.unknown
            ):
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": "这一项刚才已经交给左边页面，不重复做",
                    }
                )
                continue

            existing = next(
                (item for item in self.proposal_actions if item.get("idempotency_key") == key),
                None,
            )
            if existing is not None:
                # JSON equality ignores object key order but distinguishes false from 0.
                if Draft202012Validator({"const": existing}).is_valid(action):
                    results.append({"idempotency_key": key, "staged": False, "reason": "已在提案里"})
                else:
                    results.append(
                        {
                            "idempotency_key": key,
                            "staged": False,
                            "reason": "conflict：同键提案内容不同",
                        }
                    )
                continue

            if self._taken() >= _MAX_MUTATIONS:
                results.append(
                    {
                        "idempotency_key": key,
                        "staged": False,
                        "reason": "这一轮提案已满，先让老师确认这一批。",
                    }
                )
                continue

            self.proposal_actions.append(action)
            staged += 1
            result = {"idempotency_key": key, "staged": True}
            if hand.get("direct") is True:
                result["direct"] = True
            results.append(result)

        note = f"本次新增 {staged} 项提案。" if staged else "本次没有新增提案，请查看逐项原因。"
        return {
            "staged": staged,
            "count": len(self.mutations) + len(self.proposal_actions),
            "results": results,
            "note": note + self._staged_note([row for row in results if row["staged"]]),
        }

    @staticmethod
    def _staged_note(staged: list[dict[str, Any]]) -> str:
        direct = sum(item.get("direct") is True for item in staged)
        note = ""
        if direct:
            note += (
                f"{direct} 项将交给左边页面直接办理，不出确认条；"
                "是否生效以左边页面实际结果和下一轮快照为准。"
            )
        if len(staged) > direct:
            note += f"{len(staged) - direct} 项{WAIT_CONFIRM}，未确认前这部分不会执行。"
        return note

    def propose(self, args: dict[str, Any]) -> dict[str, Any]:
        if "actions" in args:
            return self._propose_actions(args)
        aid = str(args.get("affordance_id") or args.get("affordanceId") or "").strip()
        if not aid:
            raise ToolError("page.affordance_required", "要先说改哪一处：affordance_id 不能为空。")
        row = self._lookup(aid)
        if row is None:
            # #1175 PR-2: contract §3 — affordanceId is always one of this
            # request's ids. Catalog command ids are not page hands.
            raise ToolError(
                "page.affordance_unknown",
                "这一页的能力表里没有这个 id，今天没有这只手；把缺的说给老师。",
            )
        if row.get("writable") is False:
            raise ToolError(
                "page.affordance_readonly",
                f"「{row.get('label') or aid}」这个人现在没有写权，只能看。",
            )
        params = args.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ToolError("tool.invalid_arguments", "params 必须是对象。")
        if len(json.dumps(params, ensure_ascii=False)) > _MAX_PARAMS_CHARS:
            raise ToolError("tool.invalid_arguments", "params 太大，拆成多条提案。")
        # edu 给手标了必填参数（required，如跳页的 tab）：漏填就退回，模型同一轮照 hint 补齐再提，
        # 不收一条网页做不了的提案（edu-core#5680：跳页只写了 reason，回话说「这就去」却没跳）
        missing = [k for k in _required_keys(row) if not str(params.get(k) or "").strip()]
        if missing:
            raise ToolError(
                "page.params_required",
                f"「{row.get('label') or aid}」要在 params 里填 {'、'.join(missing)}，照这只手的 hint 填好再提。",
            )
        if self._taken() >= _MAX_MUTATIONS:
            raise ToolError("page.too_many_mutations", "这一轮提案已满，先让老师确认这一批。")
        label = str(args.get("label") or row.get("label") or aid).strip()[:_MAX_LABEL]
        mutation = {
            "affordanceId": aid,
            "params": params,
            "label": label,
            "tier": str(row.get("tier") or "work"),
            "status": "staged",
        }
        self.mutations.append(mutation)
        out = {
            "staged": True,
            "affordanceId": aid,
            "label": label,
            "count": len(self.mutations),
            "note": f"已记入提案，{WAIT_CONFIRM}；未确认前学校什么都没改。",
        }
        # edu 标了 direct 的手（跳页、制卡调版面）网页拿到就做、不出确认条（edu-core#5138）
        if row.get("direct") is True:
            out["direct"] = True
            out["note"] = (
                "已交给左边这页直接办理，不出确认条，不要叫老师点确认；"
                "是否生效以左边页面实际结果和下一轮快照为准。"
            )
        return out

    def _as_actions(self, args: dict[str, Any]) -> dict[str, Any]:
        """The single form on a receipt hand, written as a batch of one."""
        aid = str(args.get("affordance_id") or args.get("affordanceId") or "").strip()
        hand = None if "actions" in args else self._lookup(aid)
        params = args.get("params") or {}
        if hand is None or hand.get("receipt") is not True or not isinstance(params, dict):
            return args
        command, preset = _hand_command(hand)
        params = dict(params)
        lifted = {"action": params.pop("action", preset.get("action"))}
        ref = params.pop("object", None)
        for name, key in (("ctl.fill", "cells"), ("ctl.add", "rows")):
            if command == name:
                lifted[key] = params.pop(key, None)
        action = {
            "command": command,
            "object": preset.get("object") or ref if command.startswith("ctl.") else aid,
            "summary": str(args.get("label") or hand.get("label") or aid).strip()[:_MAX_LABEL],
            "idempotency_key": uuid.uuid4().hex,
            **{key: value for key, value in lifted.items() if value is not None},
        }
        return {"actions": [{**action, "params": params} if params else action]}

    async def act(self, args: dict[str, Any], *, run_id: str, emit: Any) -> dict[str, Any]:
        """Stage the changes; the ones the open page can answer for run now."""
        out = self.propose(self._as_actions(args))
        rows = {row["idempotency_key"]: row for row in out.get("results", []) if row["staged"]}
        now = [
            action
            for action in self.proposal_actions
            if action["idempotency_key"] in rows
            and (self._matching_hand(action) or {}).get("receipt") is True
        ]
        if not now:
            return out
        self.proposal_actions = [a for a in self.proposal_actions if a not in now]
        receipt = await page_results.run_on_page(run_id, now, emit)
        told = {row["idempotency_key"]: row for row in receipt.get("results", [])}
        done = 0
        for action in now:
            key = action["idempotency_key"]
            row, got = rows[key], told.get(key)
            change = json.dumps({**action, "idempotency_key": "", "summary": ""}, sort_keys=True)
            self.missed.pop(change, None)
            row.clear()
            if got is None:
                self.unknown.append(action)
                row.update(idempotency_key=key, done=None, text=NO_RESULT)
                continue
            row.update(idempotency_key=key, done=got["done"], text=got.get("text") or "")
            if got["done"]:
                self.ran.append(action)
                done += 1
            else:
                self.missed[change] = f"{action['summary']}（{row['text']}）"
        staged = [row for row in out["results"] if row.get("staged")]
        out["staged"] = len(staged)
        out["count"] = len(self.mutations) + len(self.proposal_actions)
        out["note"] = (
            f"左边页面当场做成 {done} 项，没做成或没回话 {len(now) - done} 项。"
            "只有 done 为 true 的才算改好；没做成的按 text 改了再来，或照实告诉老师。"
        ) + self._staged_note(staged)
        if receipt.get("image_png_base64"):
            out["image_png_base64"] = receipt["image_png_base64"]
        return out

    def ran_text(self) -> str:
        """What the page did, for a turn the model ended without a word."""
        parts = []
        if self.ran:
            parts.append(f"左边这页已办好：{'；'.join(a['summary'] for a in self.ran)}。")
        if self.missed:
            parts.append(f"没做成：{'；'.join(self.missed.values())}。")
        if self.unknown:
            parts.append(f"{'；'.join(a['summary'] for a in self.unknown)}：{NO_RESULT}。")
        return "".join(parts)

    def proposal_call(self) -> dict[str, Any] | None:
        if not self.proposal_actions:
            return None
        return {"tool": TOOL_NAME, "actions": list(self.proposal_actions)}

    def change_proposal(self) -> dict[str, Any] | None:
        """Pico ledger row (contracts/change-handoff.md). None when nothing staged."""
        if not self.mutations and not self.proposal_actions:
            return None
        title = f"页内改动提案 · {self.page_title}" if self.page_title else "页内改动提案"
        labels = [str(m.get("label") or m.get("affordanceId")) for m in self.mutations]
        labels += [str(a.get("summary") or a.get("command")) for a in self.proposal_actions]
        summary = "；".join(labels[:8])
        if len(labels) > 8:
            summary += f"；…共 {len(labels)} 条"
        payload = {
            "domain": "page",
            "action": "mutations",
            "page_title": self.page_title,
            "mutations": list(self.mutations),
        }
        call = self.proposal_call()
        if call:
            payload["proposal_call"] = call
        return {
            "proposal": {
                "title": title[:200],
                "summary": summary[:1000],
                "payload": payload,
                "status": "proposed",
            }
        }


def register_propose_page_mutation(gateway: Any, book: PageMutationBook | None) -> None:
    """Register the hand on this run's gateway. Without a book it fails closed."""

    async def handler(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        del principal
        if book is None:
            raise ToolError(
                "page.no_affordances",
                "这一页没有报能力表，改不了左页；可以说清楚缺什么。",
            )
        bind = current_usage_bind()
        if bind is None or bind.emit is None:
            return book.propose(args)
        return await book.act(args, run_id=bind.run_id, emit=bind.emit)

    gateway.register(
        ToolSpec(
            name=TOOL_NAME,
            description=TOOL_DESCRIPTION,
            handler=handler,
            school_scoped=False,
        )
    )
