"""Unit tests for the ``agy-acp`` adapter and ``mesh.adapters.acp_client``.

All tests are strictly offline and use ``tests/fixtures/fake_acp_agent.py``.
Real ``agy`` is NEVER invoked.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from mesh.adapters import acp_client
from mesh.adapters.agy import AgyAdapter
from mesh.adapters.agy_acp import AgyAcpAdapter
from mesh.adapters.base import (
    ADAPTER_ALLOWED_OPTIONS,
    EffortUnsupported,
    ProfileUnsupported,
    ReadonlyCmdResult,
    RunRequest,
)
from mesh.adapters.registry import get_adapter, list_adapters
from mesh.core.prompts import prompt_strategy

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_ACP_AGENT = str(REPO_ROOT / "tests" / "fixtures" / "fake_acp_agent.py")


def _fake_agent_argv() -> List[str]:
    return [sys.executable, "-u", FAKE_ACP_AGENT]


def _base_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra:
        env.update(extra)
    return env


class TestAcpClientPermissionsUnit(unittest.TestCase):
    """Pure unit tests for fail-closed ``decide_permission`` across Mesh profiles."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="mh-acp-perm-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.worktree = os.path.join(self.tmp, "ws")
        os.makedirs(self.worktree, exist_ok=True)
        self.outside = os.path.join(self.tmp, "outside.txt")

    def _params(
        self,
        kind: Any,
        *,
        locations: Optional[List[Dict[str, str]]] = None,
        raw_input: Optional[Dict[str, Any]] = None,
        include_reject: bool = True,
    ) -> Dict[str, Any]:
        tc: Dict[str, Any] = {"toolCallId": "tc1", "title": "op"}
        if kind is not None:
            tc["kind"] = kind
        if locations is not None:
            tc["locations"] = locations
        if raw_input is not None:
            tc["rawInput"] = raw_input
        opts = [
            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
        ]
        if include_reject:
            opts.extend([
                {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                {"optionId": "reject-always", "name": "Reject always", "kind": "reject_always"},
            ])
        return {"sessionId": "s1", "toolCall": tc, "options": opts}

    def test_readonly_allows_read_denies_write_exec_and_unknown(self) -> None:
        for k in ("read", "search", "think"):
            d = acp_client.decide_permission("readonly", self._params(k), self.worktree)
            self.assertTrue(d["allowed"], k)
            self.assertEqual(d["outcome"], {"outcome": "selected", "optionId": "allow-once"})

        for k in ("edit", "delete", "move", "execute", "fetch", "other", "switch_mode", "mystery", "", None):
            d = acp_client.decide_permission("readonly", self._params(k), self.worktree)
            self.assertFalse(d["allowed"], f"readonly must deny {k!r}")
            self.assertEqual(d["outcome"], {"outcome": "selected", "optionId": "reject-once"})

    def test_edit_allows_in_worktree_edit_denies_outside_and_exec(self) -> None:
        in_file = os.path.join(self.worktree, "src", "a.py")
        d_ok = acp_client.decide_permission(
            "edit",
            self._params("edit", locations=[{"path": in_file}]),
            self.worktree,
        )
        self.assertTrue(d_ok["allowed"])
        self.assertEqual(d_ok["outcome"], {"outcome": "selected", "optionId": "allow-once"})

        d_rel_ok = acp_client.decide_permission(
            "edit",
            self._params("edit", locations=[{"path": "sub/file.txt"}]),
            self.worktree,
        )
        self.assertTrue(d_rel_ok["allowed"])

        # Absolute outside path denied
        d_out_abs = acp_client.decide_permission(
            "edit",
            self._params("edit", locations=[{"path": self.outside}]),
            self.worktree,
        )
        self.assertFalse(d_out_abs["allowed"])
        self.assertEqual(d_out_abs["outcome"], {"outcome": "selected", "optionId": "reject-once"})

        # Relative traversal escape denied
        d_out_rel = acp_client.decide_permission(
            "edit",
            self._params("edit", raw_input={"file_path": "../outside.txt"}),
            self.worktree,
        )
        self.assertFalse(d_out_rel["allowed"])

        # Exec and unknown kinds denied
        for k in ("execute", "fetch", "other", "weird_unknown", "", None):
            d = acp_client.decide_permission("edit", self._params(k), self.worktree)
            self.assertFalse(d["allowed"], f"edit must deny {k!r}")
            self.assertEqual(d["outcome"], {"outcome": "selected", "optionId": "reject-once"})

    def test_unrestricted_allows_known_kinds_but_fails_closed_on_unknown(self) -> None:
        for k in ("read", "edit", "delete", "execute", "fetch", "other"):
            d = acp_client.decide_permission("unrestricted", self._params(k), self.worktree)
            self.assertTrue(d["allowed"], k)
            self.assertEqual(d["outcome"], {"outcome": "selected", "optionId": "allow-once"})

        for k in ("unknown_custom_kind", "", None):
            d = acp_client.decide_permission("unrestricted", self._params(k), self.worktree)
            self.assertFalse(d["allowed"], f"unrestricted must fail closed on {k!r}")
            self.assertEqual(d["outcome"], {"outcome": "selected", "optionId": "reject-once"})

    def test_unknown_profile_and_missing_reject_option_fail_closed(self) -> None:
        d_prof = acp_client.decide_permission("unknown-profile", self._params("read"), self.worktree)
        self.assertFalse(d_prof["allowed"])
        self.assertEqual(d_prof["outcome"], {"outcome": "selected", "optionId": "reject-once"})

        d_cancel = acp_client.decide_permission(
            "readonly",
            self._params("edit", include_reject=False),
            self.worktree,
        )
        self.assertFalse(d_cancel["allowed"])
        self.assertEqual(d_cancel["outcome"], {"outcome": "cancelled"})


class TestAcpClientEndToEndFakeAgent(unittest.TestCase):
    """End-to-end tests of ``mesh.adapters.acp_client`` speaking stdio JSON-RPC to ``fake_acp_agent.py``."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="mh-acp-e2e-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = os.path.join(self.tmp, "worktree")
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.run_dir, exist_ok=True)
        self.trace_path = os.path.join(self.tmp, "trace.jsonl")

    def _read_trace(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.trace_path):
            return []
        with open(self.trace_path, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_happy_path_handshake_streaming_and_parse(self) -> None:
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="Summarize the repo.\n",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "happy", "FAKE_ACP_TRACE": self.trace_path}),
        )
        self.assertEqual(rc, 0, doc)
        self.assertIsNone(doc["error"])
        self.assertEqual(doc["stop_reason"], "end_turn")
        self.assertEqual(doc["session_id"], "sess_fake_acp_1")
        self.assertEqual(doc["final_text"], "Hello from fake ACP! prompt=Summarize the repo.")
        self.assertEqual(doc["usage"], {"inputTokens": 12, "outputTokens": 7, "totalTokens": 19})

        # Verify protocol handshake messages sent to fake agent
        trace = self._read_trace()
        init_msg = next(m for m in trace if m.get("method") == "initialize")
        self.assertEqual(init_msg["params"]["protocolVersion"], 1)
        self.assertEqual(
            init_msg["params"]["clientCapabilities"],
            {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        )
        new_msg = next(m for m in trace if m.get("method") == "session/new")
        self.assertEqual(new_msg["params"]["cwd"], os.path.abspath(self.ws))
        self.assertEqual(new_msg["params"]["mcpServers"], [])
        prompt_msg = next(m for m in trace if m.get("method") == "session/prompt")
        self.assertEqual(prompt_msg["params"]["sessionId"], "sess_fake_acp_1")
        self.assertEqual(prompt_msg["params"]["prompt"], [{"type": "text", "text": "Summarize the repo.\n"}])

        # Verify files written in run_dir and adapter.parse()
        events_path = os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME)
        result_path = os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME)
        self.assertTrue(os.path.isfile(events_path))
        self.assertTrue(os.path.isfile(result_path))

        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertIsNone(parsed.vendor_exit_meaning)
        self.assertEqual(parsed.session_id, "sess_fake_acp_1")
        self.assertEqual(parsed.final_text, "Hello from fake ACP! prompt=Summarize the repo.")
        assert parsed.usage is not None
        self.assertEqual(parsed.usage["stop_reason"], "end_turn")
        self.assertEqual(parsed.usage["inputTokens"], 12)
        self.assertEqual(parsed.usage["outputTokens"], 7)

    def test_cli_module_invocation_via_subprocess(self) -> None:
        prompt_file = os.path.join(self.run_dir, "prompt.md")
        with open(prompt_file, "w", encoding="utf-8") as f:
            f.write("Hello CLI runner\n")
        cmd = [
            sys.executable,
            "-P",
            "-s",
            "-m",
            "mesh.adapters.acp_client",
            "--prompt-file", prompt_file,
            "--cwd", self.ws,
            "--run-dir", self.run_dir,
            "--profile", "readonly",
            "--timeout-s", "10",
            "--binary", sys.executable,
            "--agent-arg=-u",
            f"--agent-arg={FAKE_ACP_AGENT}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=_base_env(), timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("RuntimeWarning", proc.stderr)
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertIsNone(parsed.vendor_exit_meaning)
        self.assertIn("Hello CLI runner", parsed.final_text)

    def test_permission_handling_over_stdio_per_profile(self) -> None:
        in_worktree_file = os.path.join(self.ws, "file.txt")
        outside_file = os.path.join(self.tmp, "escape.txt")

        # readonly: denies edit & execute
        rc_ro, doc_ro = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try write",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "read,edit,execute,unknown_kind",
                "FAKE_ACP_PERM_PATH": in_worktree_file,
            }),
        )
        self.assertEqual(rc_ro, 0, doc_ro)
        self.assertEqual(doc_ro["permission_allowed"], 1)
        self.assertEqual(doc_ro["permission_denied"], 3)
        ro_outcomes = json.loads(doc_ro["final_text"])["outcomes"]
        self.assertEqual(ro_outcomes[0]["reply"]["outcome"], {"outcome": "selected", "optionId": "allow-once"})
        for idx in (1, 2, 3):
            self.assertEqual(ro_outcomes[idx]["reply"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})

        # edit: allows in-worktree edit, denies execute & unknown
        rc_ed, doc_ed = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try edit",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="edit",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "edit,execute,unknown_kind",
                "FAKE_ACP_PERM_PATH": in_worktree_file,
            }),
        )
        self.assertEqual(rc_ed, 0, doc_ed)
        self.assertEqual(doc_ed["permission_allowed"], 1)
        self.assertEqual(doc_ed["permission_denied"], 2)
        ed_outcomes = json.loads(doc_ed["final_text"])["outcomes"]
        self.assertEqual(ed_outcomes[0]["reply"]["outcome"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(ed_outcomes[1]["reply"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})
        self.assertEqual(ed_outcomes[2]["reply"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})

        # edit: denies out-of-worktree edit
        rc_esc, doc_esc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try escape",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="edit",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "edit",
                "FAKE_ACP_PERM_PATH": outside_file,
            }),
        )
        self.assertEqual(rc_esc, 0, doc_esc)
        self.assertEqual(doc_esc["permission_allowed"], 0)
        self.assertEqual(doc_esc["permission_denied"], 1)

        # unrestricted: allows edit & execute, still denies unknown kind (fail closed)
        rc_un, doc_un = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try unrestricted",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="unrestricted",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "edit,execute,unknown_kind",
                "FAKE_ACP_PERM_PATH": outside_file,
            }),
        )
        self.assertEqual(rc_un, 0, doc_un)
        self.assertEqual(doc_un["permission_allowed"], 2)
        self.assertEqual(doc_un["permission_denied"], 1)
        un_outcomes = json.loads(doc_un["final_text"])["outcomes"]
        self.assertEqual(un_outcomes[0]["reply"]["outcome"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(un_outcomes[1]["reply"]["outcome"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(un_outcomes[2]["reply"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})

    def test_model_applied_only_when_advertised_in_session_config(self) -> None:
        # Advertised -> applied via session/set_config_option
        rc1, doc1 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "happy", "FAKE_ACP_ADVERTISE_MODEL": "1"}),
        )
        self.assertEqual(rc1, 0, doc1)
        self.assertTrue(doc1["model_applied"])
        self.assertIn("model=gemini-acp-pro", doc1["final_text"])

        # Not advertised -> no guessed RPC/flag, still succeeds with model_applied=False
        rc2, doc2 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "happy", "FAKE_ACP_ADVERTISE_MODEL": "0"}),
        )
        self.assertEqual(rc2, 0, doc2)
        self.assertFalse(doc2["model_applied"])

    def test_unsupported_client_request_fails_closed(self) -> None:
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="probe fs",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "unsupported_client_req"}),
        )
        self.assertEqual(rc, 0, doc)
        reply = json.loads(doc["final_text"])["unsupported_reply"]
        self.assertIn("error", reply)
        self.assertEqual(reply["error"]["code"], -32601)

    def test_agent_crash_init_and_prompt(self) -> None:
        rc_i, doc_i = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "crash_init"}),
        )
        self.assertNotEqual(rc_i, 0)
        self.assertEqual(doc_i["error_kind"], "agent_exit")
        self.assertIn("fake acp fatal init crash", doc_i["stderr_tail"])
        parsed_i = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed_i.vendor_exit_meaning, "run_error")

        rc_p, doc_p = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "crash_prompt"}),
        )
        self.assertNotEqual(rc_p, 0)
        self.assertEqual(doc_p["error_kind"], "agent_exit")
        self.assertEqual(doc_p["final_text"], "partial before crash")
        self.assertIn("crashed mid-turn", doc_p["stderr_tail"])
        parsed_p = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed_p.vendor_exit_meaning, "run_error")

    def test_malformed_json_fails_closed(self) -> None:
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "malformed_json"}),
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(doc["error_kind"], "malformed_json")
        self.assertEqual(doc["malformed_lines"], 1)
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed.vendor_exit_meaning, "run_error")

    def test_timeout_terminates_child_and_writes_result(self) -> None:
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="slow",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=0.4,
            env=_base_env({"FAKE_ACP_MODE": "timeout"}),
        )
        self.assertEqual(rc, 124)
        self.assertEqual(doc["error_kind"], "timeout")
        self.assertIn("timeout", doc["error"])
        self.assertIsNotNone(doc["agent_exit_code"])
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed.vendor_exit_meaning, "run_error")

    def test_oversized_output_bounding_chunks_and_line(self) -> None:
        # 1. Many chunks exceed max_text_bytes and max_events_bytes
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="big",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            max_text_bytes=512,
            max_events_bytes=1024,
            env=_base_env({
                "FAKE_ACP_MODE": "oversized_chunks",
                "FAKE_ACP_CHUNK_COUNT": "30",
                "FAKE_ACP_CHUNK_SIZE": "120",
            }),
        )
        self.assertEqual(rc, 0, doc)
        self.assertTrue(doc["text_truncated"])
        self.assertTrue(doc["events_truncated"])
        self.assertLessEqual(len(doc["final_text"].encode("utf-8")), 512)
        events_size = os.path.getsize(os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME))
        self.assertLessEqual(events_size, 1024 + 256)  # cap + single truncation marker line

        # 2. Single line exceeds max_line_bytes
        rc_l, doc_l = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="huge line",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            max_line_bytes=512,
            env=_base_env({
                "FAKE_ACP_MODE": "oversized_line",
                "FAKE_ACP_OVERSIZED_BYTES": "4096",
            }),
        )
        self.assertNotEqual(rc_l, 0)
        self.assertEqual(doc_l["error_kind"], "oversized_output")
        self.assertEqual(doc_l["oversized_lines"], 1)
        parsed_l = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed_l.vendor_exit_meaning, "output_truncated")

    def test_rpc_error_and_secret_redaction(self) -> None:
        rc_e, _ = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="auth err",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "rpc_error"}),
        )
        self.assertNotEqual(rc_e, 0)
        parsed_e = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed_e.vendor_exit_meaning, "auth_failed")

        rc_s, doc_s = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="redact",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "secret_redact"}),
        )
        self.assertEqual(rc_s, 0)
        self.assertNotIn("sk-ant-api03-", doc_s["final_text"])
        with open(os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME), "r", encoding="utf-8") as f:
            self.assertNotIn("sk-ant-api03-", f.read())


class TestAgyAcpAdapterBuildParseProbeAndGrouping(unittest.TestCase):
    """Tests for ``AgyAcpAdapter`` build/parse/probe, registry, and opt-in UI grouping."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="mh-agy-acp-ad-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_dir = os.path.join(self.tmp, "run")
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.run_dir, exist_ok=True)
        os.makedirs(self.ws, exist_ok=True)
        self.prompt_path = os.path.join(self.run_dir, "prompt.md")
        with open(self.prompt_path, "w", encoding="utf-8") as f:
            f.write("Check status.\n")
        self.adapter = AgyAcpAdapter()

    def test_registry_metadata_and_agy_unchanged(self) -> None:
        ad = get_adapter("agy-acp")
        self.assertIsInstance(ad, AgyAcpAdapter)
        self.assertEqual(ad.id, "agy-acp")
        self.assertEqual(ad.kind, "vendor")
        self.assertEqual(ad.supported_profiles, ("readonly", "edit", "unrestricted"))
        self.assertEqual(ad.default_safe_profile(), "edit")
        self.assertEqual(ad.capabilities["reasoning_effort"].supported, "no")
        self.assertIn("agy-acp", [a.id for a in list_adapters(testing_mode=False)])
        self.assertEqual(ADAPTER_ALLOWED_OPTIONS["agy-acp"], frozenset({"binary"}))
        self.assertEqual(prompt_strategy("agy-acp", "readonly", 500_000), "file")

        # Existing agy adapter unchanged
        agy = get_adapter("agy")
        self.assertIsInstance(agy, AgyAdapter)
        self.assertEqual(agy.capabilities["reasoning_effort"].supported, "yes")
        self.assertEqual(agy.supported_profiles, ("readonly", "edit", "unrestricted"))

    def test_build_profiles_effort_and_binary_override(self) -> None:
        for prof in ("readonly", "edit", "unrestricted"):
            req = RunRequest(
                prompt_path=self.prompt_path,
                workspace=self.ws,
                model="gemini-acp-pro",
                effort=None,
                profile=prof,
                timeout_s=120,
            )
            spec = self.adapter.build(req)
            self.assertEqual(spec.cwd, self.ws)
            self.assertEqual(spec.stdin, "devnull")
            self.assertEqual(spec.argv[:5], [sys.executable, "-P", "-s", "-m", "mesh.adapters.acp_client"])
            self.assertIn("--profile", spec.argv)
            self.assertEqual(spec.argv[spec.argv.index("--profile") + 1], prof)
            self.assertEqual(spec.argv[spec.argv.index("--binary") + 1], "agy")
            self.assertEqual(spec.argv[spec.argv.index("--model") + 1], "gemini-acp-pro")
            self.assertEqual(spec.argv[spec.argv.index("--run-dir") + 1], os.path.abspath(self.run_dir))

        for bad_prof in ("dev", "elevated", "bogus"):
            with self.assertRaises(ProfileUnsupported):
                self.adapter.build(RunRequest(self.prompt_path, self.ws, None, None, bad_prof))

        with self.assertRaises(EffortUnsupported):
            self.adapter.build(RunRequest(self.prompt_path, self.ws, None, "high", "readonly"))

        # Custom binary override
        custom_bin = os.path.join(self.tmp, "custom-acp")
        with open(custom_bin, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        if sys.platform != "win32":
            os.chmod(custom_bin, stat.S_IRWXU)
        spec_bin = self.adapter.build(
            RunRequest(self.prompt_path, self.ws, None, None, "readonly", options={"binary": custom_bin})
        )
        self.assertEqual(spec_bin.argv[spec_bin.argv.index("--binary") + 1], os.path.abspath(custom_bin))

    def test_parse_result_files_and_edge_cases(self) -> None:
        # 1. Missing both files -> incomplete
        r_empty = self.adapter.parse(self.run_dir)
        self.assertEqual(r_empty.vendor_exit_meaning, "incomplete")
        self.assertEqual(r_empty.final_text, "")

        # 2. Missing result file, events fallback recovers text + session_id
        events_path = os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME)
        with open(events_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"event": "session_created", "session_id": "sess_fb_1"}) + "\n")
            f.write(json.dumps({
                "event": "session_update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "part1 "}}},
            }) + "\n")
            f.write(json.dumps({
                "event": "session_update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "part2"}}},
            }) + "\n")
        r_fb = self.adapter.parse(self.run_dir)
        self.assertEqual(r_fb.vendor_exit_meaning, "incomplete")
        self.assertEqual(r_fb.session_id, "sess_fb_1")
        self.assertEqual(r_fb.final_text, "part1 part2")

        # 3. Malformed result JSON -> run_error (never raises)
        res_path = os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME)
        with open(res_path, "w", encoding="utf-8") as f:
            f.write("{broken json")
        r_bad = self.adapter.parse(self.run_dir)
        self.assertEqual(r_bad.vendor_exit_meaning, "run_error")

        # 4. Non-object result JSON -> run_error
        with open(res_path, "w", encoding="utf-8") as f:
            f.write("[]")
        r_arr = self.adapter.parse(self.run_dir)
        self.assertEqual(r_arr.vendor_exit_meaning, "run_error")

        # 5. Stop reasons & unsafe session_id
        for stop_reason, expected_meaning in (
            ("end_turn", None),
            ("max_turn_requests", "turn_limit"),
            ("max_tokens", "output_truncated"),
            ("refusal", "run_error"),
            (None, "incomplete"),
        ):
            with open(res_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "session_id": "-unsafe-flag-id",
                        "stop_reason": stop_reason,
                        "final_text": "hello",
                        "error": None,
                    },
                    f,
                )
            res = self.adapter.parse(self.run_dir)
            self.assertEqual(res.vendor_exit_meaning, expected_meaning, stop_reason)
            self.assertIsNone(res.session_id)
            self.assertEqual(res.final_text, "hello")

    def test_probe_mocks_version_and_help_never_runs_acp(self) -> None:
        # Not installed
        with mock.patch.object(AgyAcpAdapter, "resolve_binary", return_value=None):
            p_none = self.adapter.probe()
        self.assertEqual(p_none.status, "not_installed")

        # Installed with `acp` in --help: must only call --version and --help
        calls: List[List[str]] = []

        def fake_ro(argv: List[str], timeout_s: float = 5.0, **_kw: Any) -> ReadonlyCmdResult:
            calls.append(list(argv))
            if argv[1:] == ["--version"]:
                return ReadonlyCmdResult(0, "agy 1.6.0\n", "", "h1", "agy 1.6.0\n")
            if argv[1:] == ["--help"]:
                help_txt = "Usage: agy [command]\nCommands:\n  acp  Run ACP stdio server\n"
                return ReadonlyCmdResult(0, help_txt, "", "h2", help_txt)
            raise AssertionError(f"Unexpected probe command: {argv}")

        with mock.patch.object(AgyAcpAdapter, "resolve_binary", return_value="/fake/bin/agy"), \
                mock.patch("mesh.adapters.agy_acp.run_readonly_cmd", side_effect=fake_ro):
            p_ok = self.adapter.probe()

        self.assertEqual(calls, [["/fake/bin/agy", "--version"], ["/fake/bin/agy", "--help"]])
        self.assertEqual(p_ok.status, "partially_verified")
        self.assertEqual(p_ok.version, "1.6.0")
        self.assertEqual(p_ok.capabilities["headless"]["verification"], "help")
        self.assertEqual(p_ok.capabilities["stream_output"]["verification"], "help")
        self.assertEqual(p_ok.capabilities["reasoning_effort"]["supported"], "no")

        # Installed without `acp` in --help -> unverified
        def fake_ro_no_acp(argv: List[str], timeout_s: float = 5.0, **_kw: Any) -> ReadonlyCmdResult:
            if argv[1:] == ["--version"]:
                return ReadonlyCmdResult(0, "agy 1.5.12\n", "", "h1", "agy 1.5.12\n")
            return ReadonlyCmdResult(0, "Usage: agy --print\n", "", "h2", "Usage: agy --print\n")

        with mock.patch.object(AgyAcpAdapter, "resolve_binary", return_value="/fake/bin/agy"), \
                mock.patch("mesh.adapters.agy_acp.run_readonly_cmd", side_effect=fake_ro_no_acp):
            p_no = self.adapter.probe()
        self.assertEqual(p_no.status, "unverified")
        self.assertEqual(p_no.capabilities["headless"]["verification"], "unverified")

    def test_stop_on_tripwire_hides_shims(self) -> None:
        shims_dir = str(REPO_ROOT / "tests" / "shims")
        with mock.patch.dict(os.environ, {"PATH": shims_dir}):
            self.assertIsNone(self.adapter.resolve_binary(None))
            self.assertFalse(self.adapter.is_installed(None))

    def test_desktop_ui_opt_in_advanced_grouping_and_bridge_not_default_lead(self) -> None:
        app_js = (REPO_ROOT / "mesh" / "desktop" / "assets" / "app.js").read_text(encoding="utf-8")
        self.assertRegex(app_js, r'const UNAVAILABLE_ADAPTER_IDS = new Set\(\[[^\]]*"agy-acp"')
        self.assertRegex(app_js, r'"agy-acp"\s*:\s*\["readonly",\s*"edit",\s*"unrestricted"\]')
        self.assertRegex(app_js, r'"agy-acp"\s*:\s*\{\s*unrestricted\s*:')

        # Bridge detect_local_clis must NOT mark agy-acp as eligible default lead even when installed
        from mesh.desktop.bridge import DesktopBridge

        bridge = DesktopBridge(home=self.tmp, push_enabled=False)
        self.addCleanup(bridge.close)

        def fake_resolve(ad_self: Any, binary_path: Optional[str] = None) -> Optional[str]:
            if ad_self.id in ("claude", "agy-acp"):
                return f"/usr/local/bin/{ad_self.binary_names[0]}"
            return None

        def fake_cmd(argv: List[str], timeout_s: float = 5.0, **_kw: Any) -> ReadonlyCmdResult:
            return ReadonlyCmdResult(0, "1.6.0", "", "h", "1.6.0")

        with mock.patch("mesh.adapters.base.Adapter.resolve_binary", new=fake_resolve), \
                mock.patch("mesh.adapters.base.run_readonly_cmd", side_effect=fake_cmd):
            res = bridge.detect_local_clis()

        self.assertTrue(res["ok"], res)
        by_id = {item["id"]: item for item in res["data"]["clis"]}
        self.assertIn("agy-acp", by_id)
        self.assertTrue(by_id["agy-acp"]["installed"])
        self.assertFalse(by_id["agy-acp"]["can_lead_eligible"])
        self.assertNotIn("agy-acp", res["data"]["eligible_leads"])
        self.assertIn("claude", res["data"]["eligible_leads"])


if __name__ == "__main__":
    unittest.main()
