"""Stdlib-only ACP (Agent Client Protocol) JSON-RPC over stdio client runner.

Runnable as ``python -m mesh.adapters.acp_client``. Spawns an ACP-speaking agent
subprocess (default ``agy acp``), performs the one-shot ACP lifecycle:

1. ``initialize`` (protocolVersion 1, fs read/write false, terminal false)
2. ``session/new`` (cwd = worktree, mcpServers = [])
3. optional ``session/set_config_option`` for ``model`` ONLY when advertised by
   ``session/new``'s ``configOptions``
4. ``session/prompt`` with the prompt text read from ``--prompt-file``

Streams ``session/update`` notifications and permission decisions as redacted
JSONL into ``<run_dir>/acp-events.jsonl``, answers ``session/request_permission``
according to the Mesh profile (fail closed on unknown tool kinds or profiles),
and atomically writes ``<run_dir>/acp-result.json``.

Constraints:
- stdlib + existing Mesh helpers only; no network calls; never ``shell=True``.
- bounded line length, events log size, collected text size, and stderr size.
- cross-platform (Linux + Windows) timeouts and clean child process-tree shutdown.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from mesh.constants import build_external_env
from mesh.core.redact import redact
from mesh.platform import perms as plat_perms
from mesh.platform import pipe_pump as plat_pipe_pump
from mesh.platform import proc as plat_proc
from mesh.platform.fs import atomic_replace, open_regular_nofollow

ACP_PROTOCOL_VERSION = 1
ACP_EVENTS_FILENAME = "acp-events.jsonl"
ACP_RESULT_FILENAME = "acp-result.json"

DEFAULT_TIMEOUT_S = 600.0
DEFAULT_HANDSHAKE_TIMEOUT_S = 30.0
DEFAULT_KILL_GRACE_S = 2.0
DEFAULT_MAX_LINE_BYTES = 1 * 1024 * 1024       # 1 MiB per JSON-RPC stdout line
DEFAULT_MAX_EVENTS_BYTES = 16 * 1024 * 1024    # 16 MiB events JSONL cap
DEFAULT_MAX_TEXT_BYTES = 2 * 1024 * 1024       # 2 MiB collected agent text cap
DEFAULT_MAX_STDERR_BYTES = 64 * 1024           # 64 KiB stderr capture cap
_QUEUE_MAX_ITEMS = 256

READ_ONLY_KINDS = frozenset({"read", "search", "think"})
EDIT_KINDS = frozenset({"edit", "delete", "move"})
EXEC_KINDS = frozenset({"execute"})
UNRESTRICTED_KNOWN_KINDS = READ_ONLY_KINDS | EDIT_KINDS | EXEC_KINDS | frozenset({"fetch", "switch_mode", "other"})

_PATH_INPUT_KEYS = (
    "path",
    "file_path",
    "target_file",
    "TargetFile",
    "AbsolutePath",
    "old_path",
    "new_path",
    "destination",
    "source",
)
_PATH_LIST_KEYS = ("paths", "files")


def _can_use_win_jobs() -> bool:
    return sys.platform == "win32" and os.name == "nt"


def _atomic_write_json(path: str, doc: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    base = os.path.basename(path)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=f".{base}.tmp.", suffix=".json")
    try:
        try:
            plat_perms.fchmod_private(fd, 0o600)
            payload = (json.dumps(doc, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
            view = memoryview(payload)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        atomic_replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _redact_obj(v) for k, v in obj.items()}
    return obj


def is_path_within_worktree(raw_path: Any, worktree: str) -> bool:
    """Return True iff *raw_path* resolves inside *worktree* (fail closed)."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return False
    if not isinstance(worktree, str) or not worktree.strip() or "\x00" in worktree:
        return False
    try:
        ws_real = os.path.realpath(worktree)
        candidate = raw_path if os.path.isabs(raw_path) else os.path.join(ws_real, raw_path)
        cand_real = os.path.realpath(candidate)
        return os.path.commonpath([ws_real, cand_real]) == ws_real
    except (ValueError, OSError):
        return False


def _extract_tool_paths(tool_call: Dict[str, Any]) -> List[str]:
    paths: List[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str):
                paths.append(loc["path"])
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in _PATH_INPUT_KEYS:
            val = raw_input.get(key)
            if isinstance(val, str):
                paths.append(val)
        for key in _PATH_LIST_KEYS:
            val = raw_input.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        paths.append(item)
    return paths


def _pick_option_id(options: Any, preferred_kinds: Sequence[str]) -> Optional[str]:
    if not isinstance(options, list):
        return None
    for wanted in preferred_kinds:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            if opt.get("kind") == wanted:
                oid = opt.get("optionId")
                if isinstance(oid, str) and oid:
                    return oid
    return None


def decide_permission(profile: str, params: Any, worktree: str) -> Dict[str, Any]:
    """Decide an ACP ``session/request_permission`` call under a Mesh profile.

    Fail closed on missing/unknown tool kinds, unknown profiles, out-of-worktree
    edits, or missing allow options. Returns a dict with:
    ``allowed``, ``kind``, ``option_id``, ``outcome``, and ``reason``.
    """
    tool_call = params.get("toolCall") if isinstance(params, dict) else None
    options = params.get("options") if isinstance(params, dict) else None

    raw_kind = tool_call.get("kind") if isinstance(tool_call, dict) else None
    kind = raw_kind.strip().lower() if isinstance(raw_kind, str) and raw_kind.strip() else ""

    want_allow = False
    reason = ""

    if not isinstance(tool_call, dict) or not kind:
        want_allow = False
        reason = "missing toolCall or kind (fail closed)"
    elif profile == "readonly":
        if kind in READ_ONLY_KINDS:
            want_allow = True
            reason = f"readonly allows '{kind}'"
        else:
            want_allow = False
            reason = f"readonly denies '{kind}'"
    elif profile == "edit":
        if kind in READ_ONLY_KINDS:
            want_allow = True
            reason = f"edit allows '{kind}'"
        elif kind in EDIT_KINDS:
            paths = _extract_tool_paths(tool_call)
            outside = [p for p in paths if not is_path_within_worktree(p, worktree)]
            if outside:
                want_allow = False
                reason = "edit target outside worktree"
            else:
                want_allow = True
                reason = f"edit allows '{kind}' within worktree"
        else:
            want_allow = False
            reason = f"edit denies '{kind}'"
    elif profile == "unrestricted":
        if kind in UNRESTRICTED_KNOWN_KINDS:
            want_allow = True
            reason = f"unrestricted allows '{kind}'"
        else:
            want_allow = False
            reason = f"unknown tool kind '{kind}' (fail closed)"
    else:
        want_allow = False
        reason = f"unknown profile '{profile}' (fail closed)"

    if want_allow:
        chosen = _pick_option_id(options, ("allow_once", "allow_always"))
        if chosen is not None:
            return {
                "allowed": True,
                "kind": kind or "unknown",
                "option_id": chosen,
                "outcome": {"outcome": "selected", "optionId": chosen},
                "reason": reason,
            }
        # Fail closed when agent offers no allow option
        reject_id = _pick_option_id(options, ("reject_once", "reject_always"))
        outcome = {"outcome": "selected", "optionId": reject_id} if reject_id else {"outcome": "cancelled"}
        return {
            "allowed": False,
            "kind": kind or "unknown",
            "option_id": reject_id,
            "outcome": outcome,
            "reason": "no allow option offered (fail closed)",
        }

    reject_id = _pick_option_id(options, ("reject_once", "reject_always"))
    outcome = {"outcome": "selected", "optionId": reject_id} if reject_id else {"outcome": "cancelled"}
    return {
        "allowed": False,
        "kind": kind or "unknown",
        "option_id": reject_id,
        "outcome": outcome,
        "reason": reason,
    }


def _find_model_config_option(session_result: Any, requested_model: str) -> Optional[Tuple[str, str]]:
    """Return ``(config_id, value)`` if ``session/new`` advertises model selection via ``configOptions``."""
    if not isinstance(session_result, dict) or not requested_model:
        return None
    config_options = session_result.get("configOptions")
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        opt_id = opt.get("id")
        category = opt.get("category")
        if not isinstance(opt_id, str) or not opt_id:
            continue
        if category != "model" and opt_id != "model":
            continue
        raw_choices = opt.get("options")
        if not isinstance(raw_choices, list):
            return None
        advertised: List[str] = []
        for entry in raw_choices:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("value"), str):
                advertised.append(entry["value"])
            nested = entry.get("options")
            if isinstance(nested, list):
                for sub in nested:
                    if isinstance(sub, dict) and isinstance(sub.get("value"), str):
                        advertised.append(sub["value"])
        if requested_model in advertised:
            return opt_id, requested_model
    return None


def _extract_chunk_text(update: Dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
    elif isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


class _EventsWriter:
    """Bounded, redacted JSONL writer for ``acp-events.jsonl`` (0600, nofollow)."""

    def __init__(self, path: str, max_bytes: int, emit_stdout: bool = False) -> None:
        self.path = path
        self.max_bytes = max(0, int(max_bytes))
        self.emit_stdout = emit_stdout
        self.written = 0
        self.truncated = False
        self._fp: Optional[Any] = None
        fd = open_regular_nofollow(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600, label="acp events")
        try:
            plat_perms.fchmod_private(fd, 0o600)
            self._fp = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise

    def write_event(self, event: Dict[str, Any]) -> None:
        if self._fp is None:
            return
        safe_event = _redact_obj(event)
        line = (json.dumps(safe_event, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if self.written + len(line) > self.max_bytes:
            if not self.truncated:
                self.truncated = True
                marker = (
                    json.dumps({"event": "events_truncated", "cap_bytes": self.max_bytes}, sort_keys=True) + "\n"
                ).encode("utf-8")
                try:
                    self._fp.write(marker)
                    self._fp.flush()
                except OSError:
                    pass
                self.written += len(marker)
            return
        try:
            self._fp.write(line)
            self._fp.flush()
            self.written += len(line)
        except OSError:
            pass
        if self.emit_stdout:
            try:
                sys.stdout.write(line.decode("utf-8", errors="replace"))
                sys.stdout.flush()
            except OSError:
                pass

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None


def _put_with_stop(
    out_queue: "queue.Queue[Tuple[str, Any]]",
    item: Tuple[str, Any],
    stop_flag: threading.Event,
) -> bool:
    while not stop_flag.is_set():
        try:
            out_queue.put(item, timeout=0.1)
            return True
        except queue.Full:
            continue
    return False


def _stdout_reader_thread(
    stream: Any,
    out_queue: "queue.Queue[Tuple[str, Any]]",
    max_line_bytes: int,
    stop_flag: threading.Event,
) -> None:
    """Read newline-delimited frames from child stdout with strict per-line byte bound."""
    try:
        while not stop_flag.is_set():
            chunk = stream.readline(max_line_bytes + 1)
            if not chunk:
                _put_with_stop(out_queue, ("eof", None), stop_flag)
                return
            if len(chunk) > max_line_bytes and not chunk.endswith(b"\n"):
                # Discard remainder of oversized line so memory stays bounded.
                while not stop_flag.is_set():
                    tail = stream.readline(65536)
                    if not tail or tail.endswith(b"\n"):
                        break
                if not _put_with_stop(out_queue, ("oversized_line", max_line_bytes), stop_flag):
                    return
                continue
            if not _put_with_stop(out_queue, ("line", chunk), stop_flag):
                return
    except Exception as exc:
        _put_with_stop(out_queue, ("read_error", f"{type(exc).__name__}: {exc}"), stop_flag)


def _stderr_drainer_thread(
    stream: Any,
    buf: bytearray,
    max_bytes: int,
) -> None:
    """Drain child stderr continuously so the child never blocks, keeping up to *max_bytes*."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                return
            room = max_bytes - len(buf)
            if room > 0:
                buf.extend(chunk[:room])
    except OSError:
        return


def _terminate_child(
    proc: subprocess.Popen[bytes],
    job: Any,
    grace_s: float = DEFAULT_KILL_GRACE_S,
    eof_grace_s: float = 0.0,
) -> None:
    """Terminate the ACP child process tree cleanly on POSIX and Windows."""
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.poll() is not None:
        return
    if eof_grace_s > 0:
        try:
            proc.wait(timeout=eof_grace_s)
            return
        except subprocess.TimeoutExpired:
            pass

    if sys.platform == "win32":
        try:
            if job is not None:
                plat_proc.terminate_job(job, exit_code=137)
            else:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=grace_s)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass


def run_acp_session(
    *,
    agent_argv: Sequence[str],
    prompt_text: str,
    cwd: str,
    run_dir: str,
    profile: str,
    model: Optional[str] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    handshake_timeout_s: float = DEFAULT_HANDSHAKE_TIMEOUT_S,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    max_events_bytes: int = DEFAULT_MAX_EVENTS_BYTES,
    max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    emit_stdout: bool = False,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Run one ACP session against *agent_argv* and write result + events files to *run_dir*."""
    os.makedirs(run_dir, exist_ok=True)
    events_path = os.path.join(run_dir, ACP_EVENTS_FILENAME)
    result_path = os.path.join(run_dir, ACP_RESULT_FILENAME)

    timeout_s = max(0.05, float(timeout_s))
    handshake_timeout_s = max(0.05, min(timeout_s, float(handshake_timeout_s)))
    max_line_bytes = max(256, int(max_line_bytes))
    max_events_bytes = max(256, int(max_events_bytes))
    max_text_bytes = max(64, int(max_text_bytes))
    max_stderr_bytes = max(64, int(max_stderr_bytes))

    result_doc: Dict[str, Any] = {
        "schema_version": 1,
        "session_id": None,
        "stop_reason": None,
        "final_text": "",
        "usage": None,
        "error": None,
        "error_kind": None,
        "permission_allowed": 0,
        "permission_denied": 0,
        "malformed_lines": 0,
        "oversized_lines": 0,
        "events_truncated": False,
        "text_truncated": False,
        "model_requested": model,
        "model_applied": False,
        "agent_exit_code": None,
        "stderr_tail": "",
    }

    collected_text_parts: List[str] = []
    collected_text_bytes = 0
    text_truncated = False
    usage_info: Optional[Dict[str, Any]] = None
    terminated_signal: List[int] = []
    stop_flag = threading.Event()
    stderr_buf = bytearray()
    events_writer = _EventsWriter(events_path, max_bytes=max_events_bytes, emit_stdout=emit_stdout)

    proc: Optional[subprocess.Popen[bytes]] = None
    job: Any = None
    stdout_thread: Optional[threading.Thread] = None
    stderr_thread: Optional[threading.Thread] = None
    out_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=_QUEUE_MAX_ITEMS)

    prev_handlers: Dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _on_sig(signum: int, _frame: Any) -> None:
            terminated_signal.append(signum)
            stop_flag.set()
            try:
                out_queue.put_nowait(("signal", signum))
            except queue.Full:
                pass

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_sig)
            except (ValueError, OSError):
                pass

    def _append_text(piece: str) -> None:
        nonlocal collected_text_bytes, text_truncated
        if not piece or text_truncated:
            return
        encoded = piece.encode("utf-8", errors="replace")
        room = max_text_bytes - collected_text_bytes
        if len(encoded) <= room:
            collected_text_parts.append(piece)
            collected_text_bytes += len(encoded)
        else:
            if room > 0:
                clipped = encoded[:room].decode("utf-8", errors="ignore")
                if clipped:
                    collected_text_parts.append(clipped)
                    collected_text_bytes += len(clipped.encode("utf-8"))
            text_truncated = True

    def _send_json(msg: Dict[str, Any]) -> None:
        assert proc is not None and proc.stdin is not None
        payload = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(payload)
        proc.stdin.flush()

    def _handle_incoming_message(msg: Dict[str, Any]) -> None:
        nonlocal usage_info
        method = msg.get("method")
        if method == "session/update":
            params = msg.get("params")
            if isinstance(params, dict):
                events_writer.write_event({"event": "session_update", "params": params})
                update = params.get("update")
                if isinstance(update, dict):
                    utype = update.get("sessionUpdate")
                    if utype == "agent_message_chunk":
                        _append_text(_extract_chunk_text(update))
                    if isinstance(update.get("usage"), dict):
                        usage_info = dict(update["usage"])
                    elif utype == "usage_update":
                        u_dict = {k: v for k, v in update.items() if k != "sessionUpdate"}
                        if u_dict:
                            usage_info = u_dict
            return

        if method == "session/request_permission" and "id" in msg:
            req_id = msg["id"]
            params = msg.get("params")
            decision = decide_permission(profile, params, cwd)
            if decision["allowed"]:
                result_doc["permission_allowed"] += 1
            else:
                result_doc["permission_denied"] += 1
            events_writer.write_event({
                "event": "permission_decision",
                "kind": decision["kind"],
                "allowed": decision["allowed"],
                "option_id": decision["option_id"],
                "reason": decision["reason"],
            })
            _send_json({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"outcome": decision["outcome"]},
            })
            return

        if isinstance(method, str) and "id" in msg:
            # Fail closed on any unsupported client-side method (fs/terminal are disabled).
            events_writer.write_event({
                "event": "unsupported_request",
                "method": method,
            })
            _send_json({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"Method '{method}' not supported by client"},
            })

    def _wait_for_response(expected_id: int, deadline: float, phase: str) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        while True:
            if stop_flag.is_set() or terminated_signal:
                return None, "terminated", "terminated"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, f"timeout during {phase} after {timeout_s:.1f}s", "timeout"
            try:
                kind, payload = out_queue.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue

            if kind == "signal":
                return None, "terminated", "terminated"
            if kind == "eof":
                return None, f"agent exited unexpectedly during {phase}", "agent_exit"
            if kind == "read_error":
                return None, f"stdout read error during {phase}: {payload}", "io_error"
            if kind == "oversized_line":
                result_doc["oversized_lines"] += 1
                events_writer.write_event({"event": "oversized_line", "max_line_bytes": payload, "phase": phase})
                return None, f"agent stdout line exceeded {payload} bytes during {phase}", "oversized_output"

            raw_bytes: bytes = payload
            line_str = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                msg = json.loads(line_str)
            except (ValueError, RecursionError):
                result_doc["malformed_lines"] += 1
                events_writer.write_event({"event": "malformed_json", "phase": phase, "sample": line_str[:200]})
                return None, f"malformed JSON from agent during {phase}", "malformed_json"
            if not isinstance(msg, dict):
                result_doc["malformed_lines"] += 1
                events_writer.write_event({"event": "malformed_json", "phase": phase, "sample": line_str[:200]})
                return None, f"non-object JSON frame from agent during {phase}", "malformed_json"

            # Response matching our outstanding request?
            if msg.get("id") == expected_id and ("result" in msg or "error" in msg):
                return msg, None, None

            # Notification or agent->client request
            try:
                _handle_incoming_message(msg)
            except OSError as exc:
                return None, f"broken pipe replying to agent during {phase}: {exc}", "agent_exit"

    exit_code = 1
    try:
        spawn_env = dict(env) if env is not None else build_external_env()
        argv_list = [str(a) for a in agent_argv]
        if not argv_list:
            raise ValueError("agent_argv must not be empty")

        popen_kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": cwd,
            "env": spawn_env,
            "close_fds": True,
        }
        cmd_arg: Any = argv_list
        if sys.platform == "win32":
            plat_pipe_pump._verify_win_cmd_target_exists(argv_list[0])
            cmd_arg = plat_pipe_pump.prepare_win_cmd_args(argv_list, env=spawn_env)
            if _can_use_win_jobs():
                job = plat_proc.create_ephemeral_job()
                proc = plat_proc.spawn_in_job(cmd_arg, job, **popen_kwargs)
            else:
                proc = subprocess.Popen(cmd_arg, **popen_kwargs)
        else:
            popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd_arg, **popen_kwargs)

        assert proc.stdout is not None and proc.stderr is not None
        stdout_thread = threading.Thread(
            target=_stdout_reader_thread,
            args=(proc.stdout, out_queue, max_line_bytes, stop_flag),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_stderr_drainer_thread,
            args=(proc.stderr, stderr_buf, max_stderr_bytes),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        start_t = time.monotonic()
        overall_deadline = start_t + timeout_s
        handshake_deadline = min(overall_deadline, start_t + handshake_timeout_s)

        req_id = 1
        # 1. initialize
        _send_json({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "agent-mesh", "version": "1.0"},
            },
        })
        resp, err, err_kind = _wait_for_response(req_id, handshake_deadline, "initialize")
        if err is not None or resp is None:
            result_doc["error"] = err or "initialize failed"
            result_doc["error_kind"] = err_kind or "run_error"
            exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
        elif "error" in resp:
            rpc_err = resp["error"]
            msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
            result_doc["error"] = f"initialize RPC error: {msg_txt}"
            result_doc["error_kind"] = "rpc_error"
            exit_code = 1
        else:
            # 2. session/new
            req_id += 1
            _send_json({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/new",
                "params": {
                    "cwd": os.path.abspath(cwd),
                    "mcpServers": [],
                },
            })
            resp, err, err_kind = _wait_for_response(req_id, handshake_deadline, "session/new")
            if err is not None or resp is None:
                result_doc["error"] = err or "session/new failed"
                result_doc["error_kind"] = err_kind or "run_error"
                exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
            elif "error" in resp:
                rpc_err = resp["error"]
                msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
                result_doc["error"] = f"session/new RPC error: {msg_txt}"
                result_doc["error_kind"] = "rpc_error"
                exit_code = 1
            else:
                sess_res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                session_id = sess_res.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    result_doc["error"] = "session/new response missing sessionId"
                    result_doc["error_kind"] = "protocol_error"
                    exit_code = 1
                else:
                    result_doc["session_id"] = session_id
                    events_writer.write_event({"event": "session_created", "session_id": session_id})

                    # Optional model selection via advertised configOptions only
                    config_err = False
                    if model:
                        found_cfg = _find_model_config_option(sess_res, model)
                        if found_cfg is not None:
                            cfg_id, cfg_val = found_cfg
                            req_id += 1
                            _send_json({
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": "session/set_config_option",
                                "params": {
                                    "sessionId": session_id,
                                    "configId": cfg_id,
                                    "value": cfg_val,
                                },
                            })
                            cfg_resp, cfg_e, cfg_ek = _wait_for_response(
                                req_id, handshake_deadline, "session/set_config_option"
                            )
                            if cfg_e is not None or cfg_resp is None:
                                result_doc["error"] = cfg_e or "session/set_config_option failed"
                                result_doc["error_kind"] = cfg_ek or "run_error"
                                exit_code = 124 if cfg_ek == "timeout" else (143 if cfg_ek == "terminated" else 1)
                                config_err = True
                            elif "error" in cfg_resp:
                                rpc_err = cfg_resp["error"]
                                msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
                                result_doc["error"] = f"session/set_config_option RPC error: {msg_txt}"
                                result_doc["error_kind"] = "rpc_error"
                                exit_code = 1
                                config_err = True
                            else:
                                result_doc["model_applied"] = True
                                events_writer.write_event({
                                    "event": "model_configured",
                                    "config_id": cfg_id,
                                    "model": cfg_val,
                                })

                    if not config_err:
                        # 3. session/prompt
                        req_id += 1
                        _send_json({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "method": "session/prompt",
                            "params": {
                                "sessionId": session_id,
                                "prompt": [{"type": "text", "text": prompt_text}],
                            },
                        })
                        resp, err, err_kind = _wait_for_response(req_id, overall_deadline, "session/prompt")
                        if err is not None or resp is None:
                            result_doc["error"] = err or "session/prompt failed"
                            result_doc["error_kind"] = err_kind or "run_error"
                            exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
                        elif "error" in resp:
                            rpc_err = resp["error"]
                            msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
                            result_doc["error"] = f"session/prompt RPC error: {msg_txt}"
                            result_doc["error_kind"] = "rpc_error"
                            exit_code = 1
                        else:
                            prompt_res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                            stop_reason = prompt_res.get("stopReason")
                            result_doc["stop_reason"] = stop_reason if isinstance(stop_reason, str) else None
                            if isinstance(prompt_res.get("usage"), dict):
                                usage_info = dict(prompt_res["usage"])
                            events_writer.write_event({
                                "event": "prompt_finished",
                                "stop_reason": result_doc["stop_reason"],
                            })
                            exit_code = 0 if result_doc["stop_reason"] == "end_turn" else 1
    except OSError as exc:
        result_doc["error"] = f"spawn/io error: {type(exc).__name__}: {exc}"
        result_doc["error_kind"] = "spawn_error"
        exit_code = 127 if isinstance(exc, FileNotFoundError) else 1
    except Exception as exc:
        result_doc["error"] = f"client error: {type(exc).__name__}: {exc}"
        result_doc["error_kind"] = "client_error"
        exit_code = 1
    finally:
        stop_flag.set()
        if proc is not None:
            _terminate_child(
                proc,
                job,
                eof_grace_s=1.0 if (result_doc["error"] is None and result_doc["stop_reason"] == "end_turn") else 0.0,
            )
            result_doc["agent_exit_code"] = proc.returncode
        if job is not None:
            try:
                job.close()
            except Exception:
                pass
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)
        if stdout_thread is not None:
            stdout_thread.join(timeout=1.0)
        if proc is not None:
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass

        result_doc["final_text"] = redact("".join(collected_text_parts))
        result_doc["usage"] = _redact_obj(usage_info) if usage_info is not None else None
        result_doc["events_truncated"] = events_writer.truncated
        result_doc["text_truncated"] = text_truncated
        if result_doc["error"] is not None:
            result_doc["error"] = redact(str(result_doc["error"]))
        if stderr_buf:
            result_doc["stderr_tail"] = redact(stderr_buf.decode("utf-8", errors="replace"))
        events_writer.close()
        _atomic_write_json(result_path, result_doc)

    return exit_code, result_doc


def _parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m mesh.adapters.acp_client",
        description="One-shot ACP stdio client runner for Agent Mesh.",
    )
    parser.add_argument("--prompt-file", required=True, help="Path to prompt text file")
    parser.add_argument("--cwd", required=True, help="Worktree directory for session/new and agent cwd")
    parser.add_argument("--run-dir", required=True, help="Run directory for acp-events.jsonl and acp-result.json")
    parser.add_argument("--profile", required=True, help="Mesh permission profile (readonly, edit, unrestricted)")
    parser.add_argument("--binary", default="agy", help="ACP agent binary (default: agy)")
    parser.add_argument(
        "--agent-arg",
        action="append",
        dest="agent_args",
        default=None,
        help="Repeatable argument passed to --binary (defaults to ['acp'] when omitted)",
    )
    parser.add_argument("--no-default-acp-arg", action="store_true", help="Do not pass default 'acp' subcommand")
    parser.add_argument("--model", default=None, help="Optional model id (applied only if advertised in session config)")
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S, help="Overall run timeout in seconds")
    parser.add_argument(
        "--handshake-timeout-s",
        type=float,
        default=DEFAULT_HANDSHAKE_TIMEOUT_S,
        help="Handshake timeout in seconds",
    )
    parser.add_argument("--max-line-bytes", type=int, default=DEFAULT_MAX_LINE_BYTES)
    parser.add_argument("--max-events-bytes", type=int, default=DEFAULT_MAX_EVENTS_BYTES)
    parser.add_argument("--max-text-bytes", type=int, default=DEFAULT_MAX_TEXT_BYTES)
    parser.add_argument("--max-stderr-bytes", type=int, default=DEFAULT_MAX_STDERR_BYTES)
    parser.add_argument("--emit-stdout", action="store_true", default=True)
    parser.add_argument("--no-emit-stdout", action="store_false", dest="emit_stdout")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_cli_args(argv)
    # Read prompt text safely via open_regular_nofollow (matches base.read_run_file_nofollow)
    fd = open_regular_nofollow(args.prompt_file, os.O_RDONLY, label="prompt file")
    try:
        f = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except BaseException:
        os.close(fd)
        raise
    with f:
        prompt_text = f.read()

    if args.agent_args is not None:
        agent_argv = [args.binary, *args.agent_args]
    elif args.no_default_acp_arg:
        agent_argv = [args.binary]
    else:
        agent_argv = [args.binary, "acp"]

    rc, _ = run_acp_session(
        agent_argv=agent_argv,
        prompt_text=prompt_text,
        cwd=args.cwd,
        run_dir=args.run_dir,
        profile=args.profile,
        model=args.model,
        timeout_s=args.timeout_s,
        handshake_timeout_s=args.handshake_timeout_s,
        max_line_bytes=args.max_line_bytes,
        max_events_bytes=args.max_events_bytes,
        max_text_bytes=args.max_text_bytes,
        max_stderr_bytes=args.max_stderr_bytes,
        emit_stdout=args.emit_stdout,
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())
