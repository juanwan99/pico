"""Allowlist tool gateway — only registered tools may execute."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


def retired_tool_message(name: str) -> str | None:
    if name == "generate_image":
        return "这里画不了照片、插画，可以做结构图、统计图、网页图形。"
    return None


class ToolError(Exception):
    # Password boxes the browser filled before it failed: ref only, never the value.
    password_refs: tuple[str, ...] = ()

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Principal(Protocol):
    school_id: str
    membership_id: str
    scopes: list[str]


class ArtifactStore(Protocol):
    """Membership-scoped Artifact ledger used by workspace tools.

    ``content`` may be ``str`` (UTF-8 text) or ``bytes`` (binary-safe path).
    Binary is stored via base64 encoding; download restores exact bytes.
    """

    async def write(
        self,
        principal: Principal,
        *,
        title: str,
        content: str | bytes,
        kind: str,
    ) -> dict[str, Any]: ...

    async def read(
        self,
        principal: Principal,
        *,
        artifact_id: str | None,
        title: str | None,
    ) -> dict[str, Any] | None: ...

    async def list(
        self,
        principal: Principal,
        *,
        limit: int,
    ) -> list[dict[str, Any]]: ...


ToolHandler = Callable[[Principal, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class ToolSpec:
    name: str
    description: str
    handler: ToolHandler
    school_scoped: bool = True


@dataclass
class AllowlistGateway:
    """Server-side intercept: only allowlisted tools run."""

    tools: dict[str, ToolSpec] = field(default_factory=dict)

    def register(self, spec: ToolSpec) -> None:
        self.tools[spec.name] = spec

    def list_tools(self) -> list[dict[str, str]]:
        return [
            {"name": t.name, "description": t.description} for t in self.tools.values()
        ]

    def restricted_to(self, names: list[str] | tuple[str, ...] | None) -> AllowlistGateway:
        if names is None:
            return self
        allowed = set(names)
        return AllowlistGateway(
            tools={name: spec for name, spec in self.tools.items() if name in allowed}
        )

    async def invoke(
        self,
        principal: Principal,
        name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        spec = self.tools.get(name)
        if spec is None:
            message = retired_tool_message(name) or f"Tool not allowlisted: {name}"
            raise ToolError("tool.not_allowlisted", message)
        from pico_orchestrator.features import (
            FEATURE_OFF_MESSAGE,
            feature_enabled,
            feature_for_tool,
        )

        feature = feature_for_tool(name)
        if feature and not feature_enabled(principal, feature):
            # Teacher switched it off in edu (JWT feat:* allowlist, #1042).
            raise ToolError("feature.off", FEATURE_OFF_MESSAGE.get(feature, "该功能未开启。"))
        if spec.school_scoped:
            target = arguments.get("school_id")
            if target is not None and str(target) != principal.school_id:
                # No raw school IDs in user-visible tool errors (stage #265 T11).
                raise ToolError(
                    "tenant.cross_school",
                    "跨校访问已被拒绝（租户隔离）。",
                )
            # Default school_id from token when omitted
            arguments = {**arguments, "school_id": principal.school_id}
        result = await spec.handler(principal, arguments)
        from pico_orchestrator.redact import redact_tenant_payload

        return redact_tenant_payload(
            result,
            school_id=principal.school_id,
            membership_id=principal.membership_id,
        )
