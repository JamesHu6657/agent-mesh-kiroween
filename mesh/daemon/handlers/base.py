"""Base handler context, result structures, and effects queue for daemon requests."""

from dataclasses import dataclass, field
import sqlite3
from typing import Any, Dict, List, Optional

import mesh.constants as c
from mesh.core.clock import parse_duration
from mesh.errors import MeshError


@dataclass
class Effect:
    """An external side-effect to execute only after transaction commit."""
    kind: str
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class HandlerContext:
    """Context passed to resource command handlers inside meshd."""
    conn: sqlite3.Connection
    principal: Dict[str, Any]
    actor_kind: str
    via: str
    request_id: str
    home: str
    cmd: str
    args: Dict[str, Any]
    dry_run: bool = False
    k_user: Optional[bytes] = None
    effects: List[Effect] = field(default_factory=list)
    testing_mode: bool = False
    approval: Optional[str] = None
    relayed_by: Optional[str] = None
    user_statement: Optional[str] = None
    evidence_ref: Optional[str] = None
    if_version: Optional[int] = None
    credential_id: Optional[str] = None


@dataclass
class HandlerResult:
    """Result returned by a handler."""
    data: Any = None
    exit_code: int = 0
    warnings: List[str] = field(default_factory=list)
    transitions: List[Dict[str, Any]] = field(default_factory=list)
    events: List[Dict[str, Any]] = field(default_factory=list)


def parse_wait_timeout(ctx: HandlerContext, *, required: bool, label: str = "") -> Optional[Any]:
    """Validate and parse the ``timeout`` argument for wait/tail handlers."""
    timeout_val = ctx.args.get("timeout")
    if required:
        if not timeout_val:
            raise MeshError(
                code=c.INVALID_ARGUMENT,
                exit_code=c.EXIT_USAGE,
                message=f"--timeout is required for {label}",
                details={"param": "timeout"},
            )
    elif timeout_val is None:
        return None
    try:
        timeout_s = parse_duration(timeout_val)
    except ValueError:
        raise MeshError(
            code=c.INVALID_ARGUMENT,
            exit_code=c.EXIT_USAGE,
            message=f"Invalid duration format: '{timeout_val}'",
            details={"param": "timeout"},
        )
    if timeout_s <= 0:
        raise MeshError(
            code=c.INVALID_ARGUMENT,
            exit_code=c.EXIT_USAGE,
            message="Timeout must be greater than zero",
            details={"param": "timeout"},
        )
    return timeout_s


def require_direct_user(
    ctx: HandlerContext,
    cmd: str,
    *,
    require_key: bool = False,
    include_actor: bool = False,
) -> None:
    """Require direct user authentication (and optionally the user key)."""
    if ctx.actor_kind != "user" or ctx.via != "direct":
        details: Dict[str, Any] = {"cmd": cmd, "required": "user_direct"}
        if include_actor:
            details["actor_kind"] = ctx.actor_kind
            details["via"] = ctx.via
        raise MeshError(
            code=c.CAPABILITY_MISSING,
            exit_code=c.EXIT_FORBIDDEN,
            message=f"Command '{cmd}' requires direct user authentication",
            details=details,
        )
    if require_key and not ctx.k_user:
        raise MeshError(
            code=c.PASSPHRASE_REQUIRED,
            exit_code=c.EXIT_UNAUTHENTICATED,
            message=f"Command '{cmd}' requires direct user passphrase",
        )
