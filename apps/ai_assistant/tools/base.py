"""Tool definition, registry and the guarded execution path."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from apps.ai_assistant import rbac
from apps.ai_assistant.redaction import Redactor, configured_secrets

logger = logging.getLogger(__name__)

MAX_RESULT_CHARS = 6000


@dataclass
class ToolContext:
    """Server-derived facts. Never populated from model output or request body."""
    user: Any
    tenant_name: str = ""
    schema_name: str = ""
    currency: str = "KES"


@dataclass
class Tool:
    name: str
    label: str
    description: str
    parameters: dict
    rbac_path: str
    handler: Callable[[ToolContext, dict], dict]
    output_allowlist: frozenset
    rbac_action: str = "view"
    mode: str = "read"
    row_limit: int = 10

    def declaration(self) -> dict:
        decl = {"name": self.name, "description": self.description}
        if self.parameters and self.parameters.get("properties"):
            decl["parameters"] = self.parameters
        return decl


@dataclass
class ToolResult:
    tool: str
    status: str  # ok | denied | error
    data: dict = field(default_factory=dict)
    duration_ms: int = 0
    error: str = ""
    redaction_hits: int = 0
    args: dict = field(default_factory=dict)  # arguments the model supplied (scrubbed before storage)


_REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    if tool.mode != "read":
        raise ValueError("Only read tools are supported in this release")
    _REGISTRY[tool.name] = tool
    return tool


def all_tools() -> dict[str, Tool]:
    from apps.ai_assistant.tools import read_tools  # noqa: F401  (registers on import)
    return dict(_REGISTRY)


def tools_for_user(user) -> list[Tool]:
    """Tools the user's RBAC allows, in registry order."""
    if not rbac.role_allowed(user):
        return []
    return [t for t in all_tools().values() if rbac.has_rbac(user, t.rbac_path, t.rbac_action)]


def _clip_rows(data: Any, limit: int) -> Any:
    """Enforce the per-tool row cap on every list in the result."""
    if isinstance(data, dict):
        return {k: _clip_rows(v, limit) for k, v in data.items()}
    if isinstance(data, list):
        return [_clip_rows(v, limit) for v in data[:limit]]
    return data


def execute_tool(name: str, args: dict | None, ctx: ToolContext) -> ToolResult:
    """Run a tool with RBAC re-check, allow-list, row cap and scrubbing. Fails closed."""
    started = time.monotonic()
    tool = all_tools().get(name)
    if tool is None:
        return ToolResult(name, "error", error="unknown_tool")
    # Re-check RBAC at call time (the model could ask for a tool it was never offered).
    if not rbac.has_rbac(ctx.user, tool.rbac_path, tool.rbac_action):
        return ToolResult(name, "denied", error="not_permitted")

    safe_args = args if isinstance(args, dict) else {}
    # No tool accepts tenant/schema parameters; drop any the model invents.
    safe_args = {k: v for k, v in safe_args.items() if k in (tool.parameters.get("properties") or {})}
    try:
        raw = tool.handler(ctx, safe_args)
        data = {k: v for k, v in (raw or {}).items() if k in tool.output_allowlist}
        data = _clip_rows(data, tool.row_limit)
        redactor = Redactor(configured_secrets())
        data = redactor.scrub_value(data)
        if redactor.hits:
            logger.warning("ai_assistant redaction hit tool=%s hits=%s", name, redactor.hits)
        return ToolResult(name, "ok", data, int((time.monotonic() - started) * 1000), redaction_hits=redactor.hits)
    except Exception as exc:  # fail closed: error, not data
        logger.exception("ai_assistant tool failed tool=%s", name)
        return ToolResult(name, "error", {}, int((time.monotonic() - started) * 1000), error=type(exc).__name__)
