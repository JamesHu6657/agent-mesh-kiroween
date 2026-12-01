"""Antigravity ACP (``agy acp``) adapter via Agent Mesh's stdlib ACP stdio client.

Opt-in/advanced vendor adapter (id ``"agy-acp"``) that runs ``agy acp`` through
``python -m mesh.adapters.acp_client``. Does not change the existing ``agy``
adapter's behavior.

- Profiles: ``readonly``, ``edit``, ``unrestricted`` (enforced fail-closed by
  ``acp_client`` when answering ``session/request_permission``). ``dev`` and
  ``elevated`` raise ``ProfileUnsupported``.
- Effort: unsupported (``reasoning_effort`` capability is ``supported="no"``;
  ``build()`` raises ``EffortUnsupported`` if ``req.effort`` is passed).
- Model: forwarded to ``acp_client --model`` and applied via ``session/set_config_option``
  when advertised in ``session/new`` ``configOptions`` (fails with
  ``error_kind="model_unsupported"`` before prompting if not advertised/accepted;
  no guessed CLI flags).
- Probe: runs only ``<bin> --version`` and ``<bin> --help`` (never spawns
  ``agy acp``), and honors ``tests/shims/`` tripwires via ``stop_on_tripwire``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional

from mesh.adapters import vendor_stream as vs
from mesh.core.redact import StreamRedactor, redact, redact_value
from mesh.adapters.base import (
    Adapter,
    Capability,
    CommandSpec,
    EffortUnsupported,
    Probe,
    ProfileUnsupported,
    RunRequest,
    RunResult,
    is_safe_cli_token,
    open_run_file_nofollow,
    parse_version_output,
    read_run_file_nofollow,
    record_adapter_probe,
    run_readonly_cmd,
    validate_adapter_options,
    validate_run_request_tokens,
)

ACP_EVENTS_FILENAME = "acp-events.jsonl"
ACP_RESULT_FILENAME = "acp-result.json"
DEFAULT_FALLBACK_MAX_TEXT_BYTES = 2 * 1024 * 1024
_ACP_SUBCMD_RE = re.compile(r"(?:^|[\s,\[(])acp(?:[\s,\]:]|$)", re.MULTILINE)
_INSTALL_HINT = "agy not found on PATH: install Antigravity CLI (agy) or pass --binary <path>"


def _has_acp_subcommand(help_text: str) -> bool:
    if not help_text:
        return False
    return bool(_ACP_SUBCMD_RE.search(help_text))


def _safe_nonneg_int(val: Any, default: int = 0) -> int:
    """Coerce *val* to a non-negative integer without ever raising."""
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val if val >= 0 else default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


def _scan_events_fallback(
    events_path: str,
    max_text_bytes: int = DEFAULT_FALLBACK_MAX_TEXT_BYTES,
) -> Dict[str, Any]:
    """Best-effort fallback scan of ``acp-events.jsonl`` when ``acp-result.json`` is missing."""
    max_text_bytes = max(64, int(max_text_bytes))
    out: Dict[str, Any] = {
        "exists": False,
        "session_id": None,
        "text": "",
        "stop_reason": None,
        "malformed": 0,
        "events_truncated": False,
        "text_truncated": False,
        "permission_allowed": 0,
        "permission_denied": 0,
    }
    text_parts: List[str] = []
    text_bytes = 0
    fb_redactor = StreamRedactor(jsonl=True)

    def _append_fb_text(piece: str) -> None:
        nonlocal text_bytes
        if not piece or out["text_truncated"]:
            return
        encoded = piece.encode("utf-8", errors="replace")
        room = max_text_bytes - text_bytes
        if len(encoded) <= room:
            text_parts.append(piece)
            text_bytes += len(encoded)
        else:
            if room > 0:
                clipped = encoded[:room].decode("utf-8", errors="ignore")
                if clipped:
                    text_parts.append(clipped)
                    text_bytes += len(clipped.encode("utf-8"))
            out["text_truncated"] = True

    def _feed_fb_text(piece: str) -> None:
        if not piece or out["text_truncated"]:
            return
        redacted_piece = fb_redactor.feed(piece)
        if redacted_piece:
            _append_fb_text(redacted_piece)

    try:
        fp = open_run_file_nofollow(events_path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    out["exists"] = True
    with fp:
        for raw in fp:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                out["malformed"] += 1
                continue
            if not isinstance(ev, dict):
                out["malformed"] += 1
                continue
            etype = ev.get("event")
            if etype == "session_created" and out["session_id"] is None:
                sid = ev.get("session_id")
                if is_safe_cli_token(sid):
                    out["session_id"] = sid
            elif etype == "session_update":
                params = ev.get("params")
                update = params.get("update") if isinstance(params, dict) else None
                if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content")
                    if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                        _feed_fb_text(content["text"])
                    elif isinstance(content, list):
                        for item in content:
                            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                                _feed_fb_text(item["text"])
            elif etype == "permission_decision":
                if ev.get("allowed") is True:
                    out["permission_allowed"] += 1
                elif ev.get("allowed") is False:
                    out["permission_denied"] += 1
            elif etype == "prompt_finished":
                sr = ev.get("stop_reason")
                if isinstance(sr, str):
                    out["stop_reason"] = vs.bounded(redact(sr, jsonl=True))
            elif etype == "events_truncated":
                out["events_truncated"] = True
    if not out["text_truncated"]:
        flushed = fb_redactor.flush()
        if flushed:
            _append_fb_text(flushed)
    out["text"] = "".join(text_parts)
    return out


class AgyAcpAdapter(Adapter):
    """Opt-in/advanced Antigravity ACP adapter (``agy acp`` via ``mesh.adapters.acp_client``)."""

    id = "agy-acp"
    kind = "vendor"
    supported_profiles = ("readonly", "edit", "unrestricted")
    supported_efforts = ()
    binary_names = ["agy"]
    planned_version = None
    verified_version = None
    model_presets = None
    liveness = "stream"
    max_argv_prompt_bytes = 100_000
    launch_enabled = False
    launch_milestone = "M4"
    stop_on_tripwire = True
    opt_in_advanced = True
    nonzero_exit_uses_stream_meaning = True

    def __init__(self) -> None:
        self.capabilities = {
            "headless": Capability("headless", supported="yes", verification="none", note="agy acp via ACP stdio client"),
            "stream_output": Capability("stream_output", supported="yes", verification="none", note="ACP session/update JSONL"),
            "model_selection": Capability(
                "model_selection",
                supported="unknown",
                verification="none",
                note="via ACP session configOptions when advertised",
            ),
            "reasoning_effort": Capability(
                "reasoning_effort",
                supported="no",
                verification="none",
                note="effort is not supported by agy-acp",
            ),
            "resume": Capability("resume", supported="no", verification="none", note="one-shot ACP session/new"),
        }

    def profile_flags(self, profile: str) -> List[str]:
        if profile in ("readonly", "edit", "unrestricted"):
            return ["--profile", profile]
        raise ProfileUnsupported(self.id, profile)

    def build(self, req: RunRequest) -> CommandSpec:
        validate_run_request_tokens(req)
        validate_adapter_options(self.id, req.options, strict_keys=False)
        if req.effort:
            raise EffortUnsupported(self.id)

        pflags = self.profile_flags(req.profile)

        binary = req.options.get("binary") or self.binary_names[0]
        if req.options.get("binary"):
            binary = self.resolve_binary(binary) or os.path.abspath(os.path.expanduser(binary))

        prompt_abs = os.path.abspath(req.prompt_path)
        run_dir = os.path.dirname(prompt_abs)

        argv: List[str] = [
            sys.executable,
            "-P",
            "-s",
            "-m",
            "mesh.adapters.acp_client",
            "--prompt-file",
            prompt_abs,
            "--cwd",
            req.workspace,
            "--run-dir",
            run_dir,
            *pflags,
            "--timeout-s",
            str(req.timeout_s),
            "--binary",
            binary,
        ]
        if req.model:
            argv.extend(["--model", req.model])

        return CommandSpec(argv=argv, cwd=req.workspace, stdin="devnull")

    def parse(self, run_dir: str) -> RunResult:
        """Read ``acp-result.json`` (with ``acp-events.jsonl`` fallback) into ``RunResult``; never raises."""
        result_path = os.path.join(run_dir, ACP_RESULT_FILENAME)
        events_path = os.path.join(run_dir, ACP_EVENTS_FILENAME)

        raw_text: Optional[str] = None
        try:
            raw_text = read_run_file_nofollow(result_path, encoding="utf-8", errors="replace")
        except OSError:
            raw_text = None

        if raw_text is None:
            fb = _scan_events_fallback(events_path)
            usage: Dict[str, Any] = {
                "source": "events_fallback" if fb["exists"] else "none",
                "stop_reason": fb["stop_reason"],
                "permission_allowed": fb["permission_allowed"],
                "permission_denied": fb["permission_denied"],
                "events_truncated": fb["events_truncated"],
                "text_truncated": fb["text_truncated"],
                "error": "missing acp-result.json",
            }
            if fb["malformed"]:
                usage["malformed_lines"] = fb["malformed"]
            return RunResult(
                final_text=fb["text"],
                session_id=fb["session_id"],
                usage=usage,
                vendor_exit_meaning=vs.INCOMPLETE,
            )

        try:
            doc = json.loads(raw_text)
        except (ValueError, RecursionError):
            return RunResult(
                final_text="",
                session_id=None,
                usage={"source": "result", "error": "malformed acp-result.json"},
                vendor_exit_meaning=vs.RUN_ERROR,
            )

        if not isinstance(doc, dict):
            return RunResult(
                final_text="",
                session_id=None,
                usage={"source": "result", "error": "acp-result.json is not a JSON object"},
                vendor_exit_meaning=vs.RUN_ERROR,
            )

        raw_sid = doc.get("session_id")
        session_id = raw_sid if is_safe_cli_token(raw_sid) else None
        raw_final_text = doc.get("final_text") if isinstance(doc.get("final_text"), str) else ""
        final_text = redact(raw_final_text, jsonl=True)
        raw_stop_reason = doc.get("stop_reason") if isinstance(doc.get("stop_reason"), str) else None
        stop_reason = vs.bounded(redact(raw_stop_reason, jsonl=True)) if raw_stop_reason is not None else None
        raw_error_msg = doc.get("error") if isinstance(doc.get("error"), str) and doc.get("error") else None
        error_msg = redact(raw_error_msg, jsonl=True) if raw_error_msg is not None else None
        raw_error_kind = doc.get("error_kind") if isinstance(doc.get("error_kind"), str) else None
        error_kind = vs.bounded(redact(raw_error_kind, jsonl=True)) if raw_error_kind is not None else None
        raw_stderr_tail = doc.get("stderr_tail") if isinstance(doc.get("stderr_tail"), str) else ""
        stderr_tail = redact(raw_stderr_tail, jsonl=True) if raw_stderr_tail else ""

        usage_out: Dict[str, Any] = {
            "source": "result",
            "stop_reason": stop_reason,
            "permission_allowed": _safe_nonneg_int(doc.get("permission_allowed"), 0),
            "permission_denied": _safe_nonneg_int(doc.get("permission_denied"), 0),
            "events_truncated": bool(doc.get("events_truncated")),
            "text_truncated": bool(doc.get("text_truncated")),
        }
        if isinstance(doc.get("usage"), dict):
            redacted_usage = redact_value(doc["usage"], jsonl=True)
            if isinstance(redacted_usage, dict):
                usage_out["agent_usage"] = redacted_usage
                for k, v in redacted_usage.items():
                    if isinstance(v, int) and not isinstance(v, bool) and k not in usage_out:
                        usage_out[k] = v
        malformed_lines = _safe_nonneg_int(doc.get("malformed_lines"), 0)
        if malformed_lines:
            usage_out["malformed_lines"] = malformed_lines
        oversized_lines = _safe_nonneg_int(doc.get("oversized_lines"), 0)
        if oversized_lines:
            usage_out["oversized_lines"] = oversized_lines
        raw_model_req = doc.get("model_requested")
        if isinstance(raw_model_req, str) and raw_model_req:
            usage_out["model_requested"] = vs.bounded(redact(raw_model_req, jsonl=True))
            usage_out["model_applied"] = bool(doc.get("model_applied"))
        raw_agent_rc = doc.get("agent_exit_code")
        if isinstance(raw_agent_rc, int) and not isinstance(raw_agent_rc, bool):
            usage_out["agent_exit_code"] = raw_agent_rc
        if error_msg is not None:
            usage_out["error"] = vs.bounded(error_msg)
        if error_kind is not None:
            usage_out["error_kind"] = error_kind
        if stderr_tail:
            usage_out["stderr_tail"] = vs.bounded(stderr_tail)

        meaning: Optional[str] = None
        if error_kind in ("timeout", "terminated"):
            meaning = vs.INCOMPLETE
        elif error_kind == "model_unsupported":
            meaning = vs.RUN_ERROR
        elif error_msg is not None:
            classified = vs.classify_error_text(error_msg) or vs.classify_error_text(stderr_tail)
            if classified:
                meaning = classified
            elif error_kind == "oversized_output":
                meaning = vs.OUTPUT_TRUNCATED
            else:
                meaning = vs.RUN_ERROR
        elif stop_reason == "end_turn":
            meaning = None
        elif stop_reason == "cancelled":
            meaning = vs.INCOMPLETE
        elif stop_reason == "max_turn_requests":
            meaning = "turn_limit"
        elif stop_reason == "max_tokens":
            meaning = vs.OUTPUT_TRUNCATED
        elif stop_reason:
            meaning = vs.RUN_ERROR
        else:
            meaning = vs.INCOMPLETE

        return RunResult(
            final_text=final_text,
            session_id=session_id,
            usage=usage_out,
            vendor_exit_meaning=meaning,
        )

    def list_models(self, binary_path: Optional[str] = None) -> Optional[List[str]]:
        return None

    def probe(
        self,
        binary_path: Optional[str] = None,
        probed_version: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
        timeout_s: float = 5.0,
    ) -> Probe:
        bin_path = self.resolve_binary(binary_path)
        if not bin_path:
            return vs.error_probe(self, conn, "not_installed", None, binary_path, {"hint": _INSTALL_HINT}, "none")

        rc, v_out, v_err, _ = run_readonly_cmd([bin_path, "--version"], timeout_s=timeout_s)
        if rc != 0:
            return vs.error_probe(
                self,
                conn,
                "error",
                None,
                bin_path,
                {
                    "error": "timeout" if rc == -1 else "version_check_failed",
                    "exit_code": rc,
                    "stderr": vs.bounded(v_err),
                },
                "none",
            )

        v = probed_version or parse_version_output(v_out) or parse_version_output(v_err)
        if not v:
            return vs.error_probe(
                self,
                conn,
                "unverified",
                None,
                bin_path,
                {"error": "unparseable_version", "output": vs.bounded(v_out)},
                "unverified",
            )

        res_h = run_readonly_cmd([bin_path, "--help"], timeout_s=timeout_s)
        if res_h.returncode != 0:
            return vs.error_probe(
                self,
                conn,
                "error",
                v,
                bin_path,
                {
                    "error": "timeout" if res_h.returncode == -1 else "help_check_failed",
                    "exit_code": res_h.returncode,
                    "stderr": vs.bounded(res_h.stderr),
                },
                "none",
            )

        has_acp = _has_acp_subcommand(res_h.help_text)
        caps: Dict[str, Dict[str, Any]] = {}
        for name, cap in self.capabilities.items():
            cdict = cap.to_dict()
            if cap.supported == "yes":
                cdict["verification"] = "help" if has_acp else "unverified"
            caps[name] = cdict

        details: Dict[str, Any] = {"acp_subcommand_in_help": has_acp}
        probe = Probe(
            adapter=self.id,
            version=v,
            status="partially_verified" if has_acp else "unverified",
            launch_enabled=self.launch_enabled,
            launch_milestone=self.launch_milestone,
            capabilities=caps,
            flags=["acp"],
            models=None,
            binary_path=bin_path,
            help_sha256=res_h.help_sha256,
            details=details,
        )
        record_adapter_probe(conn, self.id, probe, bin_path)
        return probe
