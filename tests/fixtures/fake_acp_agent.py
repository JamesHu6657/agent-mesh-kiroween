#!/usr/bin/env python3
"""Fake ACP (Agent Client Protocol) JSON-RPC stdio agent for offline unit tests.

Never touches real ``agy`` or any network/credentials. Behavior is driven by
environment variables (all prefixed ``FAKE_ACP_``):

- ``FAKE_ACP_MODE``:
    - ``happy`` (default): streams text chunks + ``end_turn`` + usage
    - ``permission``: sends ``session/request_permission`` for kinds in ``FAKE_ACP_PERM_KINDS``
    - ``crash_init``: writes stderr and exits 2 on ``initialize``
    - ``crash_prompt``: emits one chunk then exits 3 during ``session/prompt``
    - ``malformed_init``: writes malformed JSON during ``initialize``
    - ``malformed_json``: writes malformed JSON during ``session/prompt``
    - ``timeout_init``: sleeps on ``initialize`` until killed
    - ``timeout``: sleeps on ``session/prompt`` until killed
    - ``oversized_chunks``: emits many text chunks then ``end_turn``
    - ``oversized_line``: emits a single oversized stdout line
    - ``rpc_error``: returns JSON-RPC error on ``session/prompt``
    - ``unsupported_client_req``: sends ``fs/read_text_file`` to client then ``end_turn``
    - ``secret_redact``: streams a fake API key string then ``end_turn``
- ``FAKE_ACP_TRACE``: optional file path where received JSON-RPC messages are appended as JSONL.
- ``FAKE_ACP_ADVERTISE_MODEL``: if ``"1"``, ``session/new`` returns ``configOptions`` with model choices.
- ``FAKE_ACP_REJECT_MODEL``: if ``"1"``, ``session/set_config_option`` returns a JSON-RPC error.
- ``FAKE_ACP_PERM_KINDS``: comma-separated tool kinds for ``permission`` mode (default ``"edit"``).
- ``FAKE_ACP_PERM_PATH``: optional file path placed in ``toolCall.locations`` / ``rawInput``.
- ``FAKE_ACP_NO_REJECT_OPT``: if ``"1"``, omit reject options from permission requests.
- ``FAKE_ACP_CHUNK_COUNT`` / ``FAKE_ACP_CHUNK_SIZE``: sizing for ``oversized_chunks`` mode.
- ``FAKE_ACP_OVERSIZED_BYTES``: byte length for ``oversized_line`` mode.
- ``FAKE_ACP_STOP_REASON``: override ``stopReason`` (default ``"end_turn"``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional


def _send(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _trace(obj: Dict[str, Any]) -> None:
    path = os.environ.get("FAKE_ACP_TRACE")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n")


def _read_msg() -> Optional[Dict[str, Any]]:
    line = sys.stdin.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return None
    msg = json.loads(line)
    _trace(msg)
    return msg


def _send_chunk(session_id: str, text: str) -> None:
    _send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    })


def _send_thought_chunk(session_id: str, text: str) -> None:
    _send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    })


def main() -> int:
    mode = os.environ.get("FAKE_ACP_MODE", "happy")
    advertise_model = os.environ.get("FAKE_ACP_ADVERTISE_MODEL") == "1"
    reject_model = os.environ.get("FAKE_ACP_REJECT_MODEL") == "1"
    stop_reason = os.environ.get("FAKE_ACP_STOP_REASON", "end_turn")
    session_id = os.environ.get("FAKE_ACP_SESSION_ID", "sess_fake_acp_1")
    selected_model: Optional[str] = None
    next_server_id = 100

    while True:
        msg = _read_msg()
        if msg is None:
            return 0

        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "initialize":
            if mode == "crash_init":
                sys.stderr.write("fake acp fatal init crash\n")
                sys.stderr.flush()
                return 2
            if mode == "stderr_overflow":
                sys.stderr.write("HEAD_NOISE_START_" + ("X" * 1024) + "\nFATAL TRAILING: 401 Unauthorized\n")
                sys.stderr.flush()
                return 2
            if mode == "stderr_overflow_secrets":
                case = os.environ.get("FAKE_ACP_STDERR_CASE", "")
                tail_marker = " TAIL_END_OK\n"
                if case == "boundary_bearer":
                    # Place Bearer secret so the 128-byte tail boundary cuts inside the secret value
                    sys.stderr.write(
                        "H" * 100
                        + "\nAuthorization: Bearer bearer_supersecret_value_1234567890"
                        + ("." * 105)
                        + tail_marker
                    )
                elif case == "boundary_url":
                    sys.stderr.write(
                        "H" * 100
                        + "\nhttps://alice:urlpass_secret_1234567890@example.com/repo"
                        + ("." * 95)
                        + tail_marker
                    )
                elif case == "boundary_token":
                    sys.stderr.write(
                        "H" * 100
                        + "\nerr sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
                        + ("." * 90)
                        + tail_marker
                    )
                elif case == "boundary_exact":
                    exact_val = os.environ.get("GEMINI_API_KEY", "gemini_exact_stderr_9876543210_SECRETSUFFIX")
                    sys.stderr.write(
                        "H" * 100
                        + f"\nleaked={exact_val}"
                        + ("." * 105)
                        + tail_marker
                    )
                elif case == "boundary_pem":
                    pem_header = "-----BEGIN RSA " + "PRIVATE KEY-----\n"
                    pem_footer = "-----END RSA " + "PRIVATE KEY-----\n"
                    pem_body = "MIIEpAIBAAKCAQEA" + "SECRETKEYBODYLINE1234567890\n"
                    sys.stderr.write(
                        pem_header
                        + (pem_body * 6)
                        + pem_footer
                        + "AFTER_PEM_OK\n"
                    )
                sys.stderr.flush()
                return 2
            if mode == "perm_invalid_session":
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_init", "kind": "read"},
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                        ],
                    },
                })
                _trace({"perm_phase": "initialize", "reply": _read_msg()})
            if mode == "malformed_init":
                sys.stdout.write("{not-valid-json-init\n")
                sys.stdout.flush()
                return 0
            if mode == "timeout_init":
                time.sleep(30)
                return 0
            if mode == "bool_id_then_ok":
                _send({"jsonrpc": "2.0", "id": True, "result": {"protocolVersion": 999}})
            if mode == "jsonrpc_edge":
                # Agent->client request reusing req_id AND carrying a stray "result" key.
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "custom/ping",
                    "params": {},
                    "result": {"protocolVersion": 999},
                })
                ping_reply = _read_msg()
                _trace({"ping_reply": ping_reply})
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"loadSession": False},
                    },
                    "error": None,
                })
                continue
            proto_override = os.environ.get("FAKE_ACP_PROTO_VER")
            if proto_override == "__NON_DICT__":
                _send({"jsonrpc": "2.0", "id": req_id, "result": ["not-an-object"]})
                continue
            init_result: Dict[str, Any] = {
                "agentCapabilities": {"loadSession": False},
                "agentInfo": {"name": "fake-acp-agent", "version": "0.1.0"},
            }
            if proto_override is None:
                init_result["protocolVersion"] = 1
            elif proto_override == "__OMIT__":
                pass
            elif proto_override == "__TRUE__":
                init_result["protocolVersion"] = True
            elif proto_override == "__STR1__":
                init_result["protocolVersion"] = "1"
            else:
                init_result["protocolVersion"] = int(proto_override)
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": init_result,
            })
            continue

        if method == "session/new":
            if mode == "perm_invalid_session":
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_new", "kind": "read"},
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                        ],
                    },
                })
                _trace({"perm_phase": "session/new", "reply": _read_msg()})
            res: Dict[str, Any] = {"sessionId": session_id}
            if advertise_model:
                res["configOptions"] = [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gemini-default",
                        "options": [
                            {"value": "gemini-default", "name": "Gemini Default"},
                            {"value": "gemini-acp-pro", "name": "Gemini ACP Pro"},
                        ],
                    }
                ]
            if mode == "jsonrpc_edge":
                _send({"jsonrpc": "2.0", "id": req_id, "result": res, "error": None})
                continue
            _send({"jsonrpc": "2.0", "id": req_id, "result": res})
            if mode == "stall_after_session_new":
                # Simulate an agent that stops reading stdin immediately after session/new.
                time.sleep(30)
                return 0
            continue

        if method == "session/set_config_option":
            if mode == "perm_invalid_session":
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_cfg", "kind": "read"},
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                        ],
                    },
                })
                _trace({"perm_phase": "session/set_config_option", "reply": _read_msg()})
            if reject_model:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid model option"},
                })
            elif os.environ.get("FAKE_ACP_KEEP_MODEL") == "1":
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "configOptions": [
                            {"id": "model", "category": "model", "currentValue": "gemini-default"}
                        ]
                    },
                })
            elif os.environ.get("FAKE_ACP_BAD_CFG_RESULT") == "1":
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": None,
                    "error": None,
                })
            else:
                selected_model = str(params.get("value") or "")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}})
            continue

        if method == "session/prompt":
            if mode == "crash_prompt":
                _send_chunk(session_id, "partial before crash")
                sys.stderr.write("fake acp crashed mid-turn\n")
                sys.stderr.flush()
                return 3

            if mode == "malformed_json":
                _send_chunk(session_id, "before garbage")
                sys.stdout.write("<<<not json at all>>>\n")
                sys.stdout.flush()
                return 0

            if mode == "malformed_json_custom":
                raw_line = os.environ.get("FAKE_ACP_MALFORMED_LINE", "<<<bad>>>")
                sys.stdout.write(raw_line + "\n")
                sys.stdout.flush()
                return 0

            if mode == "perm_invalid_session":
                opts_inv = [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                ]
                inv_cases = [
                    ("wrong_sid", "sess_wrong_999", {"toolCallId": "tc_spoof", "kind": "read"}),
                    ("missing_sid", None, {"toolCallId": "tc_nosid", "kind": "read"}),
                    ("valid_sid", session_id, {"toolCallId": "tc_ok", "kind": "read"}),
                    # Reuse tc_spoof without kind: must fail closed because wrong_sid did not record it
                    ("spoof_followup", session_id, {"toolCallId": "tc_spoof"}),
                ]
                for label, sid_val, tc_obj in inv_cases:
                    srv_id = next_server_id
                    next_server_id += 1
                    p_obj: Dict[str, Any] = {"toolCall": tc_obj, "options": opts_inv}
                    if sid_val is not None:
                        p_obj["sessionId"] = sid_val
                    _send({
                        "jsonrpc": "2.0",
                        "id": srv_id,
                        "method": "session/request_permission",
                        "params": p_obj,
                    })
                    _trace({"perm_phase": label, "reply": _read_msg()})
                _send_chunk(session_id, "perm_invalid_session done")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "timeout":
                _send_chunk(session_id, "starting slow turn...")
                time.sleep(30)
                return 0

            if mode == "cancel_ack":
                _send_chunk(session_id, "working before cancel")
                # Wait for client's session/cancel notification
                while True:
                    cmsg = _read_msg()
                    if cmsg is None:
                        return 0
                    if cmsg.get("method") == "session/cancel":
                        _send({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"stopReason": "cancelled"},
                        })
                        break
                continue

            if mode == "oversized_line":
                nbytes = int(os.environ.get("FAKE_ACP_OVERSIZED_BYTES", "4096"))
                sys.stdout.write('{"jsonrpc":"2.0","pad":"' + ("A" * nbytes) + '"}\n')
                sys.stdout.flush()
                return 0

            if mode == "oversized_line_no_nl":
                nbytes = int(os.environ.get("FAKE_ACP_OVERSIZED_BYTES", "1024"))
                sys.stdout.write('{"jsonrpc":"2.0","pad":"' + ("A" * nbytes))
                sys.stdout.flush()
                time.sleep(30)
                return 0

            if mode == "lone_surrogate":
                sys.stdout.write(
                    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"'
                    + session_id
                    + '","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"before \\ud800 after \\udfff"}}}}\n'
                )
                sys.stdout.flush()
                sys.stdout.write(
                    '{"jsonrpc":"2.0","id":'
                    + json.dumps(req_id)
                    + ',"result":{"stopReason":"'
                    + stop_reason
                    + '","usage":{"note":"surr\\ud800"}}}\n'
                )
                sys.stdout.flush()
                continue

            if mode == "env_and_pgid":
                info: Dict[str, Any] = {
                    "pid": os.getpid(),
                    "mesh_run_id": os.environ.get("MESH_RUN_ID"),
                    "mesh_token": os.environ.get("MESH_TOKEN"),
                }
                if hasattr(os, "getpgid"):
                    info["pgid"] = os.getpgid(0)
                if hasattr(os, "getsid"):
                    info["sid"] = os.getsid(0)
                _send_chunk(session_id, json.dumps(info, sort_keys=True))
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "secret_redact_jsonl":
                mesh_tok = os.environ.get("FAKE_ACP_SECRET_VAL", "mesh-exact-token-9876543210")
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "rawInput": {
                                "api_key": "raw-api-key-should-not-leak",
                                "password": "raw-password-should-not-leak",
                                "authorization": "Bearer auth-header-secret-999",
                                "cookie": "session_cookie_secret_888",
                                "endpoint": "https://alice:urlpass_secret_777@example.com/repo",
                                f"key_with_{mesh_tok}": "val",
                            },
                        },
                    },
                })
                _send_chunk(
                    session_id,
                    f"url=https://bob:chunkpass_secret_666@example.com/x exact={mesh_tok}",
                )
                sys.stderr.write(
                    f"stderr_url=https://carol:errpass_secret_555@example.com/y exact={mesh_tok}\n"
                )
                sys.stderr.flush()
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "stopReason": stop_reason,
                        "usage": {
                            "inputTokens": 5,
                            "api_key": "usage-api-key-secret-444",
                        },
                    },
                })
                continue

            if mode == "oversized_chunks":
                count = int(os.environ.get("FAKE_ACP_CHUNK_COUNT", "40"))
                size = int(os.environ.get("FAKE_ACP_CHUNK_SIZE", "256"))
                for i in range(count):
                    _send_chunk(session_id, f"[{i:03d}]" + ("x" * size))
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"stopReason": stop_reason},
                })
                continue

            if mode == "rpc_error":
                err_msg = os.environ.get("FAKE_ACP_RPC_ERROR", "401 Unauthorized: token expired")
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": err_msg},
                })
                continue

            if mode == "unsupported_client_req":
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "fs/read_text_file",
                    "params": {"sessionId": session_id, "path": "/etc/passwd"},
                })
                reply = _read_msg()
                _send_chunk(session_id, json.dumps({"unsupported_reply": reply}, sort_keys=True))
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "secret_redact":
                _send_chunk(session_id, "token=sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "secret_split_chunks":
                mesh_tok = os.environ.get("FAKE_ACP_SECRET_VAL", "mesh-exact-token-9876543210")
                mid = len(mesh_tok) // 2
                _send_chunk(session_id, "lead sk-ant-")
                _send_chunk(session_id, "api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 mid ")
                _send_chunk(session_id, f"exact={mesh_tok[:mid]}")
                _send_chunk(session_id, f"{mesh_tok[mid:]}\n")
                _send_chunk(session_id, "url=https://alice:splitpass_")
                _send_chunk(session_id, "secret_999@example.com/repo tail")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "secret_split_thought_chunks":
                mesh_tok = os.environ.get("FAKE_ACP_SECRET_VAL", "mesh-exact-token-9876543210")
                mid = len(mesh_tok) // 2
                _send_thought_chunk(session_id, "thinking sk-ant-")
                _send_thought_chunk(session_id, "api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 ")
                _send_thought_chunk(session_id, f"exact={mesh_tok[:mid]}")
                _send_thought_chunk(session_id, f"{mesh_tok[mid:]}\n")
                _send_thought_chunk(session_id, "url=https://alice:thoughtpass_")
                _send_thought_chunk(session_id, "secret_999@example.com/repo end_thought")
                _send_chunk(session_id, "clean answer")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "slow_newline_free_chunks":
                delay_s = float(os.environ.get("FAKE_ACP_CHUNK_DELAY_S", "0.08"))
                _send_chunk(session_id, "hello ")
                time.sleep(delay_s)
                _send_chunk(session_id, "sk-ant-")
                time.sleep(delay_s)
                _send_chunk(session_id, "api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 ")
                time.sleep(delay_s)
                _send_chunk(session_id, "world")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "unicode_stream":
                _send_chunk(session_id, "hello \u2603 \U0001f680 \u4e2d\u6587\n")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "jsonrpc_edge":
                _send_chunk(session_id, "jsonrpc edge ok")
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"stopReason": stop_reason},
                    "error": None,
                })
                continue

            if mode == "grandchild_sigterm_ignore":
                pid_file = os.environ.get("FAKE_ACP_GRANDCHILD_PID_FILE", "")
                behavior = os.environ.get("FAKE_ACP_GRANDCHILD_BEHAVIOR", "exit_early")
                gc_code = (
                    "import os, signal, sys, time\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    f"p = {pid_file!r}\n"
                    "if p:\n"
                    "    with open(p, 'w', encoding='utf-8') as f:\n"
                    "        f.write(str(os.getpid()))\n"
                    "        f.flush()\n"
                    "time.sleep(30)\n"
                )
                # Inherit stdout/stderr so a leaked grandchild holds pipes open!
                subprocess.Popen([sys.executable, "-c", gc_code])
                # Wait briefly for grandchild to install SIG_IGN and write its PID file
                if pid_file:
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and not os.path.exists(pid_file):
                        time.sleep(0.01)
                if behavior == "exit_early":
                    _send_chunk(session_id, "grandchild spawned then child exits")
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                    return 0
                _send_chunk(session_id, "grandchild spawned then child sleeps")
                time.sleep(30)
                return 0

            if mode == "permission_via_update":
                in_path = os.environ.get("FAKE_ACP_PERM_PATH", "sub/a.py")
                out_path = os.environ.get("FAKE_ACP_OUTSIDE_PATH", "/etc/passwd")
                opts = [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                ]
                outcomes_u: List[Dict[str, Any]] = []

                # 1. read announced in tool_call, request_permission carries only toolCallId
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "tool_call", "toolCallId": "tc_ro", "kind": "read"},
                    },
                })
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_ro"},
                        "options": opts,
                    },
                })
                reply = _read_msg()
                outcomes_u.append({"id": "tc_ro", "reply": reply.get("result") if isinstance(reply, dict) else None})

                # 2. edit kind in tool_call, in-worktree diff in tool_call_update, null kind in request_permission
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {"sessionUpdate": "tool_call", "toolCallId": "tc_ed_ok", "kind": "edit"},
                    },
                })
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc_ed_ok",
                            "content": [{"type": "diff", "path": in_path, "newText": "ok"}],
                        },
                    },
                })
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_ed_ok", "kind": None},
                        "options": opts,
                    },
                })
                reply = _read_msg()
                outcomes_u.append({"id": "tc_ed_ok", "reply": reply.get("result") if isinstance(reply, dict) else None})

                # 3. edit with in-worktree locations + out-of-worktree content diff via tool_call_update
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc_ed_esc",
                            "kind": "edit",
                            "locations": [{"path": in_path}],
                        },
                    },
                })
                _send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc_ed_esc",
                            "content": [{"type": "diff", "path": out_path, "newText": "bad"}],
                        },
                    },
                })
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_ed_esc"},
                        "options": opts,
                    },
                })
                reply = _read_msg()
                outcomes_u.append({"id": "tc_ed_esc", "reply": reply.get("result") if isinstance(reply, dict) else None})

                # 4. unannounced toolCallId with no kind -> must fail closed
                srv_id = next_server_id
                next_server_id += 1
                _send({
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_unknown"},
                        "options": opts,
                    },
                })
                reply = _read_msg()
                outcomes_u.append({"id": "tc_unknown", "reply": reply.get("result") if isinstance(reply, dict) else None})

                _send_chunk(session_id, json.dumps({"outcomes": outcomes_u}, sort_keys=True))
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            if mode == "permission":
                raw_kinds = os.environ.get("FAKE_ACP_PERM_KINDS", "edit")
                kinds = [k for k in raw_kinds.split(",")]
                perm_path = os.environ.get("FAKE_ACP_PERM_PATH")
                no_reject = os.environ.get("FAKE_ACP_NO_REJECT_OPT") == "1"
                outcomes: List[Dict[str, Any]] = []
                for idx, kind in enumerate(kinds):
                    srv_id = next_server_id
                    next_server_id += 1
                    tool_call: Dict[str, Any] = {
                        "toolCallId": f"tc_{idx}",
                        "title": f"Tool {kind}",
                    }
                    if kind != "__OMIT__":
                        tool_call["kind"] = kind
                    if perm_path:
                        tool_call["locations"] = [{"path": perm_path}]
                    only_allow_always = os.environ.get("FAKE_ACP_ONLY_ALLOW_ALWAYS") == "1"
                    options: List[Dict[str, str]] = []
                    if not only_allow_always:
                        options.append({"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"})
                    options.append({"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"})
                    if not no_reject:
                        options.extend([
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                            {"optionId": "reject-always", "name": "Reject always", "kind": "reject_always"},
                        ])
                    _send({
                        "jsonrpc": "2.0",
                        "id": srv_id,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": session_id,
                            "toolCall": tool_call,
                            "options": options,
                        },
                    })
                    reply = _read_msg()
                    outcomes.append({
                        "kind": kind,
                        "reply": reply.get("result") if isinstance(reply, dict) else None,
                    })
                _send_chunk(session_id, json.dumps({"outcomes": outcomes}, sort_keys=True))
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": stop_reason}})
                continue

            # Default: happy path
            prompt_blocks = params.get("prompt") if isinstance(params.get("prompt"), list) else []
            prompt_txt = "".join(
                b.get("text", "") for b in prompt_blocks if isinstance(b, dict) and b.get("type") == "text"
            )
            _send_chunk(session_id, "Hello ")
            _send_chunk(session_id, f"from fake ACP! prompt={prompt_txt.strip()}")
            if selected_model:
                _send_chunk(session_id, f" model={selected_model}")
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "stopReason": stop_reason,
                    "usage": {"inputTokens": 12, "outputTokens": 7, "totalTokens": 19},
                },
            })
            continue

        # Unknown request
        if req_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown method {method}"},
            })


if __name__ == "__main__":
    sys.exit(main())
