"""T-PICO-WIRE (Pico half · #975): left-page proposals from the edu sidebar.

The page reports affordances; the model may stage mutations against those ids
only; Pico records them in its ledger shape and hands the envelope back.
Nothing here executes a school command.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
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


def test_new_action_matches_flattened_hand_shape() -> None:
    flat_hand = {
        **ACTION_HANDS[0],
        "command": "ctl.click",
        "params": {"object": "button", "action": "submit"},
    }
    book = PageMutationBook(affordances=normalize_affordances([flat_hand]))
    out = book.propose({"actions": [_click()]})
    assert out["staged"] == 1
    assert book.proposal_call() == {"tool": TOOL_NAME, "actions": [_click()]}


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
    return {"description": json.loads(args[2]), "parameters": _ts_schema(args[3])}


def _ts_schema(expr: str) -> dict[str, object]:
    """JSON Schema of one ``Type.X(...)`` expression, for the kinds this tool uses."""
    kind = re.match(r"Type\.(String|Unknown|Array|Object)\(", expr)
    assert kind, f"unexpected parameter definition: {expr}"
    inner = _call_args(expr, kind.end())[0]
    if kind[1] == "Unknown":
        return {}
    if kind[1] == "String":
        return {"type": "string"}
    if kind[1] == "Array":
        return {"type": "array", "items": _ts_schema(inner)}
    properties = {}
    required = []
    # Reuse the first-turn gate's splitter for the object fields and Optional call too.
    for field in _call_args(inner, 1):
        if not field:
            continue
        name, value = (part.strip() for part in field.split(":", 1))
        optional = value.startswith("Type.Optional(")
        if optional:
            value = _call_args(value, len("Type.Optional("))[0]
        else:
            required.append(name)
        properties[name] = _ts_schema(value)
    schema: dict[str, object] = {"type": "object"}
    if properties:
        schema["properties"] = properties
    if required:
        schema["required"] = required
    return schema


@pytest.mark.parametrize("part", ["description", "parameters"])
def test_page_mutation_tool_definitions_align(part: str) -> None:
    (schema,) = openai_tool_schemas(allowed_tools=[TOOL_NAME])
    assert _ts_page_tool_definition()[part] == schema["function"][part]


def test_page_mutation_openai_schema_uses_page_parameters() -> None:
    (schema,) = openai_tool_schemas(allowed_tools=[TOOL_NAME])
    function = schema["function"]
    assert function["parameters"] is page_mutations.TOOL_PARAMETERS
    assert function["description"] == TOOL_DESCRIPTION
    assert "Only ids from this page's affordances are accepted" in TOOL_DESCRIPTION


def test_page_mutation_model_definition_takes_both_forms() -> None:
    contract = json.loads(page_mutations._ACTIONS_SCHEMA_PATH.read_text(encoding="utf-8"))
    action = contract["$defs"]["action"]
    for parameters in (TOOL_PARAMETERS, _ts_page_tool_definition()["parameters"]):
        assert "required" not in parameters
        properties = parameters["properties"]
        assert set(properties) == {"actions", "affordance_id", "params", "label"}
        assert properties["affordance_id"] == {"type": "string"}
        items = properties["actions"]["items"]
        assert set(items["properties"]) == set(action["properties"])
        assert items["required"] == action["required"]
        # What the contract accepts must get past Pi's own argument check.
        validator = Draft202012Validator(parameters)
        for args in (
            {"actions": [_click(), _fill(), _nav(), _add(), _table()]},
            {"affordance_id": "nav:go", "params": {"tab": "home"}, "label": "首页"},
        ):
            assert validator.is_valid(args)
        assert not validator.is_valid({"actions": [_without(_click(), "command")]})
    assert (
        "Only ids from this page's affordances are accepted. Hands marked receipt run on the page "
        "now: only done: true in the result means changed. The rest wait for the teacher to confirm "
        "in the school shell; nothing is written for them by this call."
    ) in TOOL_DESCRIPTION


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
    assert out["direct"] is True and "确认条" in out["note"] and "等老师" not in out["note"]
    plain = book.propose({"affordance_id": "cell:c1:mon:3", "params": {"subject": "英语"}})
    assert "direct" not in plain and "等老师点侧栏对话下方的「确认执行」" in plain["note"]
    line = lambda result: sidebar_progress_delta(
        "tool.result", {"tool": "propose_page_mutation", "ok": True, "result": result}
    )
    assert line(json.dumps(out, ensure_ascii=False)) == "已交给左边这页"
    assert line(out) == "已交给左边这页"
    assert line(json.dumps(plain, ensure_ascii=False)) == "已拟一条改动，等你确认"
    assert line("not json") == "已拟一条改动，等你确认"


def test_batch_progress_line_says_direct_only_when_nothing_waits() -> None:
    from pico_orchestrator.workbench_progress import sidebar_progress_delta

    nav_go = {"id": "nav:go", "label": "去某页", "direct": True, "command": "shell.nav"}
    jump = {**_nav(), "object": "nav:go", "params": {"tab": "school-affairs"}}
    for actions, staged, line in (
        ([jump], 1, "已交给左边这页"),
        ([jump, {"bad": True}], 1, "已交给左边这页"),
        ([jump, _click()], 2, "已拟一条改动，等你确认"),
        # edu-core#12009: a refused item is not waiting for anyone
        ([{**jump, "object": "nav:gone"}], 0, "这次没有拟出新改动"),
    ):
        out = PageMutationBook(normalize_affordances([nav_go, *ACTION_HANDS])).propose({"actions": actions})
        assert out["staged"] == staged
        for result in (out, json.dumps(out, ensure_ascii=False)):
            payload = {"tool": TOOL_NAME, "ok": True, "result": result}
            assert sidebar_progress_delta("tool.result", payload) == line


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


def test_services_only_image_imports_without_contracts(tmp_path: Path) -> None:
    # sandbox_worker/Dockerfile copies services, without packages/contracts.
    for directory in ("orchestrator/pico_orchestrator", "sandbox_worker"):
        shutil.copytree(ROOT / "services" / directory, tmp_path / "services" / directory)
    script = """
import sys
sys.path[:0] = ["services", "services/orchestrator"]
import sandbox_worker.app
from pico_orchestrator.office import pptx_helpers
from pico_orchestrator.page_mutations import PageMutationBook

PageMutationBook([{"id": "legacy"}]).propose({"affordance_id": "legacy"})
"""
    subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, check=True)


def _nav() -> dict[str, object]:
    return {
        "command": "shell.nav",
        "object": "nav:home",
        "summary": "回首页",
        "idempotency_key": "nav-1",
        "params": {"reason": "完成后回首页"},
    }


def test_new_action_batch_stages_in_order_and_records_proposal_call() -> None:
    book = _action_book()
    actions = [_click(), _fill(), _nav()]
    out = book.propose({"actions": actions})
    assert out["staged"] == 3 and out["count"] == 3
    assert out["results"] == [
        {"idempotency_key": "click-1", "staged": True},
        {"idempotency_key": "fill-1", "staged": True},
        {"idempotency_key": "nav-1", "staged": True, "direct": True},
    ]
    assert "2 项等老师点侧栏对话下方的「确认执行」" in out["note"]
    assert "学校什么都没改" not in out["note"]
    assert "1 项" in out["note"] and "不出确认条" in out["note"]
    assert book.proposal_call() == {"tool": TOOL_NAME, "actions": actions}


def test_params_repeating_the_action_own_target_is_not_refused() -> None:
    # edu-core#12009: the model copied object, then action, into params and lost a round on each.
    book = _action_book()
    items = [{"qno": 1, "answer": "A"}]
    out = book.propose({"actions": [{**_click(), "params": {"object": "button", "action": "submit", "items": items}}]})
    assert out["staged"] == 1
    assert book.proposal_call() == {"tool": TOOL_NAME, "actions": [{**_click(), "params": {"items": items}}]}
    # 反例：和顶层写的不是同一个，仍退回
    for key in ("object", "action"):
        out = book.propose({"actions": [{**_click("other"), "params": {key: "elsewhere"}}]})
        assert out["staged"] == 0 and f"params 不得包含 {key}" in out["results"][0]["reason"]


def test_no_new_actions_note_for_rejected_or_repeated_batch() -> None:
    book = _action_book()
    rejected = book.propose({"actions": [{"bad": True}, {**_click(), "action": "readonly"}]})
    assert book.proposal_call() is None
    staged = book.propose({"actions": [_click()]})
    assert "等老师点侧栏对话下方的「确认执行」" in staged["note"] and "未确认前" in staged["note"]
    repeated = book.propose({"actions": [_click()]})
    for out in (rejected, repeated):
        assert out["staged"] == 0 and "没有新增提案" in out["note"]
        assert "确认" not in out["note"] and "已记入" not in out["note"]


@pytest.mark.parametrize("others", [[], [{"bad": True}]])
def test_direct_only_note_ignores_rejected_items_and_prior_calls(others: list) -> None:
    book = _action_book()
    book.propose({"actions": [_click()]})
    out = book.propose({"actions": [_nav(), *others]})
    assert out["staged"] == 1 and out["count"] == 2
    assert "不出确认条" in out["note"] and "等老师" not in out["note"]


def _add() -> dict[str, object]:
    return {
        "command": "ctl.add", "object": "row", "summary": "新增课程",
        "idempotency_key": "add-1", "rows": [{"name": "数学"}],
    }


def _table() -> dict[str, object]:
    return {
        "command": "web.table.fill_cells",
        "object": "table:lesson",
        "summary": "填写表格",
        "idempotency_key": "table-1",
        "params": {"reason": "按课表填写", "cells": [{"r": 2, "c": 3, "value": "英语"}]},
    }


def _without(action: dict, field: str) -> dict:
    return {k: v for k, v in action.items() if k != field}


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        (_click(), None), (_fill(), None), (_nav(), None), (_table(), None), (_add(), None),
        ({**_table(), "params": {"cells": [{"row": 2, "field": "name", "value": "英语"}]}}, None),
        ({**_click(), "rows": ["r1"]}, None),
        ({**_click(), "params": {"rows": ["r1"]}}, None),
        ({**_click(), "params": {"rows": "6"}}, None),
        ({**_click(), "params": {"rows": 6}}, None),
        ({**_click(), "params": {"rows": 6, "cols": 5}}, None),
        ({**_click(), "action": "required", "params": {"reason": "申请"}}, None),
        *[({**_click(), k: "x"}, "Additional properties are not allowed")
          for k in ("do", "stale_check", "reason", "extra")],
        *[({**_click(), "params": {k: "x"}}, f"params 不得包含 {k}")
          for k in ("object", "action", "do", "stale_check")],
        ({**_click(), "rows": ["a"], "params": {"rows": ["b"]}}, "rows 不能同时"),
        ({**_fill(), "params": {"cells": []}}, "cells 不能同时"),
        (_without(_click(), "action"), "action"),
        ({**_click(), "rows": [{}]}, "rows[0]"),
        *[({**make(), "rows": [bad]}, "rows[0]") for make in (_click, _table) for bad in (1, "")],
        (_without(_fill(), "cells"), "cells"),
        ({**_without(_fill(), "cells"), "params": {"cells": []}}, "cells"),
        ({**_fill(), "cells": [{"row": "1", "field": "x"}]}, "value"),
        ({**_fill(), "cells": [{**_fill()["cells"][0], "extra": 1}]}, "Additional properties"),
        *[({**_fill(), "cells": [*_fill()["cells"], {"row": "2", "field": "x", "value": 1, k: v}]},
           f"cells[1].{k}") for k, v in (("row", ""), ("field", 1))],
        ({**_add(), "rows": "bad"}, "array"),
        ({**_add(), "rows": ["r1"]}, "rows[0]"),
        (_without(_add(), "rows"), "rows"),
        ({**_click(), "command": " "}, "does not match"),
        *[(_without(_click(), k), k) for k in ("command", "object", "summary", "idempotency_key")],
    ],
)
def test_action_schema_and_book_agree_for_all_contract_examples(
    action: dict, reason: str | None
) -> None:
    schema = json.loads(
        (ROOT / "packages/contracts/schemas/page-mutation-actions.schema.json").read_text(
            encoding="utf-8"
        )
    )
    accepted = Draft202012Validator(schema).is_valid({"actions": [action]})
    book = _action_book()
    sibling = _click("valid")
    out = book.propose({"actions": [action, sibling]})
    first, second = out["results"]
    assert accepted is (reason is None)
    assert first["idempotency_key"] == action.get("idempotency_key")
    assert first["staged"] is accepted
    assert second == {"idempotency_key": "valid", "staged": True}
    expected = [action, sibling] if accepted else [sibling]
    assert out["staged"] == out["count"] == len(expected)
    assert book.proposal_call() == {"tool": TOOL_NAME, "actions": expected}
    if reason is not None:
        assert reason in first["reason"]
        assert "actions[0]" not in first["reason"]


@pytest.mark.parametrize("args", [{"actions": []}, {"actions": "bad"}, {"actions": None}])
def test_invalid_action_batch_is_rejected_as_a_whole(args: dict[str, object]) -> None:
    book = _action_book()
    with pytest.raises(ToolError) as exc:
        book.propose(args)
    assert exc.value.code == "tool.invalid_arguments"
    assert book.proposal_call() is None


@pytest.mark.parametrize("field", ["label", "affordance_id", "affordanceId"])
def test_new_and_old_arguments_cannot_be_mixed(field: str) -> None:
    book = _action_book()
    with pytest.raises(ToolError) as exc:
        book.propose({"actions": [_click()], field: "旧字段"})
    assert exc.value.code == "tool.invalid_arguments"
    assert book.proposal_call() is None
    with pytest.raises(ToolError) as extra:
        book.propose({"actions": [_click()], "unexpected": True})
    assert extra.value.code == "tool.invalid_arguments"


@pytest.mark.parametrize("key,value", [("enabled", False), ("quantity", 0)])
def test_required_action_params_accept_false_and_zero(key: str, value: bool | int) -> None:
    book = PageMutationBook(affordances=[{**ACTION_HANDS[0], "required": [key]}])
    valid = {**_click(), "params": {key: value}}
    actions = [
        _click("missing"),
        {**_click("null"), "params": {key: None}},
        {**_click("empty"), "params": {key: ""}},
        {**_click("blank"), "params": {key: " \t "}},
        valid,
    ]
    out = book.propose({"actions": actions})
    for result in out["results"][:-1]:
        assert result["staged"] is False and key in result["reason"]
    assert out["results"][-1]["staged"] is True
    assert out["staged"] == 1
    assert book.proposal_call()["actions"][0]["params"][key] is value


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


@pytest.mark.parametrize("number,flag", [(0, False), (1, True)])
def test_same_key_distinguishes_json_booleans_from_numbers(number: int, flag: bool) -> None:
    book = _action_book()
    original = {**_fill(), "cells": [{"row": "1", "field": "x", "value": number}]}
    same = {**_fill(), "cells": [{"value": number, "field": "x", "row": "1"}]}
    changed = {**_fill(), "cells": [{"row": "1", "field": "x", "value": flag}]}
    out = book.propose({"actions": [original, same, changed]})
    assert out["staged"] == 1 and out["results"][1]["reason"] == "已在提案里"
    assert "conflict" in out["results"][2]["reason"]
    assert "conflict" in book.propose({"actions": [changed]})["results"][0]["reason"]
    assert type(book.proposal_call()["actions"][0]["cells"][0]["value"]) is int


def test_same_key_is_local_to_each_run_and_uses_current_hands() -> None:
    one, two = _action_book(), _action_book()
    other = {**_click(), "summary": "另一人的提案"}
    assert one.propose({"actions": [_click()]})["staged"] == 1
    assert two.propose({"actions": [other]})["staged"] == 1
    assert one.proposal_call()["actions"] == [_click()]
    assert two.proposal_call()["actions"] == [other]
    for hands in ([], [{**ACTION_HANDS[0], "writable": False}]):
        book = PageMutationBook(affordances=hands)
        assert book.propose({"actions": [_click()]})["staged"] == 0
        assert book.proposal_call() is None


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
    # 旧单条：payload 不多出新键
    assert set(prop["payload"]) == {"domain", "action", "page_title", "mutations"}


def test_change_proposal_covers_batch_actions() -> None:
    book = _action_book()
    book.propose({"actions": [_click(), _fill()]})
    prop = book.change_proposal()["proposal"]
    assert prop["summary"] == "提交课程；填写课程"
    assert prop["payload"]["mutations"] == []
    assert prop["payload"]["proposal_call"] == {"tool": TOOL_NAME, "actions": [_click(), _fill()]}

    # 新旧并存：先旧后新，合计超 8 条照旧截断
    book.propose({"affordance_id": "nav:home"})
    book.propose({"actions": [_click(f"more-{i}") for i in range(6)]})
    prop = book.change_proposal()["proposal"]
    assert prop["summary"] == "；".join(
        ["首页", "提交课程", "填写课程", *["提交课程"] * 5, "…共 9 条"]
    )
    assert [m["affordanceId"] for m in prop["payload"]["mutations"]] == ["nav:home"]
    assert prop["payload"]["proposal_call"] == book.proposal_call()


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
    call = {"tool": TOOL_NAME, "actions": [_click()]}
    assert _mutations_envelope(AFFORDANCES, None, call) == {
        "pico_mutations": [],
        "pico_proposal_call": call,
    }
    assert _mutations_envelope([], None, call) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calls,count",
    [
        ([{"actions": [_click(), _fill()]}], 2),
        ([{"affordance_id": "nav:home"}, {"actions": [_click()]}], 2),
        ([{"affordance_id": "nav:home"}], 1),
    ],
    ids=["batch", "both", "legacy"],
)
async def test_true_pi_result_carries_proposal_call(monkeypatch, calls, count) -> None:
    from pico_orchestrator.true_pi.client import FakeTransport, scripted_open_domain_success
    from pico_orchestrator.true_pi.runtime import run_true_pi_agent

    book = _action_book()
    for args in calls:
        book.propose(args)
    monkeypatch.setattr(page_mutations, "PageMutationBook", lambda *_a, **_k: book)
    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="提交课程",
        principal=_P(),
        emit=emit,
        is_cancelled=_no,
        caps=RunCaps(max_seconds=30, max_steps=8, page_affordances=book.affordances),
        transport=FakeTransport(scripted=scripted_open_domain_success(), assistant_text="已拟好。"),
        run_id="pm-2",
    )
    assert result.status == "succeeded"
    assert result.proposal_call == book.proposal_call()
    assert result.page_mutations == book.mutations
    assert result.change_proposal == book.change_proposal()
    assert [p["count"] for k, p in events if k == "page.mutations"] == [count]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calls,expect_ok",
    [
        ([{"actions": [_click()]}], True),
        ([{"affordance_id": "nav:home"}], True),
        ([], False),
    ],
    ids=["batch-empty-text", "legacy-empty-text", "nothing-empty-text"],
)
async def test_true_pi_proposal_only_without_writes_or_text(
    monkeypatch, calls, expect_ok
) -> None:
    from pico_orchestrator.true_pi.client import FakeTransport
    from pico_orchestrator.true_pi.runtime import run_true_pi_agent

    book = _action_book()
    for args in calls:
        book.propose(args)
    monkeypatch.setattr(page_mutations, "PageMutationBook", lambda *_a, **_k: book)
    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    turn_content = (
        [{"type": "toolCall", "id": "p1", "name": TOOL_NAME, "arguments": calls[0]}]
        if calls
        else [{"type": "toolCall", "id": "r1", "name": "workspace_read_file", "arguments": {}}]
    )
    scripted = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        *(
            [
                {
                    "type": "tool_execution_start",
                    "toolName": TOOL_NAME,
                    "toolCallId": "p1",
                    "args": calls[0],
                },
                {
                    "type": "tool_execution_end",
                    "toolName": TOOL_NAME,
                    "toolCallId": "p1",
                    "isError": False,
                    "result": {"content": [{"type": "text", "text": '{"staged":1}'}]},
                },
            ]
            if calls
            else []
        ),
        {"type": "turn_end", "toolResults": [], "message": {"role": "assistant", "content": turn_content}},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]
    result = await run_true_pi_agent(
        prompt="提交课程",
        principal=_P(),
        emit=emit,
        is_cancelled=_no,
        caps=RunCaps(max_seconds=30, max_steps=8, page_affordances=book.affordances),
        transport=FakeTransport(scripted=scripted, assistant_text=""),
        run_id="pm-empty",
    )
    if expect_ok:
        assert result.status == "succeeded"
        assert result.final_text == ""
        assert result.proposal_call == book.proposal_call()
        assert result.page_mutations == book.mutations
        assert [p["count"] for k, p in events if k == "page.mutations"] == [1]
    else:
        assert result.status == "failed" and result.code == "pi.empty_response"
        assert result.proposal_call is None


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
    assert plain.proposal_call is None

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
    assert paged.proposal_call is None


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


def test_1882_sidebar_hint_and_direct_notes_enforce_snapshot_and_solo_undo() -> None:
    """#1882: 侧栏通用口径要求答现状前核快照、撤销单提禁混写、多方案先问；direct note 不说死已落地。"""
    assert "最新页面快照" in SIDEBAR_PAGE_HANDS_HINT and "current" in SIDEBAR_PAGE_HANDS_HINT
    assert "未生效" in SIDEBAR_PAGE_HANDS_HINT
    assert "撤销" in SIDEBAR_PAGE_HANDS_HINT and "单独提出" in SIDEBAR_PAGE_HANDS_HINT
    assert "混在同一批" in SIDEBAR_PAGE_HANDS_HINT
    assert "互斥方案" in SIDEBAR_PAGE_HANDS_HINT and "先问清楚" in SIDEBAR_PAGE_HANDS_HINT
    # #1968: 一句话改几处要一轮提完；提一条等一条，每条多问一轮模型
    assert "同一轮" in SIDEBAR_PAGE_HANDS_HINT and "别提一条等一条" in SIDEBAR_PAGE_HANDS_HINT
    for forbidden in ("card:undo", "card.tune", "答题卡", "填空"):
        assert forbidden not in SIDEBAR_PAGE_HANDS_HINT

    # 旧单条 direct 与新批量 direct 都提醒以左页实际结果和下一轮快照为准
    legacy_book = PageMutationBook(
        normalize_affordances(
            [
                {"id": "nav:1", "label": "去目标页", "writable": True, "direct": True},
                {"id": "act:1", "label": "提交", "writable": True, "direct": False},
            ]
        )
    )
    legacy_direct = legacy_book.propose({"affordance_id": "nav:1", "params": {}})
    assert legacy_direct["direct"] is True
    assert "不出确认条" in legacy_direct["note"]
    assert "下一轮快照" in legacy_direct["note"] and "左边页面实际结果" in legacy_direct["note"]
    assert "等老师" not in legacy_direct["note"]

    batch_direct = _action_book().propose({"actions": [_nav()]})
    assert "不出确认条" in batch_direct["note"]
    assert "下一轮快照" in batch_direct["note"] and "左边页面实际结果" in batch_direct["note"]
    assert "等老师" not in batch_direct["note"]

    # 反例：非 direct 手仍提示等老师确认、未确认前未改；无 affordances 提示词不受影响
    legacy_confirm = legacy_book.propose({"affordance_id": "act:1", "params": {}})
    assert "direct" not in legacy_confirm
    assert "等老师点侧栏对话下方的「确认执行」" in legacy_confirm["note"] and "学校什么都没改" in legacy_confirm["note"]

    batch_confirm = _action_book().propose({"actions": [_click()]})
    assert "等老师点侧栏对话下方的「确认执行」" in batch_confirm["note"] and "不会执行" in batch_confirm["note"]
    assert "下一轮快照" not in batch_confirm["note"]

    from pico_orchestrator.page_mutations import SIDEBAR_NO_HANDS_HINT

    assert "没有报能力表" in SIDEBAR_NO_HANDS_HINT and "没有确认条" in SIDEBAR_NO_HANDS_HINT
