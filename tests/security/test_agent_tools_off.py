"""S2/D1 safety: Shell/File/Web/MCP off in pinned agent config."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "services/orchestrator/agents/pico.yaml"
KIMI_RUNTIME_AGENT = ROOT / "services/orchestrator/agents/pico-kimi-runtime.yaml"
KIMI_PACKAGED_AGENT = (
    ROOT / "services/orchestrator/pico_orchestrator/agent_assets/pico-kimi-runtime.yaml"
)


def test_agent_file_exists() -> None:
    assert AGENT.is_file(), f"missing {AGENT}"


def test_dangerous_tools_off() -> None:
    import sys

    sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
    from pico_orchestrator.safety import (
        DANGEROUS_TOOL_PATHS,
        assert_dangerous_tools_off,
        load_pico_agent_tools,
    )

    tools = load_pico_agent_tools(AGENT)
    for d in DANGEROUS_TOOL_PATHS:
        assert d not in tools
    proof = assert_dangerous_tools_off(AGENT)
    assert proof["dangerous_off"] is True
    assert proof["mcp_configured"] is False
    assert proof["violations"] == []


def test_agent_yaml_has_no_shell_file_web_literals() -> None:
    text = AGENT.read_text(encoding="utf-8")
    # tools: [] section must not list host capabilities as enabled entries
    # (exclude_tools listing them is OK and expected)
    import yaml

    data = yaml.safe_load(text)
    tools = data["agent"].get("tools") or []
    joined = "\n".join(tools)
    assert "shell:Shell" not in joined
    assert "tools.file:" not in joined
    assert "tools.web:" not in joined


def test_flagged_kimi_agent_exposes_only_gateway_wrappers() -> None:
    import sys

    import pytest

    pytest.importorskip("kimi_cli")
    sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
    from kimi_cli.agentspec import load_agent_spec
    from pico_orchestrator.safety import DANGEROUS_TOOL_PATHS, assert_dangerous_tools_off

    spec = load_agent_spec(KIMI_RUNTIME_AGENT)
    assert spec.tools
    assert all(path.startswith("pico_orchestrator.kimi_tools:") for path in spec.tools)
    assert DANGEROUS_TOOL_PATHS.issubset(set(spec.exclude_tools))
    assert spec.subagents == {}
    system_template = spec.system_prompt_path.read_text(encoding="utf-8")
    assert "${ROLE_ADDITIONAL}" in system_template
    assert "{{ROLE_ADDITIONAL}}" not in system_template
    proof = assert_dangerous_tools_off(KIMI_RUNTIME_AGENT)
    assert proof["dangerous_off"] is True
    assert proof["mcp_configured"] is False


def test_kimi_agent_copies_match_without_unregistered_office_tools() -> None:
    # system_prompt_path is relative to each yaml, so that one line must differ;
    # pin both values and require everything else to be byte-identical.
    bodies = []
    for path, prompt in (
        (KIMI_RUNTIME_AGENT, "../pico_orchestrator/agent_assets/system.md"),
        (KIMI_PACKAGED_AGENT, "./system.md"),
    ):
        text = path.read_text(encoding="utf-8")
        line = f"  system_prompt_path: {prompt}\n"
        assert text.count(line) == 1, path
        assert (path.parent / prompt).is_file()
        # Split names: the retired classes must stay grep-clean across the repo.
        for retired in ("Docx", "Pptx"):
            assert f"Generate{retired}Document" not in text, path
        bodies.append(text.replace(line, ""))
    assert bodies[0] == bodies[1]


def test_kimi_agent_tools_are_registered_in_default_gateway(monkeypatch) -> None:
    import importlib
    import importlib.util
    import sys
    from types import ModuleType

    import yaml
    from pico_orchestrator.tools_builtin import build_default_gateway

    module_name = "pico_orchestrator.kimi_tools"
    if importlib.util.find_spec("kimi_agent_sdk") is None:
        # Optional extra: stand in for the base classes so this check never skips.
        class CallableTool2:
            def __class_getitem__(cls, _item):
                return cls

        sdk = ModuleType("kimi_agent_sdk")
        sdk.CallableTool2 = CallableTool2
        sdk.ToolOk = sdk.ToolReturnValue = sdk.ToolError = object
        monkeypatch.setitem(sys.modules, "kimi_agent_sdk", sdk)
        # Registers cleanup, so the stub-backed module does not leak to other tests.
        monkeypatch.setitem(sys.modules, module_name, sdk)
        del sys.modules[module_name]

    data = yaml.safe_load(KIMI_RUNTIME_AGENT.read_text(encoding="utf-8"))
    tools = data["agent"]["tools"]
    assert tools
    module = importlib.import_module(module_name)
    registered = build_default_gateway(None).tools
    for path in tools:
        prefix, _, class_name = path.partition(":")
        assert prefix == module_name, path
        name = getattr(module, class_name).name
        assert name in registered, f"{path} -> {name} is not registered"
