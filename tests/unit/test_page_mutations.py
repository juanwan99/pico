"""T-PICO-WIRE (Pico half · #975): left-page proposals from the edu sidebar.

The page reports affordances; the model may stage mutations against those ids
only; Pico records them in its ledger shape and hands the envelope back.
Nothing here executes a school command.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from test_first_turn_bytes import TS, _call_args

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator import page_mutations
from pico_orchestrator.capability_loading import (
    CORE_VISIBLE_TOOLS,
    EXTENDED_TOOLS,
    resolve_visible_tools,
)
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.page_mutations import (
    SIDEBAR_PAGE_HANDS_HINT,
    TOOL_DESCRIPTION,
    TOOL_NAME,
    TOOL_PARAMETERS,
    PageMutationBook,
    affordances_from_request,
    normalize_affordances,
    page_title_from_request,
)
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.tools_builtin import build_default_gateway, openai_tool_schemas
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS

AFFORDANCES = [
    {"id": "cell:c1:mon:3", "kind": "cell", "label": "周一第3节", "tier": "work", "writable": True},
    {"id": "input:lesson:l1:weekly", "kind": "input", "label": "英语 周课时", "current": 4},
    {"id": "action:writeback", "kind": "action", "label": "回写日常", "tier": "final"},
    {"id": "check:rule:9", "kind": "check", "label": "硬规则9", "writable": False},
]

ACTION_HANDS = [
    {
        "id": "button:submit",
        "label": "提交",
        "writable": True,
        "command": {"name": "ctl.click", "params": {"object": "button", "action": "submit"}},
    },
    {
        "id": "form:lesson",
        "label": "课程表",
        "writable": True,
        "command": {"name": "ctl.fill", "params": {"object": "form"}},
        "required": ["cells"],
    },
    {
        "id": "nav:home",
        "label": "首页",
        "writable": True,
        "direct": True,
        "command": {"name": "shell.nav", "params": {}},
    },
    {
        "id": "table:lesson",
        "label": "课表单元格",
        "writable": True,
        "command": {"name": "web.table.fill_cells", "params": {"object": "table"}},
    },
    {
        "id": "row:lesson",
        "label": "新增课程",
        "writable": True,
        "command": {"name": "ctl.add", "params": {"object": "row"}},
    },
    {
        "id": "button:readonly",
        "label": "只读按钮",
        "writable": False,
        "command": {"name": "ctl.click", "params": {"object": "button", "action": "readonly"}},
    },
    {
        "id": "button:required",
        "label": "带必填按钮",
        "writable": True,
        "command": {"name": "ctl.click", "params": {"object": "button", "action": "required"}},
        "required": ["reason"],
    },
]


def _action_book() -> PageMutationBook:
    return PageMutationBook(affordances=normalize_affordances(ACTION_HANDS))


def _click(key: str = "click-1") -> dict[str, object]:
    return {
        "command": "ctl.click",
        "object": "button",
        "action": "submit",
        "summary": "提交课程",
        "idempotency_key": key,
    }


def _fill(key: str = "fill-1") -> dict[str, object]:
    return {
        "command": "ctl.fill",
        "object": "form",
        "summary": "填写课程",
        "idempotency_key": key,
        "cells": [{"row": "1", "field": "name", "value": "数学"}],
    }


@dataclass
class _P:
    school_id: str = "s1"
    membership_id: str = "m1"
    scopes: tuple[str, ...] = ("ai:run",)


def _ts_page_tool_definition() -> dict[str, object]:
    src = TS.read_text(encoding="utf-8")
    calls = [
        _call_args(src, match.end())
        for match in re.finditer(r"registerTool\(", src)
    ]
    (args,) = [call for call in calls if call[:2] == ["pi", json.dumps(TOOL_NAME)]]
    assert args[3].startswith("Type.Object(")
    fields = _call_args(args[3], len("Type.Object("))[0]
    properties = {}
    required = []
    # Reuse the first-turn gate's splitter for the object fields and Optional call too.
    for field in _call_args(fields, 1):
        if not field:
            continue
        name, value = (part.strip() for part in field.split(":", 1))
        optional = value.startswith("Type.Optional(")
        if optional:
            (value,) = _call_args(value, len("Type.Optional("))
        else:
            required.append(name)
        kind = re.fullmatch(r"Type\.(String|Object)\(.*\)", value, re.DOTALL)
        assert kind, f"unexpected parameter definition: {value}"
        properties[name] = {"type": kind[1].lower()}
    return {
        "description": json.loads(args[2]),
        "parameters": {"type": "object", "properties": properties, "required": required},
    }


@pytest.mark.parametrize("part", ["description", "parameters"])
def test_page_mutation_tool_definitions_align(part: str) -> None:
    (schema,) = openai_tool_schemas(allowed_tools=[TOOL_NAME])
    assert _ts_page_tool_definition()[part] == schema["function"][part]


def test_page_mutation_openai_schema_uses_page_parameters() -> None:
    (schema,) = openai_tool_schemas(allowed_tools=[TOOL_NAME])
    function = schema["function"]
    assert function["parameters"] == {
        "type": "object",
        "properties": {
            "affordance_id": {"type": "string"},
            "params": {"type": "object"},
            "label": {"type": "string"},
        },
        "required": ["affordance_id"],
    }
    assert function["parameters"] is page_mutations.TOOL_PARAMETERS
    assert function["description"] == TOOL_DESCRIPTION
    assert "Only ids from this page's affordances are accepted" in TOOL_DESCRIPTION


def test_page_mutation_model_definition_is_unchanged() -> None:
    assert hashlib.sha256(TOOL_DESCRIPTION.encode()).hexdigest() == (
        "b7b40cf49da38afaf90e4b6bdb5dfefa6c5a0cf95e25895d36c84bfd9117228a"
    )
    assert hashlib.sha256(
        json.dumps(TOOL_PARAMETERS, sort_keys=True).encode()
    ).hexdigest() == "c6e50f7777e9b8648d095c4463c0b2790d325f8274efafc9916022f0e7105d64"


def test_action_contract_definitions_match_edu_core() -> None:
    schema = json.loads(
        (ROOT / "packages/contracts/schemas/page-mutation-actions.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert schema["$defs"]["text"] == {
        "type": "string",
        "minLength": 1,
        "pattern": r"\S",
    }
    assert schema["$defs"]["action"] == {
        "type": "object",
        "additionalProperties": False,
        "required": ["command", "object", "summary", "idempotency_key"],
        "properties": {
            "command": {"$ref": "#/$defs/text"},
            "object": {"$ref": "#/$defs/text"},
            "action": {"$ref": "#/$defs/text"},
            "rows": {
                "type": "array",
                "items": {"oneOf": [{"$ref": "#/$defs/text"}, {"type": "object"}]},
            },
            "cells": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["row", "field", "value"],
                    "properties": {
                        "row": {"$ref": "#/$defs/text"},
                        "field": {"$ref": "#/$defs/text"},
                        "value": {},
                    },
                },
            },
            "params": {
                "type": "object",
                "propertyNames": {
                    "not": {"enum": ["object", "action", "do", "stale_check"]}
                },
            },
            "summary": {"$ref": "#/$defs/text"},
            "idempotency_key": {"$ref": "#/$defs/text"},
        },
        "allOf": [
            {
                "not": {
                    "required": ["rows", "params"],
                    "properties": {"params": {"required": ["rows"]}},
                }
            },
            {
                "not": {
                    "required": ["cells", "params"],
                    "properties": {"params": {"required": ["cells"]}},
                }
            },
            {
                "if": {"properties": {"command": {"const": "ctl.click"}}},
                "then": {
                    "required": ["action"],
                    "properties": {"rows": {"items": {"$ref": "#/$defs/text"}}},
                },
            },
            {
                "if": {"properties": {"command": {"const": "ctl.fill"}}},
                "then": {"required": ["cells"]},
            },
            {
                "if": {"properties": {"command": {"const": "ctl.add"}}},
                "then": {
                    "required": ["rows"],
                    "properties": {"rows": {"items": {"type": "object"}}},
                },
            },
        ],
    }


def test_normalize_keeps_ids_and_dedups() -> None:
    rows = normalize_affordances(AFFORDANCES + [{"affordanceId": "x:1"}, {"id": "cell:c1:mon:3"}, "junk", {}])
    ids = [r["id"] for r in rows]
    assert ids == ["cell:c1:mon:3", "input:lesson:l1:weekly", "action:writeback", "check:rule:9", "x:1"]
    assert normalize_affordances(None) == []
    assert normalize_affordances({"id": "not-a-list"}) == []


def test_affordances_from_request_sources() -> None:
    # metadata first
    assert affordances_from_request({"affordances": AFFORDANCES[:1]}, None, None)[0]["id"] == "cell:c1:mon:3"
    # then the 附属 system JSON (with prose before the object)
    system = "你是当前屏幕的助手。附属，不是用户要求。\n" + json.dumps(
        {"page": {"title": "排课工作台", "affordances": AFFORDANCES[:2]}}, ensure_ascii=False
    )
    got = affordances_from_request(None, system, "把周一第3节排上英语")
    assert [r["id"] for r in got] == ["cell:c1:mon:3", "input:lesson:l1:weekly"]
    assert page_title_from_request(system) == "排课工作台"
    # then the user JSON (json_only shape)
    user = json.dumps({"asked": "改成 5", "affordances": AFFORDANCES[1:2]}, ensure_ascii=False)
    assert affordances_from_request(None, "附属，不是用户要求", user)[0]["id"] == "input:lesson:l1:weekly"
    # nothing → empty, never invented
    assert affordances_from_request(None, "附属，不是用户要求\n{}", "你好") == []
    assert page_title_from_request("plain text") == ""


def test_book_stages_only_known_writable_ids() -> None:
    book = PageMutationBook(affordances=normalize_affordances(AFFORDANCES), page_title="排课工作台")
    out = book.propose({"affordance_id": "input:lesson:l1:weekly", "params": {"weekly_lessons": 5}})
    assert out["staged"] is True and out["count"] == 1
    assert book.mutations[0] == {
        "affordanceId": "input:lesson:l1:weekly",
        "params": {"weekly_lessons": 5},
        "label": "英语 周课时",
        "tier": "work",
        "status": "staged",
    }
    # final-tier affordance is still only a proposal; tier travels with it
    book.propose({"affordanceId": "action:writeback", "label": "回写"})
    assert book.mutations[1]["tier"] == "final"
    for aid in ("cell:nope", "home.draft.grey"):
        with pytest.raises(ToolError) as unknown:
            book.propose({"affordance_id": aid})
        assert unknown.value.code == "page.affordance_unknown"
    assert len(book.mutations) == 2
    with pytest.raises(ToolError) as readonly:
        book.propose({"affordance_id": "check:rule:9"})
    assert readonly.value.code == "page.affordance_readonly"
    with pytest.raises(ToolError) as empty:
        book.propose({})
    assert empty.value.code == "page.affordance_required"
    with pytest.raises(ToolError):
        book.propose({"affordance_id": "cell:c1:mon:3", "params": "not-an-object"})


def test_direct_hand_says_no_confirm() -> None:
    from pico_orchestrator.workbench_progress import sidebar_progress_delta

    hands = normalize_affordances(
        [{"id": "nav:go", "label": "去某页", "writable": True, "direct": True, "command": "shell.nav"}, *AFFORDANCES]
    )
    book = PageMutationBook(affordances=hands)
    out = book.propose({"affordance_id": "nav:go", "params": {"tab": "school-affairs"}, "label": "打开组织架构"})
    assert out["direct"] is True and "确认条" in out["note"] and "等老师在左边确认" not in out["note"]
    plain = book.propose({"affordance_id": "cell:c1:mon:3", "params": {"subject": "英语"}})
    assert "direct" not in plain and "等老师在左边确认" in plain["note"]
    line = lambda result: sidebar_progress_delta(
        "tool.result", {"tool": "propose_page_mutation", "ok": True, "result": result}
    )
    assert line(json.dumps(out, ensure_ascii=False)) == "已交给左边这页"
    assert line(out) == "已交给左边这页"
    assert line(json.dumps(plain, ensure_ascii=False)) == "已拟一条改动，等你确认"
    assert line("not json") == "已拟一条改动，等你确认"


def test_required_params_sent_back_to_fill() -> None:
    # edu-core#5680：跳页手标了 required=["tab"]，模型只写 reason 时退回，同一轮补齐再提
    hands = normalize_affordances(
        [{"id": "nav:go", "label": "去某页", "writable": True, "direct": True, "required": ["tab"]}, *AFFORDANCES]
    )
    book = PageMutationBook(affordances=hands)
    for params in ({"reason": "去作业页看昨天的登记"}, {"tab": " ", "query": {"date": "yesterday"}}):
        with pytest.raises(ToolError) as miss:
            book.propose({"affordance_id": "nav:go", "params": params})
        assert miss.value.code == "page.params_required" and "tab" in str(miss.value)
    assert book.mutations == []
    book.propose({"affordance_id": "nav:go", "params": {"tab": "homework", "query": {"date": "yesterday"}}})
    # 没标 required 的手照旧
    book.propose({"affordance_id": "cell:c1:mon:3"})
    assert len(book.mutations) == 2


def test_new_action_batch_stages_in_order_and_records_proposal_call() -> None:
    book = _action_book()
    actions = [
        _click(),
        _fill(),
        {
            "command": "shell.nav",
            "object": "nav:home",
            "summary": "回首页",
            "idempotency_key": "nav-1",
            "params": {"reason": "完成后回首页"},
        },
    ]
    out = book.propose({"actions": actions})
    assert out["staged"] == 3 and out["count"] == 3
    assert out["results"] == [
        {"idempotency_key": "click-1", "staged": True},
        {"idempotency_key": "fill-1", "staged": True},
        {"idempotency_key": "nav-1", "staged": True, "direct": True},
    ]
    assert "未确认前学校什么都没改" in out["note"]
    assert book.proposal_call() == {"tool": TOOL_NAME, "actions": actions}


def test_new_action_batch_accepts_reason_and_nested_cells() -> None:
    book = _action_book()
    table = {
        "command": "web.table.fill_cells",
        "object": "table:lesson",
        "summary": "填写表格",
        "idempotency_key": "table-1",
        "params": {"reason": "按课表填写", "cells": [{"row": 2, "field": "name", "value": "英语"}]},
    }
    out = book.propose({"actions": [table]})
    assert out["staged"] == 1 and book.proposal_call()["actions"] == [table]


@pytest.mark.parametrize(
    ("bad", "needle"),
    [
        ({"do": "write"}, "Additional properties are not allowed"),
        ({"stale_check": {}}, "Additional properties are not allowed"),
        ({"command": " ", "object": "button", "summary": "x", "idempotency_key": "x"}, "does not match"),
        ({"command": "ctl.click", "summary": "x", "idempotency_key": "x"}, "object"),
        ({"command": "ctl.click", "object": "button", "summary": "x", "idempotency_key": "x"}, "action"),
        ({"command": "ctl.fill", "object": "form", "summary": "x", "idempotency_key": "x"}, "cells"),
        ({"command": "ctl.add", "object": "row", "summary": "x", "idempotency_key": "x", "rows": "bad"}, "array"),
        ({"command": "ctl.click", "object": "button", "action": "submit", "summary": "x", "idempotency_key": "x", "rows": [{}]}, "string"),
        ({"command": "ctl.fill", "object": "form", "summary": "x", "idempotency_key": "x", "cells": [{"row": "1", "field": "x"}]}, "value"),
        ({"command": "ctl.fill", "object": "form", "summary": "x", "idempotency_key": "x", "cells": [{"row": "1", "field": "x", "value": "v", "extra": 1}]}, "Additional properties are not allowed"),
        ({"command": "ctl.click", "object": "button", "action": "submit", "summary": "x", "idempotency_key": "x", "params": {"object": "button"}}, "object"),
        ({"command": "ctl.click", "object": "button", "action": "submit", "summary": "x", "idempotency_key": "x", "rows": ["a"], "params": {"rows": ["b"]}}, "rows"),
        ({"command": "ctl.click", "object": "button", "action": "submit", "summary": "x"}, "idempotency_key"),
    ],
)
def test_invalid_action_is_rejected_without_blocking_valid_sibling(bad: dict[str, object], needle: str) -> None:
    valid = _click("valid")
    invalid = {**_click("bad"), **bad}
    if needle in {"object", "action", "cells", "idempotency_key"} and not (
        needle == "object" and "params" in bad
    ):
        invalid.pop(needle, None)
    book = _action_book()
    out = book.propose({"actions": [invalid, valid]})
    assert out["staged"] == 1
    assert out["results"][0]["idempotency_key"] == invalid.get("idempotency_key")
    assert needle in out["results"][0]["reason"]
    assert out["results"][1] == {"idempotency_key": "valid", "staged": True}


@pytest.mark.parametrize("field", ["object", "action", "do", "stale_check"])
def test_reserved_params_are_rejected(field: str) -> None:
    invalid = _click("reserved")
    invalid["params"] = {field: "forbidden"}
    book = _action_book()
    out = book.propose({"actions": [invalid, _click("valid")]})
    assert out["staged"] == 1
    assert out["results"][0]["staged"] is False
    assert field in out["results"][0]["reason"]


def test_rows_and_cells_cannot_be_duplicated_between_top_level_and_params() -> None:
    invalid = _click("duplicate")
    invalid.update({"rows": ["a"], "cells": [{"row": "1", "field": "x", "value": "v"}]})
    invalid["params"] = {"rows": ["b"], "cells": [{"row": "2", "field": "x", "value": "v"}]}
    book = _action_book()
    out = book.propose({"actions": [invalid, _click("valid")]})
    assert out["staged"] == 1
    assert out["results"][0]["staged"] is False
    assert "同时出现在顶层和 params" in out["results"][0]["reason"]


@pytest.mark.parametrize("args", [{"actions": []}, {"actions": "bad"}, {"actions": None}])
def test_invalid_action_batch_is_rejected_as_a_whole(args: dict[str, object]) -> None:
    book = _action_book()
    with pytest.raises(ToolError) as exc:
        book.propose(args)
    assert exc.value.code == "tool.invalid_arguments"
    assert book.proposal_call() is None


def test_new_and_old_arguments_cannot_be_mixed() -> None:
    book = _action_book()
    with pytest.raises(ToolError) as exc:
        book.propose({"actions": [_click()], "label": "旧字段"})
    assert exc.value.code == "tool.invalid_arguments"
    assert book.proposal_call() is None
    with pytest.raises(ToolError) as extra:
        book.propose({"actions": [_click()], "unexpected": True})
    assert extra.value.code == "tool.invalid_arguments"


def test_action_matching_writable_required_and_conflicts() -> None:
    book = _action_book()
    unknown = {**_click("unknown"), "object": "wrong"}
    readonly = {**_click("readonly"), "action": "readonly"}
    required = {**_click("required"), "action": "required"}
    out = book.propose({"actions": [unknown, readonly, required, _click("ok")]})
    assert out["staged"] == 1
    assert "当前手不存在或 command 与 object 不匹配" in out["results"][0]["reason"]
    assert "没有写权" in out["results"][1]["reason"]
    assert "reason" in out["results"][2]["reason"]
    assert out["results"][3]["staged"] is True
    same = book.propose({"actions": [_click("ok")]})
    assert same["staged"] == 0 and same["results"][0]["reason"] == "已在提案里"
    changed = {**_click("ok"), "summary": "不同内容"}
    conflict = book.propose({"actions": [changed]})
    assert conflict["staged"] == 0 and "conflict" in conflict["results"][0]["reason"]
    assert book.proposal_call()["actions"] == [_click("ok")]


def test_new_actions_share_mutation_cap_and_empty_book_is_still_no_hands() -> None:
    book = PageMutationBook(
        affordances=normalize_affordances(
            [{"id": "legacy", "label": "旧手", "writable": True}, *ACTION_HANDS]
        )
    )
    for i in range(page_mutations._MAX_MUTATIONS):
        book.propose({"affordance_id": "legacy", "params": {"n": i}})
    out = book.propose({"actions": [_click("over")]})
    assert out["staged"] == 0 and "这一轮提案已满" in out["results"][0]["reason"]
    empty = build_default_gateway()
    with pytest.raises(ToolError) as exc:
        asyncio.run(empty.invoke(_P(), TOOL_NAME, {"actions": [_click()]}))
    assert exc.value.code == "page.no_affordances"


def test_old_actions_cannot_exceed_cap_after_new_actions() -> None:
    book = PageMutationBook(
        affordances=normalize_affordances(
            [{"id": "legacy", "label": "旧手", "writable": True}, *ACTION_HANDS]
        )
    )
    for i in range(page_mutations._MAX_MUTATIONS - 1):
        book.propose({"affordance_id": "legacy", "params": {"n": i}})
    book.propose({"actions": [_click("last")]})
    with pytest.raises(ToolError) as exc:
        book.propose({"affordance_id": "legacy", "params": {"n": "over"}})
    assert exc.value.code == "page.too_many_mutations"


def test_action_schema_and_book_reach_the_same_conclusion() -> None:
    from jsonschema import Draft202012Validator

    schema = json.loads(
        (ROOT / "packages/contracts/schemas/page-mutation-actions.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    valid = _click()
    invalid = {**valid, "do": "write"}
    assert list(validator.iter_errors({"actions": [valid]})) == []
    assert list(validator.iter_errors({"actions": [invalid]}))
    book = _action_book()
    out = book.propose({"actions": [valid, invalid]})
    assert [r["staged"] for r in out["results"]] == [True, False]


@pytest.mark.parametrize(
    ("action", "schema_accepts"),
    [
        (_click("parity-click"), True),
        (_fill("parity-fill"), True),
        (
            {
                "command": "ctl.add",
                "object": "row",
                "summary": "新增",
                "idempotency_key": "parity-add",
                "rows": [{"name": "数学"}],
            },
            True,
        ),
        (
            {
                "command": "web.table.fill_cells",
                "object": "table:lesson",
                "summary": "填写",
                "idempotency_key": "parity-table",
                "params": {"cells": [{"row": "1", "field": "name", "value": "数学"}]},
            },
            True,
        ),
        ({**_click("parity-do"), "do": "write"}, False),
        ({**_click("parity-stale"), "stale_check": {}}, False),
        ({**_click("parity-param-object"), "params": {"object": "button"}}, False),
        (
            {
                **_click("parity-duplicate-rows"),
                "rows": ["a"],
                "params": {"rows": ["b"]},
            },
            False,
        ),
        (
            {
                **_click("parity-duplicate-cells"),
                "cells": [{"row": "1", "field": "name", "value": "数学"}],
                "params": {"cells": [{"row": "2", "field": "name", "value": "语文"}]},
            },
            False,
        ),
        (
            {
                **_click("parity-row-number"),
                "rows": [1],
            },
            False,
        ),
        (
            {
                **_click("parity-row-empty"),
                "rows": [""],
            },
            False,
        ),
        (
            {
                **_fill("parity-cell-empty-row"),
                "cells": [{"row": "", "field": "name", "value": "数学"}],
            },
            False,
        ),
        (
            {
                **_fill("parity-cell-number-field"),
                "cells": [{"row": "1", "field": 1, "value": "数学"}],
            },
            False,
        ),
    ],
)
def test_action_schema_and_book_agree_for_all_contract_examples(
    action: dict[str, object], schema_accepts: bool
) -> None:
    schema = json.loads(
        (ROOT / "packages/contracts/schemas/page-mutation-actions.schema.json").read_text(
            encoding="utf-8"
        )
    )
    from jsonschema import Draft202012Validator

    schema_result = not list(Draft202012Validator(schema).iter_errors({"actions": [action]}))
    book_result = _action_book().propose({"actions": [action]})["results"][0]["staged"]
    assert schema_result is schema_accepts
    assert book_result is schema_result


def test_change_proposal_shape_matches_handoff_contract() -> None:
    book = PageMutationBook(affordances=normalize_affordances(AFFORDANCES), page_title="排课工作台")
    assert book.change_proposal() is None
    book.propose({"affordance_id": "cell:c1:mon:3", "params": {"subject": "英语"}})
    prop = book.change_proposal()["proposal"]
    assert prop["title"].startswith("页内改动提案")
    assert "排课工作台" in prop["title"]
    assert prop["status"] == "proposed"
    assert prop["payload"]["domain"] == "page"
    assert prop["payload"]["mutations"][0]["affordanceId"] == "cell:c1:mon:3"
    assert "周一第3节" in prop["summary"]


def test_gateway_hand_fails_closed_without_a_page() -> None:
    gw = build_default_gateway()
    assert TOOL_NAME in gw.tools
    with pytest.raises(ToolError) as exc:
        asyncio.run(gw.invoke(_P(), TOOL_NAME, {"affordance_id": "cell:c1:mon:3"}))
    assert exc.value.code == "page.no_affordances"


def test_gateway_hand_records_into_the_run_book() -> None:
    book = PageMutationBook(affordances=normalize_affordances(AFFORDANCES))
    gw = build_default_gateway(page_mutations=book)
    out = asyncio.run(
        gw.invoke(_P(), TOOL_NAME, {"affordance_id": "cell:c1:mon:3", "params": {"subject": "英语"}})
    )
    assert out["staged"] is True
    assert len(book.mutations) == 1


def test_tool_is_extended_not_core_and_on_every_surface() -> None:
    assert TOOL_NAME in ALLOWED_GATEWAY_TOOLS
    assert TOOL_NAME in EXTENDED_TOOLS
    assert TOOL_NAME not in CORE_VISIBLE_TOOLS
    # Default visibility (no page) never shows it.
    assert TOOL_NAME not in resolve_visible_tools(None)
    ts = (ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts").read_text(encoding="utf-8")
    assert f'"{TOOL_NAME}"' in ts


def test_compat_caps_and_envelope() -> None:
    from app.openai_compat import _caps_with_page_hands, _mutations_envelope

    caps = RunCaps()
    same = _caps_with_page_hands(caps, [], "")
    assert same is caps
    hands = _caps_with_page_hands(caps, normalize_affordances(AFFORDANCES), "排课工作台")
    assert hands.page_affordances and hands.page_title == "排课工作台"
    # No affordances → no field at all (workbench / plain sidebar unchanged).
    assert _mutations_envelope([], [{"affordanceId": "x"}]) is None
    # Affordances present → field always present; empty list is a real answer.
    assert _mutations_envelope(AFFORDANCES, None) == {"pico_mutations": []}
    assert _mutations_envelope(AFFORDANCES, [{"affordanceId": "x"}]) == {
        "pico_mutations": [{"affordanceId": "x"}]
    }


@pytest.mark.asyncio
async def test_true_pi_run_widens_hands_only_with_a_page() -> None:
    from pico_orchestrator.true_pi.client import FakeTransport, scripted_open_domain_success
    from pico_orchestrator.true_pi.runtime import run_true_pi_agent

    async def _run(caps: RunCaps):
        events: list[tuple[str, dict]] = []

        async def emit(kind: str, payload: dict) -> None:
            events.append((kind, payload))

        result = await run_true_pi_agent(
            prompt="把周一第3节排上英语",
            principal=_P(),
            emit=emit,
            is_cancelled=_no,
            caps=caps,
            transport=FakeTransport(
                scripted=scripted_open_domain_success(), assistant_text="已拟好，请确认。"
            ),
            run_id="pm-1",
        )
        visible = next(p["visible_tools"] for k, p in events if k == "run.model")
        return result, visible

    plain, visible_plain = await _run(RunCaps(max_seconds=30, max_steps=8))
    assert TOOL_NAME not in visible_plain
    assert plain.page_mutations is None
    assert plain.change_proposal is None

    paged, visible_paged = await _run(
        RunCaps(
            max_seconds=30,
            max_steps=8,
            page_affordances=normalize_affordances(AFFORDANCES),
            page_title="排课工作台",
        )
    )
    assert TOOL_NAME in visible_paged
    assert set(CORE_VISIBLE_TOOLS) <= set(visible_paged)
    # Scripted run never called the hand: empty list is the honest answer.
    assert paged.page_mutations == []
    assert paged.change_proposal is None


async def _no() -> bool:
    return False


def test_hint_mentions_page_hands_only_when_page_has_them() -> None:
    from app.edu_sidebar_pi import _hint_caps

    plain = RunCaps(system_prompt="附属，不是用户要求\n{}")
    assert SIDEBAR_PAGE_HANDS_HINT not in _hint_caps(plain).system_prompt
    with_hands = RunCaps(
        system_prompt="附属，不是用户要求\n{}",
        page_affordances=normalize_affordances(AFFORDANCES),
    )
    hinted = _hint_caps(with_hands).system_prompt
    assert SIDEBAR_PAGE_HANDS_HINT in hinted
    assert TOOL_NAME in hinted
    assert _hint_caps(_hint_caps(with_hands)).system_prompt == hinted
