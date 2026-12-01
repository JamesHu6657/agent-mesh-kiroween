"""Command registration and dispatch for Agent Mesh CLI."""

import argparse
from typing import Any

import mesh.constants as c
from mesh.errors import MeshError


def _refuse_dry_run(args: argparse.Namespace, what: str) -> None:
    """Linear full review C1: local commands that write cannot simulate; refuse rather
    than perform the change under --dry-run."""
    if getattr(args, "dry_run", False):
        raise MeshError(
            c.INVALID_ARGUMENT,
            exit_code=c.EXIT_USAGE,
            message=f"{what} does not support --dry-run (it would change local state); run it without --dry-run",
            details={"param": "dry_run"},
        )


def _require_wait_timeout(args: argparse.Namespace, cmd_name: str) -> Any:
    """Refuse --dry-run and require --timeout on blocking wait CLI commands."""
    if getattr(args, "dry_run", False):
        raise MeshError(
            code=c.INVALID_ARGUMENT,
            exit_code=c.EXIT_USAGE,
            message=f"--dry-run is not supported on '{cmd_name}'",
            details={"param": "dry_run"},
        )
    timeout_val = getattr(args, "timeout", None)
    if not timeout_val:
        raise MeshError(
            code=c.INVALID_ARGUMENT,
            exit_code=c.EXIT_USAGE,
            message=f"--timeout is required for {cmd_name}",
            details={"param": "timeout"},
        )
    return timeout_val
