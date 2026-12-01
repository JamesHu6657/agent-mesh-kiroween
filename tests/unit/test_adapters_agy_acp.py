"""Unit tests for the ``agy-acp`` adapter and ``mesh.adapters.acp_client``.

All tests are strictly offline and use ``tests/fixtures/fake_acp_agent.py``.
Real ``agy`` is NEVER invoked.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from mesh.adapters import acp_client
from mesh.adapters.agy import AgyAdapter
from mesh.adapters.agy_acp import AgyAcpAdapter, _scan_events_fallback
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
        content: Optional[Any] = None,
        include_reject: bool = True,
    ) -> Dict[str, Any]:
        tc: Dict[str, Any] = {"toolCallId": "tc1", "title": "op"}
        if kind is not None:
            tc["kind"] = kind
        if locations is not None:
            tc["locations"] = locations
        if raw_input is not None:
            tc["rawInput"] = raw_input
        if content is not None:
            tc["content"] = content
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

        # Relative traversal escape and in-worktree '..' segments denied
        for trav_p in ("../outside.txt", "sub/../a.py", os.path.join(self.worktree, "sub", "..", "a.py")):
            d_trav = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": trav_p}]),
                self.worktree,
            )
            self.assertFalse(d_trav["allowed"], f"traversal path {trav_p!r} must be denied")

        # Move, delete, exec, fetch, other, and unknown kinds denied in edit
        for k in ("move", "delete", "execute", "fetch", "other", "switch_mode", "weird_unknown", "", None):
            d = acp_client.decide_permission(
                "edit",
                self._params(k, locations=[{"path": in_file}]),
                self.worktree,
            )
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

    def test_edit_profile_requires_structured_paths_and_denies_raw_input_mismatches(self) -> None:
        in_file = os.path.join(self.worktree, "src", "ok.py")
        other_in_file = os.path.join(self.worktree, "src", "other.py")

        # Missing structured paths on edit MUST fail closed
        d_missing = acp_client.decide_permission("edit", self._params("edit"), self.worktree)
        self.assertFalse(d_missing["allowed"])
        self.assertIn("missing structured target paths", d_missing["reason"])

        d_empty = acp_client.decide_permission(
            "edit",
            self._params("edit", locations=[], raw_input={}),
            self.worktree,
        )
        self.assertFalse(d_empty["allowed"])

        # rawInput-only edits (without structured locations or diff content) MUST be denied
        for raw_only in (
            {"filePath": in_file},
            {"path": "src/ok.py"},
            {"files": [{"filePath": "sub/a.py"}]},
            {"edits": [{"path": in_file, "newText": "ok"}]},
        ):
            d_raw_only = acp_client.decide_permission(
                "edit",
                self._params("edit", raw_input=raw_only),
                self.worktree,
            )
            self.assertFalse(d_raw_only["allowed"], f"rawInput-only {raw_only!r} must be denied")

        # Structured in-worktree edit + matching rawInput path key -> ALLOWED;
        # mismatching (even in-worktree) or outside path key -> DENIED
        for key in ("filePath", "targetPath", "oldPath", "newPath", "destinationPath"):
            d_match_abs = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], raw_input={key: in_file}),
                self.worktree,
            )
            self.assertTrue(d_match_abs["allowed"], f"{key} matching structured abs path should be allowed")

            d_match_rel = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], raw_input={key: "src/ok.py"}),
                self.worktree,
            )
            self.assertTrue(d_match_rel["allowed"], f"{key} matching structured rel path should be allowed")

            d_mismatch = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], raw_input={key: other_in_file}),
                self.worktree,
            )
            self.assertFalse(d_mismatch["allowed"], f"{key} pointing to undeclared path must be denied")

            d_out = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], raw_input={key: self.outside}),
                self.worktree,
            )
            self.assertFalse(d_out["allowed"], f"{key} outside worktree must be denied")

        # Dict entries inside rawInput.files / paths must match structured paths
        d_dict_in = acp_client.decide_permission(
            "edit",
            self._params("edit", locations=[{"path": "sub/a.py"}], raw_input={"files": [{"filePath": "sub/a.py"}]}),
            self.worktree,
        )
        self.assertTrue(d_dict_in["allowed"])

        d_dict_out = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                locations=[{"path": "sub/a.py"}],
                raw_input={"files": [{"filePath": "sub/a.py"}, {"targetPath": self.outside}]},
            ),
            self.worktree,
        )
        self.assertFalse(d_dict_out["allowed"])

        # Malformed / non-string values on structured or rawInput path fields fail closed
        for bad_kwargs in (
            {"locations": [{"path": in_file}], "raw_input": {"filePath": 123}},
            {"locations": [{"path": in_file}], "raw_input": {"paths": "not-a-list"}},
            {"locations": [{"path": in_file}], "raw_input": {"files": [{"unknownKey": "sub/a.py"}]}},
            {"locations": ["not-a-dict"]},  # type: ignore[list-item]
            {"locations": [{"filePath": in_file}]},
            {"locations": [{"path": in_file}], "raw_input": {"newPath": ["bad"]}},
            {"locations": [{"path": in_file}], "raw_input": ["/etc/passwd"]},  # type: ignore[arg-type]
        ):
            d_bad = acp_client.decide_permission(
                "edit",
                self._params("edit", **bad_kwargs),
                self.worktree,
            )
            self.assertFalse(d_bad["allowed"], f"malformed payload {bad_kwargs!r} must fail closed")

    def test_edit_profile_structured_content_diff_and_nested_raw_input(self) -> None:
        in_file = os.path.join(self.worktree, "src", "ok.py")
        other_in_file = os.path.join(self.worktree, "src", "other.py")

        # 1. content diff block pointing outside worktree alongside in-worktree locations -> DENIED
        d_diff_esc = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                locations=[{"path": in_file}],
                content=[{"type": "diff", "path": self.outside, "oldText": "a", "newText": "b"}],
            ),
            self.worktree,
        )
        self.assertFalse(d_diff_esc["allowed"])

        # content diff block inside worktree alone -> ALLOWED
        d_diff_ok = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                content=[{"type": "diff", "path": in_file, "newText": "ok"}],
            ),
            self.worktree,
        )
        self.assertTrue(d_diff_ok["allowed"])

        # Valid non-diff content + in-worktree locations -> ALLOWED
        d_nondiff_ok = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                locations=[{"path": in_file}],
                content=[
                    {"type": "content", "content": {"type": "text", "text": "applied"}},
                    {"type": "terminal", "terminalId": "t1"},
                ],
            ),
            self.worktree,
        )
        self.assertTrue(d_nondiff_ok["allowed"])

        # Malformed content (non-list, non-dict entry, missing type, diff missing/non-str path) -> DENIED
        for bad_content in (
            "not-a-list",
            {"type": "diff", "path": in_file},
            ["/etc/passwd"],
            [{"path": in_file}],
            [{"type": "diff", "newText": "x"}],
            [{"type": "diff", "path": 123, "newText": "x"}],
            [{"type": "diff", "path": None, "newText": "x"}],
        ):
            d_bad_c = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], content=bad_content),
                self.worktree,
            )
            self.assertFalse(d_bad_c["allowed"], f"malformed content {bad_content!r} must fail closed")

        # 2. Nested edit containers (edits/changes/operations) fail closed on non-list and non-dict items
        for bad_nested in (
            {"changes": {self.outside: [{"newText": "x"}]}},
            {"edits": [self.outside]},
            {"operations": [123]},
            {"edits": "not-a-list"},
        ):
            d_bad_n = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_file}], raw_input=bad_nested),
                self.worktree,
            )
            self.assertFalse(d_bad_n["allowed"], f"malformed nested edit {bad_nested!r} must fail closed")

        # Nested edits matching structured locations -> ALLOWED; mismatching or outside -> DENIED
        self.assertTrue(
            acp_client.decide_permission(
                "edit",
                self._params(
                    "edit",
                    locations=[{"path": in_file}],
                    raw_input={"edits": [{"path": in_file, "newText": "ok"}]},
                ),
                self.worktree,
            )["allowed"]
        )
        for bad_edit_path in (other_in_file, self.outside):
            self.assertFalse(
                acp_client.decide_permission(
                    "edit",
                    self._params(
                        "edit",
                        locations=[{"path": in_file}],
                        raw_input={"edits": [{"path": bad_edit_path, "newText": "bad"}]},
                    ),
                    self.worktree,
                )["allowed"],
                f"undeclared nested edit path {bad_edit_path!r} must be denied",
            )

    def test_edit_profile_denies_move_delete_plural_keys_newname_and_symlinks(self) -> None:
        # Review5: stop guessing paths from free-form rawInput.
        in_a = os.path.join(self.worktree, "src", "a.py")
        in_b = os.path.join(self.worktree, "src", "b.py")
        sub_dir = os.path.join(self.worktree, "sub")
        outside_dir = os.path.join(self.tmp, "outside_dir")
        os.makedirs(sub_dir, exist_ok=True)
        os.makedirs(outside_dir, exist_ok=True)
        sub_a = os.path.join(sub_dir, "a.py")

        # 1. move / rename and delete are ALWAYS denied under edit profile (even with in-worktree structured paths)
        for denied_kind in ("move", "delete"):
            for tc_kwargs in (
                {"locations": [{"path": in_a}]},
                {"locations": [{"path": in_a}, {"path": in_b}]},
                {"locations": [{"path": in_a}], "raw_input": {"from": in_a, "to": in_b}},
                {"raw_input": {"oldPath": in_a, "newName": "renamed.py"}},
                {"raw_input": {"source_file": in_a, "dest_file": in_b}},
                {"content": [{"type": "diff", "path": in_a, "newText": "x"}]},
            ):
                d = acp_client.decide_permission("edit", self._params(denied_kind, **tc_kwargs), self.worktree)
                self.assertFalse(d["allowed"], f"{denied_kind} {tc_kwargs!r} must be denied in edit")

        # 2. Plural dynamic path keys in rawInput whose values are not among structured paths -> DENIED
        for plural_key in (
            "deleteFiles",
            "removePaths",
            "sourcePaths",
            "destFiles",
            "targetUris",
            "extraPaths",
            "affectedFiles",
            "extraDirs",
            "targetDirectories",
            "backupFolders",
            "fileNames",
            "extraLocations",
        ):
            for bad_val in ([self.outside], [in_b], self.outside, 123):
                d_pl = acp_client.decide_permission(
                    "edit",
                    self._params("edit", locations=[{"path": in_a}], raw_input={plural_key: bad_val}),
                    self.worktree,
                )
                self.assertFalse(d_pl["allowed"], f"{plural_key}={bad_val!r} must be denied")

        # Nested dict containing plural path key -> DENIED
        d_nested_pl = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                locations=[{"path": in_a}],
                raw_input={"options": {"deleteFiles": [self.outside]}},
            ),
            self.worktree,
        )
        self.assertFalse(d_nested_pl["allowed"])

        # 3. newName / destName / targetName traversal or mismatch -> DENIED
        for name_key in ("newName", "destName", "destinationName", "targetName", "oldName", "sourceName"):
            for bad_name in ("../outside.py", "escape/pwn.py", "renamed.py", 123):
                d_name = acp_client.decide_permission(
                    "edit",
                    self._params(
                        "edit",
                        locations=[{"path": sub_a}],
                        raw_input={"oldPath": sub_a, name_key: bad_name},
                    ),
                    self.worktree,
                )
                self.assertFalse(d_name["allowed"], f"{name_key}={bad_name!r} must be denied")

        # 4. Symlink escape in structured locations, diff content, or rawInput -> DENIED
        if sys.platform != "win32":
            escape_dir_link = os.path.join(sub_dir, "escape")
            escape_file_link = os.path.join(self.worktree, "escape_file.txt")
            os.symlink(outside_dir, escape_dir_link)
            os.symlink(self.outside, escape_file_link)
            for tc_kwargs in (
                {"locations": [{"path": escape_file_link}]},
                {"locations": [{"path": "escape_file.txt"}]},
                {"locations": [{"path": os.path.join(escape_dir_link, "pwn.py")}]},
                {"locations": [{"path": "sub/escape/pwn.py"}]},
                {"content": [{"type": "diff", "path": "sub/escape/pwn.py", "newText": "bad"}]},
                {"locations": [{"path": sub_a}], "raw_input": {"path": "sub/escape/pwn.py"}},
                {"locations": [{"path": sub_a}], "raw_input": {"oldPath": sub_a, "newName": "escape/pwn.py"}},
            ):
                d_sym = acp_client.decide_permission("edit", self._params("edit", **tc_kwargs), self.worktree)
                self.assertFalse(d_sym["allowed"], f"symlink escape {tc_kwargs!r} must be denied")

        # 5. Structured in-worktree edit (locations and/or diff content, matching rawInput) -> ALLOWED
        for ok_kwargs in (
            {"locations": [{"path": in_a}]},
            {"locations": [{"path": "src/a.py"}]},
            {"content": [{"type": "diff", "path": in_a, "oldText": "x", "newText": "y"}]},
            {
                "locations": [{"path": in_a}],
                "content": [{"type": "diff", "path": "src/a.py", "newText": "y"}],
                "raw_input": {"path": "src/a.py", "newText": "y", "createFile": True},
            },
            {
                "locations": [{"path": in_a}, {"path": in_b}],
                "raw_input": {"paths": [in_a, "src/b.py"]},
            },
        ):
            d_ok = acp_client.decide_permission("edit", self._params("edit", **ok_kwargs), self.worktree)
            self.assertTrue(d_ok["allowed"], f"structured in-worktree edit {ok_kwargs!r} should be allowed: {d_ok}")

    def test_never_selects_allow_always_when_allow_once_absent(self) -> None:
        in_file = os.path.join(self.worktree, "src", "a.py")
        opts_with_reject = [
            {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
            {"optionId": "reject-always", "name": "Reject always", "kind": "reject_always"},
        ]
        opts_only_allow_always = [
            {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
        ]

        for profile, tc in (
            ("readonly", {"toolCallId": "tc1", "kind": "read"}),
            ("edit", {"toolCallId": "tc2", "kind": "edit", "locations": [{"path": in_file}]}),
            ("unrestricted", {"toolCallId": "tc3", "kind": "execute"}),
        ):
            d_rej = acp_client.decide_permission(
                profile,
                {"sessionId": "s1", "toolCall": tc, "options": opts_with_reject},
                self.worktree,
            )
            self.assertFalse(d_rej["allowed"], (profile, d_rej))
            self.assertEqual(d_rej["outcome"], {"outcome": "selected", "optionId": "reject-once"})
            self.assertNotEqual(d_rej["option_id"], "allow-always")

            d_can = acp_client.decide_permission(
                profile,
                {"sessionId": "s1", "toolCall": tc, "options": opts_only_allow_always},
                self.worktree,
            )
            self.assertFalse(d_can["allowed"], (profile, d_can))
            self.assertEqual(d_can["outcome"], {"outcome": "cancelled"})
            self.assertIsNone(d_can["option_id"])

    def test_path_containment_rejects_tilde_uri_drive_relative_and_symlinks(self) -> None:
        # Tilde paths (P2-3)
        for p in ("~", "~/.bashrc", "~root/.ssh/id_rsa", " ~/.bashrc"):
            self.assertFalse(acp_client.is_path_within_worktree(p, self.worktree), p)

        # Leading/trailing whitespace bypasses (Review2 P2-1)
        for p in (
            " /etc/passwd",
            " ../outside.txt",
            "sub/a.py ",
            "\tsub/a.py",
            "sub/a.py\n",
            " \\outside.txt",
            " C:\\outside.txt",
        ):
            self.assertFalse(acp_client.is_path_within_worktree(p, self.worktree), repr(p))

        # URI schemes (P2-3)
        for p in (
            "file:///etc/passwd",
            f"file://{os.path.join(self.worktree, 'a.py')}",
            "file:/etc/passwd",
            "http://example.com/file.txt",
            "vscode-remote://ssh-remote/etc/passwd",
        ):
            self.assertFalse(acp_client.is_path_within_worktree(p, self.worktree), p)

        # Windows drive-relative paths (P2-3)
        for p in ("C:foo", "c:../bar", "D:"):
            self.assertFalse(acp_client.is_path_within_worktree(p, self.worktree), p)

        # Symlink inside worktree pointing outside worktree
        if sys.platform != "win32":
            link_path = os.path.join(self.worktree, "escape_link")
            os.symlink(self.outside, link_path)
            self.assertFalse(acp_client.is_path_within_worktree(link_path, self.worktree))

        # Windows root-relative & leading-whitespace paths rejected when sys.platform == "win32"
        with mock.patch.object(acp_client.sys, "platform", "win32"):
            self.assertFalse(acp_client.is_path_within_worktree("\\outside.txt", self.worktree))
            self.assertFalse(acp_client.is_path_within_worktree("/outside.txt", self.worktree))
            self.assertFalse(acp_client.is_path_within_worktree(" \\outside.txt", self.worktree))
            self.assertFalse(acp_client.is_path_within_worktree(" C:\\outside.txt", self.worktree))

        # Delegates to mesh.platform.paths.is_path_equal_or_parent
        with mock.patch("mesh.adapters.acp_client.plat_paths.is_path_equal_or_parent", return_value=False) as m_cmp:
            self.assertFalse(acp_client.is_path_within_worktree("sub/a.py", self.worktree))
            m_cmp.assert_called_once()

        # Review2 P3-5: unused _redact_obj helper removed
        self.assertFalse(hasattr(acp_client, "_redact_obj"))

    def test_edit_profile_working_dir_keys_do_not_bypass_containment(self) -> None:
        # Working-directory/context keys in rawInput are never accepted to satisfy target paths
        # or override worktree containment (and are denied whenever not among structured paths).
        in_a = os.path.join(self.worktree, "src", "a.py")
        sub_dir = os.path.join(self.worktree, "sub")
        outside_dir = os.path.join(self.tmp, "outside_dir")
        os.makedirs(sub_dir, exist_ok=True)
        os.makedirs(outside_dir, exist_ok=True)

        for ctx_key in (
            "cwd",
            "workdir",
            "workingDirectory",
            "working_dir",
            "baseDir",
            "rootDir",
            "workspaceDir",
            "directory",
            "folder",
            "customDir",
        ):
            d_only = acp_client.decide_permission(
                "edit",
                self._params("edit", raw_input={ctx_key: self.worktree, "item": "/etc/passwd"}),
                self.worktree,
            )
            self.assertFalse(d_only["allowed"], f"edit with only {ctx_key!r} must fail closed")

            d_with_loc = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_a}], raw_input={ctx_key: sub_dir, "path": in_a}),
                self.worktree,
            )
            self.assertFalse(d_with_loc["allowed"], f"undeclared {ctx_key!r} must fail closed")

        for bad_ctx in (
            {"cwd": 123, "path": in_a},
            {"cwd": True, "path": in_a},
            {"workingDirectory": [self.worktree], "path": in_a},
            {"baseDir": {"path": self.worktree}, "path": in_a},
            {"cwd": outside_dir, "path": in_a},
            {"workingDirectory": "../outside_dir", "path": in_a},
        ):
            d_bad = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_a}], raw_input=bad_ctx),
                self.worktree,
            )
            self.assertFalse(d_bad["allowed"], f"bad context {bad_ctx!r} must fail closed")

    def test_edit_profile_bool_flag_prefixes_still_check_string_and_nonbool_paths(self) -> None:
        # _BOOL_FLAG_PREFIXES keys may only be skipped when their value is a bool.
        in_a = os.path.join(self.worktree, "src", "a.py")

        for key in (
            "deleteFile",
            "createFile",
            "removePath",
            "overwriteFile",
            "ignorePath",
            "skipFile",
            "keepFile",
            "preserveFile",
            "allowPath",
            "requireFile",
            "followPath",
            "isPath",
            "hasFile",
            "createDirectory",
            "deleteDir",
            "deleteFiles",
            "removePaths",
        ):
            d_esc = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_a}], raw_input={key: self.outside}),
                self.worktree,
            )
            self.assertFalse(d_esc["allowed"], f"{key}={self.outside!r} must be denied")

        # Non-bool, non-string values on prefixed path keys fail closed
        for bad_raw in (
            {"deleteFile": 123},
            {"createFile": [self.outside]},
            {"removePath": {"path": self.outside}},
            {"createDirectory": 42},
            {"deleteFiles": [self.outside]},
        ):
            d_bad = acp_client.decide_permission(
                "edit",
                self._params("edit", locations=[{"path": in_a}], raw_input=bad_raw),
                self.worktree,
            )
            self.assertFalse(d_bad["allowed"], f"non-bool {bad_raw!r} must fail closed")

        # Legitimate boolean flags remain allowed alongside structured locations
        d_bool_ok = acp_client.decide_permission(
            "edit",
            self._params(
                "edit",
                locations=[{"path": in_a}],
                raw_input={
                    "path": in_a,
                    "deleteFile": False,
                    "createFile": True,
                    "overwriteFile": True,
                    "createDirectory": True,
                    "deleteFiles": False,
                },
            ),
            self.worktree,
        )
        self.assertTrue(d_bool_ok["allowed"], d_bool_ok)

        # kind="delete" is denied under edit profile even with in-worktree locations
        d_del = acp_client.decide_permission(
            "edit",
            self._params("delete", locations=[{"path": in_a}], raw_input={"deleteFile": in_a}),
            self.worktree,
        )
        self.assertFalse(d_del["allowed"], d_del)

    def test_find_model_config_option_continues_past_non_list_options(self) -> None:
        # P3-4: first matching model option has non-list options; second valid option must still be found
        sess_res = {
            "configOptions": [
                {"id": "model", "category": "model", "options": "invalid"},
                {
                    "id": "model_v2",
                    "category": "model",
                    "options": [{"value": "gemini-acp-pro"}],
                },
            ]
        }
        self.assertEqual(
            acp_client._find_model_config_option(sess_res, "gemini-acp-pro"),
            ("model_v2", "gemini-acp-pro"),
        )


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
        # 1. Advertised and accepted -> applied via session/set_config_option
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

        # 2. Not advertised -> fail before prompting with error_kind="model_unsupported"
        trace_unadv = os.path.join(self.tmp, "trace_unadv.jsonl")
        rc2, doc2 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "happy",
                "FAKE_ACP_ADVERTISE_MODEL": "0",
                "FAKE_ACP_TRACE": trace_unadv,
            }),
        )
        self.assertEqual(rc2, 1, doc2)
        self.assertFalse(doc2["model_applied"])
        self.assertEqual(doc2["error_kind"], "model_unsupported")
        self.assertIn("gemini-acp-pro", doc2["error"])
        with open(trace_unadv, "r", encoding="utf-8") as f:
            t_unadv = [json.loads(line) for line in f if line.strip()]
        self.assertFalse(any(m.get("method") == "session/prompt" for m in t_unadv))
        parsed2 = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed2.vendor_exit_meaning, "run_error")
        assert parsed2.usage is not None
        self.assertEqual(parsed2.usage["error_kind"], "model_unsupported")

        # 3. Advertised list does not contain requested model -> fail before prompting
        trace_unknown = os.path.join(self.tmp, "trace_unknown_model.jsonl")
        rc3, doc3 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="nonexistent-model-99",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "happy",
                "FAKE_ACP_ADVERTISE_MODEL": "1",
                "FAKE_ACP_TRACE": trace_unknown,
            }),
        )
        self.assertEqual(rc3, 1, doc3)
        self.assertFalse(doc3["model_applied"])
        self.assertEqual(doc3["error_kind"], "model_unsupported")
        self.assertIn("gemini-acp-pro", doc3["error"])
        with open(trace_unknown, "r", encoding="utf-8") as f:
            t_unk = [json.loads(line) for line in f if line.strip()]
        self.assertFalse(any(m.get("method") == "session/prompt" for m in t_unk))

        # 4. Advertised model rejected by session/set_config_option -> model_unsupported before prompting
        trace_rej = os.path.join(self.tmp, "trace_rej_model.jsonl")
        rc4, doc4 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "happy",
                "FAKE_ACP_ADVERTISE_MODEL": "1",
                "FAKE_ACP_REJECT_MODEL": "1",
                "FAKE_ACP_TRACE": trace_rej,
            }),
        )
        self.assertEqual(rc4, 1, doc4)
        self.assertFalse(doc4["model_applied"])
        self.assertEqual(doc4["error_kind"], "model_unsupported")
        with open(trace_rej, "r", encoding="utf-8") as f:
            t_rej = [json.loads(line) for line in f if line.strip()]
        self.assertFalse(any(m.get("method") == "session/prompt" for m in t_rej))

        # 5. Agent silently keeps default model in set_config_option result -> model_unsupported before prompting
        trace_keep = os.path.join(self.tmp, "trace_keep_model.jsonl")
        rc5, doc5 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "happy",
                "FAKE_ACP_ADVERTISE_MODEL": "1",
                "FAKE_ACP_KEEP_MODEL": "1",
                "FAKE_ACP_TRACE": trace_keep,
            }),
        )
        self.assertEqual(rc5, 1, doc5)
        self.assertFalse(doc5["model_applied"])
        self.assertEqual(doc5["error_kind"], "model_unsupported")
        with open(trace_keep, "r", encoding="utf-8") as f:
            t_keep = [json.loads(line) for line in f if line.strip()]
        self.assertFalse(any(m.get("method") == "session/prompt" for m in t_keep))

        # 6. Agent returns non-dict/null result for set_config_option -> protocol_error before prompting (Review5 P3)
        trace_bad_cfg = os.path.join(self.tmp, "trace_bad_cfg.jsonl")
        rc_bad, doc_bad = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "happy",
                "FAKE_ACP_ADVERTISE_MODEL": "1",
                "FAKE_ACP_BAD_CFG_RESULT": "1",
                "FAKE_ACP_TRACE": trace_bad_cfg,
            }),
        )
        self.assertEqual(rc_bad, 1, doc_bad)
        self.assertFalse(doc_bad["model_applied"])
        self.assertEqual(doc_bad["error_kind"], "protocol_error")
        with open(trace_bad_cfg, "r", encoding="utf-8") as f:
            t_bad = [json.loads(line) for line in f if line.strip()]
        self.assertFalse(any(m.get("method") == "session/prompt" for m in t_bad))

        # 7. No model requested when models are not advertised -> succeeds normally
        rc6, doc6 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model=None,
            timeout_s=10.0,
            env=_base_env({"FAKE_ACP_MODE": "happy", "FAKE_ACP_ADVERTISE_MODEL": "0"}),
        )
        self.assertEqual(rc6, 0, doc6)
        self.assertEqual(doc6["stop_reason"], "end_turn")

    def test_permission_only_allow_always_over_stdio_denies_fail_closed(self) -> None:
        # Only allow_always + reject_once -> selects reject-once, never allow-always
        rc1, doc1 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try read with allow_always only",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "read",
                "FAKE_ACP_ONLY_ALLOW_ALWAYS": "1",
            }),
        )
        self.assertEqual(rc1, 0, doc1)
        self.assertEqual(doc1["permission_allowed"], 0)
        self.assertEqual(doc1["permission_denied"], 1)
        o1 = json.loads(doc1["final_text"])["outcomes"]
        self.assertEqual(o1[0]["reply"]["outcome"], {"outcome": "selected", "optionId": "reject-once"})

        # Only allow_always and no reject options -> cancelled
        rc2, doc2 = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="try read with allow_always only and no reject",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission",
                "FAKE_ACP_PERM_KINDS": "read",
                "FAKE_ACP_ONLY_ALLOW_ALWAYS": "1",
                "FAKE_ACP_NO_REJECT_OPT": "1",
            }),
        )
        self.assertEqual(rc2, 0, doc2)
        self.assertEqual(doc2["permission_allowed"], 0)
        self.assertEqual(doc2["permission_denied"], 1)
        o2 = json.loads(doc2["final_text"])["outcomes"]
        self.assertEqual(o2[0]["reply"]["outcome"], {"outcome": "cancelled"})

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
            cancel_grace_s=0.2,
            env=_base_env({"FAKE_ACP_MODE": "timeout", "FAKE_ACP_TRACE": self.trace_path}),
        )
        self.assertEqual(rc, 124)
        self.assertEqual(doc["error_kind"], "timeout")
        self.assertIn("timeout", doc["error"])
        self.assertIsNotNone(doc["agent_exit_code"])
        # Verify session_cancel_sent event was recorded even when agent ignores it (P2-1)
        with open(os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME), "r", encoding="utf-8") as f:
            evs = [json.loads(line) for line in f if line.strip()]
        cancel_evs = [e for e in evs if e.get("event") == "session_cancel_sent"]
        self.assertEqual(len(cancel_evs), 1)
        self.assertEqual(cancel_evs[0]["session_id"], "sess_fake_acp_1")
        self.assertEqual(cancel_evs[0]["reason"], "timeout")
        # P3-3: timeout maps to incomplete so supervisor preserves timeout semantics
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed.vendor_exit_meaning, "incomplete")

    def test_session_cancel_on_timeout_and_signal_with_ack(self) -> None:
        # 1. Timeout triggers session/cancel and agent replies stopReason="cancelled" (P2-1)
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="wait for cancel",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=0.3,
            cancel_grace_s=2.0,
            env=_base_env({"FAKE_ACP_MODE": "cancel_ack", "FAKE_ACP_TRACE": self.trace_path}),
        )
        self.assertEqual(rc, 124)
        self.assertEqual(doc["error_kind"], "timeout")
        self.assertEqual(doc["stop_reason"], "cancelled")
        self.assertEqual(doc["final_text"], "working before cancel")
        trace = self._read_trace()
        cancel_msgs = [m for m in trace if m.get("method") == "session/cancel"]
        self.assertEqual(len(cancel_msgs), 1)
        self.assertEqual(cancel_msgs[0]["params"], {"sessionId": "sess_fake_acp_1"})
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed.vendor_exit_meaning, "incomplete")

        # 2. Signal (SIGTERM) during session/prompt triggers session/cancel and clean ack (P2-1)
        if sys.platform != "win32":
            trace2 = os.path.join(self.tmp, "trace_sig.jsonl")
            timer = threading.Timer(0.35, lambda: os.kill(os.getpid(), signal.SIGTERM))
            timer.start()
            try:
                rc_s, doc_s = acp_client.run_acp_session(
                    agent_argv=_fake_agent_argv(),
                    prompt_text="wait for sigterm",
                    cwd=self.ws,
                    run_dir=self.run_dir,
                    profile="readonly",
                    timeout_s=5.0,
                    cancel_grace_s=2.0,
                    env=_base_env({"FAKE_ACP_MODE": "cancel_ack", "FAKE_ACP_TRACE": trace2}),
                )
            finally:
                timer.cancel()
            self.assertEqual(rc_s, 143)
            self.assertEqual(doc_s["error_kind"], "terminated")
            self.assertEqual(doc_s["stop_reason"], "cancelled")
            with open(trace2, "r", encoding="utf-8") as f:
                t2 = [json.loads(line) for line in f if line.strip()]
            self.assertTrue(any(m.get("method") == "session/cancel" for m in t2))
            parsed_s = AgyAcpAdapter().parse(self.run_dir)
            self.assertEqual(parsed_s.vendor_exit_meaning, "incomplete")

    def test_handshake_timeout_message_uses_handshake_timeout_s(self) -> None:
        # P3-2: timeout during initialize reports handshake_timeout_s, not timeout_s
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            handshake_timeout_s=0.3,
            env=_base_env({"FAKE_ACP_MODE": "timeout_init"}),
        )
        self.assertEqual(rc, 124)
        self.assertEqual(doc["error_kind"], "timeout")
        self.assertIn("0.3s", doc["error"])
        self.assertNotIn("10.0s", doc["error"])

    def test_initialize_validates_protocol_version_and_bool_id(self) -> None:
        # P2-4: missing, wrong, bool, string, or non-dict protocolVersion fails closed
        for bad_ver in ("__OMIT__", "2", "__TRUE__", "__STR1__", "__NON_DICT__"):
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="hi",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=5.0,
                env=_base_env({"FAKE_ACP_MODE": "happy", "FAKE_ACP_PROTO_VER": bad_ver}),
            )
            self.assertEqual(rc, 1, f"bad protocolVersion {bad_ver!r} must fail")
            self.assertEqual(doc["error_kind"], "protocol_error", bad_ver)

        # P3-4: boolean id=True response must NOT match expected_id=1
        rc_b, doc_b = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="bool id check",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=5.0,
            env=_base_env({"FAKE_ACP_MODE": "bool_id_then_ok"}),
        )
        self.assertEqual(rc_b, 0, doc_b)
        self.assertEqual(doc_b["stop_reason"], "end_turn")

    def test_oversized_line_without_newline_aborts_immediately(self) -> None:
        # P2-5: oversized stdout line without trailing '\n' must NOT stall until timeout_s
        t0 = time.monotonic()
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="huge no nl",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            max_line_bytes=512,
            env=_base_env({
                "FAKE_ACP_MODE": "oversized_line_no_nl",
                "FAKE_ACP_OVERSIZED_BYTES": "1024",
            }),
        )
        elapsed = time.monotonic() - t0
        self.assertNotEqual(rc, 0)
        self.assertEqual(doc["error_kind"], "oversized_output")
        self.assertEqual(doc["oversized_lines"], 1)
        self.assertLess(elapsed, 4.0, f"oversized line without newline stalled for {elapsed:.2f}s")

    def test_lone_surrogates_do_not_crash_json_persistence(self) -> None:
        # P2-6: lone UTF-16 surrogates must be safely escaped so acp-result.json is written
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="surrogates",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=5.0,
            env=_base_env({"FAKE_ACP_MODE": "lone_surrogate"}),
        )
        self.assertEqual(rc, 0, doc)
        result_path = os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME)
        events_path = os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME)
        self.assertTrue(os.path.isfile(result_path))
        self.assertTrue(os.path.isfile(events_path))
        with open(result_path, "r", encoding="utf-8") as f:
            raw_res = f.read()
        parsed_doc = json.loads(raw_res)
        self.assertEqual(parsed_doc["stop_reason"], "end_turn")
        self.assertIn("before ", parsed_doc["final_text"])
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertIsNone(parsed.vendor_exit_meaning)

    def test_posix_session_preservation_and_mesh_run_id_env(self) -> None:
        # P1-2: _build_agent_env preserves MESH_RUN_ID while stripping MESH_TOKEN
        with mock.patch.dict(
            os.environ,
            {
                "MESH_RUN_ID": "run_test_12345",
                "MESH_TOKEN": "tok_secret_should_strip_999",
                "FAKE_ACP_MODE": "env_and_pgid",
            },
            clear=False,
        ):
            built = acp_client._build_agent_env(None)
            self.assertEqual(built.get("MESH_RUN_ID"), "run_test_12345")
            self.assertNotIn("MESH_TOKEN", built)

            # End-to-end with env=None: verify child inherits MESH_RUN_ID and POSIX session
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="check env & pgid",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=5.0,
                env=None,
            )
        self.assertEqual(rc, 0, doc)
        info = json.loads(doc["final_text"])
        self.assertEqual(info["mesh_run_id"], "run_test_12345")
        self.assertIsNone(info["mesh_token"])
        if sys.platform != "win32":
            self.assertEqual(info["sid"], os.getsid(os.getpid()))
            self.assertEqual(info["pgid"], info["pid"])

    def test_sigbreak_registered_on_windows_when_present(self) -> None:
        # P2-2: signal.SIGBREAK is registered and restored when available
        registered: List[int] = []
        restored: List[int] = []
        orig_getsignal = signal.getsignal
        orig_signal = signal.signal
        fake_sigbreak = 21

        def fake_get(sig: int) -> Any:
            if sig == fake_sigbreak:
                return "ORIG_SIGBREAK"
            return orig_getsignal(sig)

        def fake_set(sig: int, handler: Any) -> Any:
            if sig == fake_sigbreak:
                if handler == "ORIG_SIGBREAK":
                    restored.append(sig)
                else:
                    registered.append(sig)
                return "ORIG_SIGBREAK"
            return orig_signal(sig, handler)

        with mock.patch.object(signal, "SIGBREAK", fake_sigbreak, create=True), \
                mock.patch.object(signal, "getsignal", side_effect=fake_get), \
                mock.patch.object(signal, "signal", side_effect=fake_set):
            rc, _ = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="sigbreak check",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=5.0,
                env=_base_env({"FAKE_ACP_MODE": "happy"}),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(registered, [fake_sigbreak])
        self.assertEqual(restored, [fake_sigbreak])

    def test_stderr_tail_keeps_trailing_bytes_not_head(self) -> None:
        # P3-1: rolling stderr tail retains late fatal errors instead of head noise
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="stderr tail",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=5.0,
            max_stderr_bytes=128,
            env=_base_env({"FAKE_ACP_MODE": "stderr_overflow"}),
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("FATAL TRAILING: 401 Unauthorized", doc["stderr_tail"])
        self.assertNotIn("HEAD_NOISE_START", doc["stderr_tail"])
        self.assertLessEqual(len(doc["stderr_tail"].encode("utf-8")), 128)
        parsed = AgyAcpAdapter().parse(self.run_dir)
        self.assertEqual(parsed.vendor_exit_meaning, "auth_failed")

    def test_pipe_close_skipped_while_reader_thread_alive(self) -> None:
        # P2-7: main thread must NOT close proc.stdout/stderr if reader thread is still alive.
        # Platform-neutral: mocks both POSIX Popen and Win32 job/handle spawn paths.
        def _run_case(simulate_win_jobs: bool) -> None:
            alive_pipe = mock.MagicMock()
            dead_pipe = mock.MagicMock()
            fake_proc = mock.MagicMock()
            fake_proc.stdin = mock.MagicMock()
            fake_proc.stdout = alive_pipe
            fake_proc.stderr = dead_pipe
            fake_proc.poll.return_value = 0
            fake_proc.returncode = 0
            fake_job = mock.MagicMock()

            fake_stdout_thread = mock.MagicMock()
            fake_stdout_thread.is_alive.return_value = True
            fake_stderr_thread = mock.MagicMock()
            fake_stderr_thread.is_alive.return_value = False
            threads_iter = iter([fake_stdout_thread, fake_stderr_thread])

            patches = [
                mock.patch("mesh.adapters.acp_client.subprocess.Popen", return_value=fake_proc),
                mock.patch("mesh.adapters.acp_client.plat_proc.create_ephemeral_job", return_value=fake_job),
                mock.patch("mesh.adapters.acp_client.plat_proc.spawn_in_job", return_value=fake_proc),
                mock.patch(
                    "mesh.adapters.acp_client.threading.Thread",
                    side_effect=lambda *a, **kw: next(threads_iter),
                ),
                mock.patch("mesh.adapters.acp_client._terminate_child"),
            ]
            if simulate_win_jobs:
                patches.extend([
                    mock.patch.object(acp_client.sys, "platform", "win32"),
                    mock.patch.object(acp_client, "_can_use_win_jobs", return_value=True),
                    mock.patch("mesh.adapters.acp_client.plat_perms.fchmod_private"),
                    mock.patch(
                        "mesh.adapters.acp_client.open_regular_nofollow",
                        side_effect=lambda p, fl, mode=0o600, label="": os.open(p, fl, mode),
                    ),
                ])
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                if simulate_win_jobs:
                    with patches[5], patches[6], patches[7], patches[8]:
                        rc, doc = acp_client.run_acp_session(
                            agent_argv=["fake"],
                            prompt_text="hi",
                            cwd=self.ws,
                            run_dir=self.run_dir,
                            profile="readonly",
                            timeout_s=0.1,
                            handshake_timeout_s=0.1,
                            env=_base_env(),
                        )
                else:
                    rc, doc = acp_client.run_acp_session(
                        agent_argv=["fake"],
                        prompt_text="hi",
                        cwd=self.ws,
                        run_dir=self.run_dir,
                        profile="readonly",
                        timeout_s=0.1,
                        handshake_timeout_s=0.1,
                        env=_base_env(),
                    )
            self.assertEqual(rc, 124, doc)
            alive_pipe.close.assert_not_called()
            dead_pipe.close.assert_called_once()
            if simulate_win_jobs:
                fake_job.close.assert_called_once()

        _run_case(simulate_win_jobs=False)
        _run_case(simulate_win_jobs=True)

    def test_emit_stdout_handles_unicode_encode_error(self) -> None:
        # Non-encodable Unicode on narrow console encodings (e.g. Windows cp1252 / ascii) must not abort run.
        for encoding in ("cp1252", "ascii"):
            raw_buf = io.BytesIO()
            narrow_stdout = io.TextIOWrapper(raw_buf, encoding=encoding, errors="strict", write_through=True)
            with mock.patch.object(sys, "stdout", narrow_stdout):
                rc, doc = acp_client.run_acp_session(
                    agent_argv=_fake_agent_argv(),
                    prompt_text="unicode",
                    cwd=self.ws,
                    run_dir=self.run_dir,
                    profile="readonly",
                    timeout_s=10.0,
                    emit_stdout=True,
                    env=_base_env({"FAKE_ACP_MODE": "unicode_stream"}),
                )
            self.assertEqual(rc, 0, (encoding, doc))
            self.assertEqual(doc["stop_reason"], "end_turn")
            self.assertIn("\u2603", doc["final_text"])
            self.assertIn("\U0001f680", doc["final_text"])
            emitted = raw_buf.getvalue().decode(encoding)
            self.assertTrue(emitted.strip())
            # Every emitted stdout line must remain valid JSONL
            for line in emitted.splitlines():
                json.loads(line)

    def test_split_chunk_secrets_redacted_in_events_result_and_parse(self) -> None:
        exact_tok = "mesh-exact-token-9876543210"
        with mock.patch.dict(os.environ, {"MESH_TOKEN": exact_tok}, clear=False):
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="split secret",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=10.0,
                env=_base_env({
                    "FAKE_ACP_MODE": "secret_split_chunks",
                    "FAKE_ACP_SECRET_VAL": exact_tok,
                }),
            )
            self.assertEqual(rc, 0, doc)
            events_raw = Path(self.run_dir, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
            result_raw = Path(self.run_dir, acp_client.ACP_RESULT_FILENAME).read_text(encoding="utf-8")
            parsed = AgyAcpAdapter().parse(self.run_dir)

            for leaked in (
                "sk-ant-api03-",
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
                exact_tok,
                exact_tok[: len(exact_tok) // 2],
                exact_tok[len(exact_tok) // 2 :],
                "splitpass_secret_999",
            ):
                self.assertNotIn(leaked, doc["final_text"], f"leaked in final_text: {leaked}")
                self.assertNotIn(leaked, events_raw, f"leaked in acp-events.jsonl: {leaked}")
                self.assertNotIn(leaked, result_raw, f"leaked in acp-result.json: {leaked}")
                self.assertNotIn(leaked, parsed.final_text, f"leaked in parsed.final_text: {leaked}")

        # Fallback scan of split chunks in acp-events.jsonl (when acp-result.json is missing)
        fb_dir = os.path.join(self.tmp, "fb_split_secret")
        os.makedirs(fb_dir, exist_ok=True)
        fb_events = os.path.join(fb_dir, acp_client.ACP_EVENTS_FILENAME)
        with open(fb_events, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "event": "session_update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "sk-ant-"}}},
            }) + "\n")
            f.write(json.dumps({
                "event": "session_update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"}}},
            }) + "\n")
        fb_parsed = AgyAcpAdapter().parse(fb_dir)
        self.assertNotIn("sk-ant-api03-", fb_parsed.final_text)
        self.assertIn("[REDACTED]", fb_parsed.final_text)

        # Result file text itself is also redacted by AgyAcpAdapter.parse()
        res_dir = os.path.join(self.tmp, "raw_result_secret")
        os.makedirs(res_dir, exist_ok=True)
        with open(os.path.join(res_dir, acp_client.ACP_RESULT_FILENAME), "w", encoding="utf-8") as f:
            json.dump({
                "schema_version": 1,
                "session_id": "sess_raw_sec",
                "stop_reason": "end_turn",
                "final_text": "leaked=sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
                "error": None,
            }, f)
        raw_parsed = AgyAcpAdapter().parse(res_dir)
        self.assertNotIn("sk-ant-api03-", raw_parsed.final_text)
        self.assertIn("[REDACTED]", raw_parsed.final_text)

    def test_signal_handler_does_not_call_queue_put_nowait_or_deadlock(self) -> None:
        # Signal handler must only set a lock-free flag; never call out_queue.put_nowait.
        captured_handlers: List[Any] = []
        created_queues: List[Any] = []
        orig_signal = signal.signal
        orig_queue_cls = acp_client.queue.Queue

        def spy_signal(sig: int, handler: Any) -> Any:
            if sig == signal.SIGTERM and callable(handler):
                captured_handlers.append(handler)
            return orig_signal(sig, handler)

        class SpyQueue(orig_queue_cls):  # type: ignore[misc]
            def __init__(self, *a: Any, **kw: Any) -> None:
                super().__init__(*a, **kw)
                created_queues.append(self)

            def put_nowait(self, item: Any) -> None:
                raise AssertionError(f"signal handler must never call put_nowait({item!r})")

        def fire_while_mutex_held() -> None:
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl and (not captured_handlers or not created_queues):
                time.sleep(0.01)
            if captured_handlers and created_queues:
                q = created_queues[-1]
                # Acquire queue.mutex while invoking the signal handler: would deadlock if put_nowait were called
                with q.mutex:
                    captured_handlers[-1](signal.SIGTERM, None)

        trigger = threading.Thread(target=fire_while_mutex_held, daemon=True)
        trigger.start()
        with mock.patch.object(signal, "signal", side_effect=spy_signal), \
                mock.patch.object(acp_client.queue, "Queue", SpyQueue):
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="wait for lock-free signal",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=5.0,
                cancel_grace_s=1.0,
                env=_base_env({"FAKE_ACP_MODE": "cancel_ack"}),
            )
        trigger.join(timeout=2.0)
        self.assertEqual(rc, 143, doc)
        self.assertEqual(doc["error_kind"], "terminated")
        self.assertTrue(captured_handlers)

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

        # P1-3: jsonl=True redaction covers credential JSON keys, URL userinfo passwords,
        # dict keys, usage, stderr_tail, and dynamic MESH_TOKEN env values.
        exact_tok = "mesh-exact-token-9876543210"
        with mock.patch.dict(os.environ, {"MESH_TOKEN": exact_tok}, clear=False):
            rc_j, doc_j = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="redact jsonl",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=10.0,
                env=_base_env({
                    "FAKE_ACP_MODE": "secret_redact_jsonl",
                    "FAKE_ACP_SECRET_VAL": exact_tok,
                }),
            )
        self.assertEqual(rc_j, 0, doc_j)
        with open(os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME), "r", encoding="utf-8") as f:
            events_raw = f.read()
        with open(os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME), "r", encoding="utf-8") as f:
            result_raw = f.read()
        for leaked in (
            "raw-api-key-should-not-leak",
            "raw-password-should-not-leak",
            "auth-header-secret-999",
            "session_cookie_secret_888",
            "urlpass_secret_777",
            "chunkpass_secret_666",
            "errpass_secret_555",
            "usage-api-key-secret-444",
            exact_tok,
        ):
            self.assertNotIn(leaked, events_raw, f"secret leaked in acp-events.jsonl: {leaked}")
            self.assertNotIn(leaked, result_raw, f"secret leaked in acp-result.json: {leaked}")
        # Legitimate integer usage metrics remain intact
        self.assertEqual(doc_j["usage"]["inputTokens"], 5)

    def test_tool_call_update_correlation_across_session_update_and_permission(self) -> None:
        # Review2 P2-2: ToolCallUpdate metadata from session/update correlates with request_permission
        in_file = os.path.join(self.ws, "src", "ok.py")
        out_file = os.path.join(self.tmp, "outside.py")

        # 1. Under edit profile: tc_ro (read) & tc_ed_ok (in-worktree diff) allowed;
        # tc_ed_esc (outside diff) & tc_unknown (no prior metadata) denied.
        rc_e, doc_e = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="correlate edit",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="edit",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission_via_update",
                "FAKE_ACP_PERM_PATH": in_file,
                "FAKE_ACP_OUTSIDE_PATH": out_file,
            }),
        )
        self.assertEqual(rc_e, 0, doc_e)
        self.assertEqual(doc_e["permission_allowed"], 2)
        self.assertEqual(doc_e["permission_denied"], 2)
        outcomes_e = {o["id"]: o["reply"]["outcome"] for o in json.loads(doc_e["final_text"])["outcomes"]}
        self.assertEqual(outcomes_e["tc_ro"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(outcomes_e["tc_ed_ok"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(outcomes_e["tc_ed_esc"], {"outcome": "selected", "optionId": "reject-once"})
        self.assertEqual(outcomes_e["tc_unknown"], {"outcome": "selected", "optionId": "reject-once"})

        # 2. Under readonly profile: only tc_ro allowed; tc_ed_ok / tc_ed_esc / tc_unknown denied.
        rc_r, doc_r = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="correlate readonly",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=10.0,
            env=_base_env({
                "FAKE_ACP_MODE": "permission_via_update",
                "FAKE_ACP_PERM_PATH": in_file,
                "FAKE_ACP_OUTSIDE_PATH": out_file,
            }),
        )
        self.assertEqual(rc_r, 0, doc_r)
        self.assertEqual(doc_r["permission_allowed"], 1)
        self.assertEqual(doc_r["permission_denied"], 3)
        outcomes_r = {o["id"]: o["reply"]["outcome"] for o in json.loads(doc_r["final_text"])["outcomes"]}
        self.assertEqual(outcomes_r["tc_ro"], {"outcome": "selected", "optionId": "allow-once"})
        self.assertEqual(outcomes_r["tc_ed_ok"], {"outcome": "selected", "optionId": "reject-once"})

    def test_posix_terminate_child_kills_surviving_process_group_grandchildren(self) -> None:
        # Review2 P2-3: POSIX _terminate_child must SIGKILL surviving PGID grandchildren while proc is unreaped
        if sys.platform == "win32":
            self.skipTest("POSIX process-group teardown test")

        for behavior, expected_rc in (("exit_early", 0), ("timeout", 124)):
            pid_file = os.path.join(self.tmp, f"gc_{behavior}.pid")
            t0 = time.monotonic()
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text=f"grandchild {behavior}",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=0.5 if behavior == "timeout" else 5.0,
                cancel_grace_s=0.1,
                env=_base_env({
                    "FAKE_ACP_MODE": "grandchild_sigterm_ignore",
                    "FAKE_ACP_GRANDCHILD_PID_FILE": pid_file,
                    "FAKE_ACP_GRANDCHILD_BEHAVIOR": behavior,
                }),
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, expected_rc, (behavior, doc))
            self.assertTrue(os.path.isfile(pid_file), f"grandchild pid file missing for {behavior}")
            gpid = int(Path(pid_file).read_text(encoding="utf-8").strip())

            # Wait briefly for init/subreaper to reap the SIGKILLed grandchild
            dead = False
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl:
                try:
                    os.kill(gpid, 0)
                except ProcessLookupError:
                    dead = True
                    break
                except PermissionError:
                    dead = True
                    break
                time.sleep(0.02)
            if not dead:
                try:
                    os.kill(gpid, signal.SIGKILL)
                except OSError:
                    pass
            self.assertTrue(dead, f"grandchild PID {gpid} survived after {behavior}")
            # Must not stall on both 1s reader-thread joins because pipes close once grandchild dies
            self.assertLess(elapsed, 2.5, f"{behavior} stalled for {elapsed:.2f}s waiting on pipes")

    def test_win32_bare_binary_resolves_cmd_via_pathext_and_wraps(self) -> None:
        # Review2 P3-2: bare --binary agy resolves agy.cmd via PATH+PATHEXT and wraps in cmd.exe on Windows
        bin_dir = os.path.join(self.tmp, "winbin")
        os.makedirs(bin_dir, exist_ok=True)
        cmd_shim = os.path.join(bin_dir, "fakeagy.cmd")
        with open(cmd_shim, "w", encoding="utf-8") as f:
            f.write("@echo off\r\n")

        rel_dir = os.path.join(self.tmp, "relbin")
        os.makedirs(rel_dir, exist_ok=True)
        with open(os.path.join(rel_dir, "relonly.cmd"), "w", encoding="utf-8") as f:
            f.write("@echo off\r\n")

        win_env = {
            "PATH": os.pathsep.join(["", ".", "relbin", bin_dir]),
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
        }
        resolved = acp_client._resolve_win_agent_binary("fakeagy", win_env)
        self.assertEqual(resolved, os.path.abspath(cmd_shim))
        # Relative PATH entry must never be searched
        self.assertEqual(acp_client._resolve_win_agent_binary("relonly", win_env), "relonly")

        captured_cmd: List[Any] = []

        def fake_popen(cmd_arg: Any, **_kw: Any) -> Any:
            captured_cmd.append(cmd_arg)
            raise FileNotFoundError("stop after capturing wrapped cmd")

        with mock.patch.object(acp_client.sys, "platform", "win32"), \
                mock.patch.object(acp_client, "_can_use_win_jobs", return_value=False), \
                mock.patch("mesh.adapters.acp_client.plat_perms.fchmod_private"), \
                mock.patch("mesh.adapters.acp_client.open_regular_nofollow", side_effect=lambda p, fl, mode=0o600, label="": os.open(p, fl, mode)), \
                mock.patch("mesh.adapters.acp_client.subprocess.Popen", side_effect=fake_popen):
            rc, _ = acp_client.run_acp_session(
                agent_argv=["fakeagy", "acp"],
                prompt_text="hi",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=2.0,
                env=win_env,
            )
        self.assertEqual(rc, 127)
        self.assertEqual(len(captured_cmd), 1)
        self.assertIsInstance(captured_cmd[0], str)
        self.assertIn("cmd.exe", captured_cmd[0].lower())
        self.assertIn("fakeagy.cmd", captured_cmd[0].lower())
        self.assertIn("acp", captured_cmd[0])

    def test_signal_handlers_restored_after_atomic_write_json(self) -> None:
        # Review2 P3-3: signal handlers must remain active until after acp-result.json is written
        events_order: List[str] = []
        orig_atomic = acp_client._atomic_write_json
        orig_signal = signal.signal
        orig_sigterm = signal.getsignal(signal.SIGTERM)

        def tracked_atomic(path: str, doc: Dict[str, Any]) -> None:
            events_order.append("atomic_write")
            orig_atomic(path, doc)

        def tracked_signal(sig: int, handler: Any) -> Any:
            if sig == signal.SIGTERM and handler == orig_sigterm:
                events_order.append("restore_sigterm")
            return orig_signal(sig, handler)

        with mock.patch("mesh.adapters.acp_client._atomic_write_json", side_effect=tracked_atomic), \
                mock.patch.object(signal, "signal", side_effect=tracked_signal):
            rc, _ = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="order check",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=5.0,
                env=_base_env({"FAKE_ACP_MODE": "happy"}),
            )
        self.assertEqual(rc, 0)
        self.assertIn("atomic_write", events_order)
        self.assertIn("restore_sigterm", events_order)
        self.assertLess(events_order.index("atomic_write"), events_order.index("restore_sigterm"))

    def test_jsonrpc_error_null_and_method_collision_edge_cases(self) -> None:
        # Review2 P3-4: "method" + same id + "result" is not a response; "error": null alongside "result" succeeds
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="edge",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=5.0,
            env=_base_env({"FAKE_ACP_MODE": "jsonrpc_edge", "FAKE_ACP_TRACE": self.trace_path}),
        )
        self.assertEqual(rc, 0, doc)
        self.assertEqual(doc["stop_reason"], "end_turn")
        self.assertEqual(doc["final_text"], "jsonrpc edge ok")
        trace = self._read_trace()
        ping_entries = [m for m in trace if "ping_reply" in m]
        self.assertEqual(len(ping_entries), 1)
        self.assertEqual(ping_entries[0]["ping_reply"]["error"]["code"], -32601)

    def test_split_chunk_secrets_in_agent_thought_chunk_redacted_and_excluded_from_final_text(self) -> None:
        # Review4 P2: agent_thought_chunk must be buffered through a dedicated StreamRedactor
        # so split-chunk secrets never leak to acp-events.jsonl or stdout and never pollute final_text.
        exact_tok = "mesh-exact-thought-token-9876543210"
        captured = io.StringIO()
        with mock.patch.dict(os.environ, {"MESH_TOKEN": exact_tok}, clear=False), \
                mock.patch.object(sys, "stdout", captured):
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="thought secret",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=10.0,
                emit_stdout=True,
                env=_base_env({
                    "FAKE_ACP_MODE": "secret_split_thought_chunks",
                    "FAKE_ACP_SECRET_VAL": exact_tok,
                }),
            )
        self.assertEqual(rc, 0, doc)
        self.assertEqual(doc["final_text"], "clean answer")
        events_raw = Path(self.run_dir, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
        result_raw = Path(self.run_dir, acp_client.ACP_RESULT_FILENAME).read_text(encoding="utf-8")
        stdout_raw = captured.getvalue()

        for leaked in (
            "sk-ant-api03-",
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
            exact_tok,
            exact_tok[: len(exact_tok) // 2],
            exact_tok[len(exact_tok) // 2 :],
            "thoughtpass_secret_999",
        ):
            self.assertNotIn(leaked, events_raw, f"thought secret leaked in acp-events.jsonl: {leaked}")
            self.assertNotIn(leaked, result_raw, f"thought secret leaked in acp-result.json: {leaked}")
            self.assertNotIn(leaked, stdout_raw, f"thought secret leaked in stdout: {leaked}")

        # Thought updates WERE recorded (redacted) in events log, without being appended to final_text
        thought_events = [
            json.loads(line)
            for line in events_raw.splitlines()
            if line.strip()
            and json.loads(line).get("event") == "session_update"
            and json.loads(line).get("params", {}).get("update", {}).get("sessionUpdate") == "agent_thought_chunk"
        ]
        self.assertTrue(thought_events)
        combined_thought = "".join(
            ev["params"]["update"]["content"]["text"] for ev in thought_events
        )
        self.assertIn("[REDACTED]", combined_thought)
        self.assertIn("end_thought", combined_thought)

    def test_large_prompt_stdin_write_enforces_timeout_and_sigterm(self) -> None:
        # Review4 P3-1: large prompt (>pipe buffer) must enforce timeout_s and SIGTERM
        # when child stalls without reading stdin right after session/new.
        large_prompt = "P" * (512 * 1024)

        # 1. Timeout during large session/prompt write
        t0 = time.monotonic()
        rc_t, doc_t = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text=large_prompt,
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=0.45,
            cancel_grace_s=0.1,
            env=_base_env({"FAKE_ACP_MODE": "stall_after_session_new"}),
        )
        elapsed_t = time.monotonic() - t0
        self.assertEqual(rc_t, 124, doc_t)
        self.assertEqual(doc_t["error_kind"], "timeout")
        self.assertLess(elapsed_t, 3.0, f"large prompt write timeout stalled for {elapsed_t:.2f}s")

        # 2. SIGTERM during large session/prompt write (POSIX)
        if sys.platform != "win32":
            timer = threading.Timer(0.25, lambda: os.kill(os.getpid(), signal.SIGTERM))
            timer.start()
            t1 = time.monotonic()
            try:
                rc_s, doc_s = acp_client.run_acp_session(
                    agent_argv=_fake_agent_argv(),
                    prompt_text=large_prompt,
                    cwd=self.ws,
                    run_dir=self.run_dir,
                    profile="readonly",
                    timeout_s=10.0,
                    cancel_grace_s=0.1,
                    env=_base_env({"FAKE_ACP_MODE": "stall_after_session_new"}),
                )
            finally:
                timer.cancel()
            elapsed_s = time.monotonic() - t1
            self.assertEqual(rc_s, 143, doc_s)
            self.assertEqual(doc_s["error_kind"], "terminated")
            self.assertLess(elapsed_s, 3.0, f"large prompt write SIGTERM stalled for {elapsed_s:.2f}s")

        # 3. Windows writer-thread path: timeout skips closing proc.stdin while writer thread is alive
        unblock = threading.Event()
        fake_stdin = mock.MagicMock()
        fake_stdin.fileno.return_value = 9999
        fake_stdout = mock.MagicMock()
        fake_stdout.readline.return_value = b""
        fake_stderr = mock.MagicMock()
        fake_stderr.read.return_value = b""
        fake_proc = mock.MagicMock()
        fake_proc.stdin = fake_stdin
        fake_proc.stdout = fake_stdout
        fake_proc.stderr = fake_stderr
        fake_proc.poll.return_value = 0
        fake_proc.returncode = 0

        orig_os_write = os.write

        def blocking_os_write(fd: int, data: Any) -> int:
            if fd != 9999:
                return orig_os_write(fd, data)
            unblock.wait(timeout=5.0)
            raise BrokenPipeError("unblocked after test")

        terminate_calls: List[Dict[str, Any]] = []

        def spy_terminate(proc: Any, job: Any, **kw: Any) -> None:
            terminate_calls.append(dict(kw))

        try:
            with mock.patch.object(acp_client.sys, "platform", "win32"), \
                    mock.patch.object(acp_client, "_can_use_win_jobs", return_value=False), \
                    mock.patch("mesh.adapters.acp_client.plat_perms.fchmod_private"), \
                    mock.patch(
                        "mesh.adapters.acp_client.open_regular_nofollow",
                        side_effect=lambda p, fl, mode=0o600, label="": os.open(p, fl, mode),
                    ), \
                    mock.patch("mesh.adapters.acp_client.subprocess.Popen", return_value=fake_proc), \
                    mock.patch("mesh.adapters.acp_client.os.write", side_effect=blocking_os_write), \
                    mock.patch("mesh.adapters.acp_client._terminate_child", side_effect=spy_terminate):
                rc_w, doc_w = acp_client.run_acp_session(
                    agent_argv=["fake"],
                    prompt_text="hi",
                    cwd=self.ws,
                    run_dir=self.run_dir,
                    profile="readonly",
                    timeout_s=0.15,
                    handshake_timeout_s=0.15,
                    env=_base_env(),
                )
        finally:
            unblock.set()
        self.assertEqual(rc_w, 124, doc_w)
        self.assertEqual(doc_w["error_kind"], "timeout")
        self.assertEqual(len(terminate_calls), 1)
        self.assertFalse(terminate_calls[0].get("close_stdin"))
        fake_stdin.close.assert_not_called()

    def test_stalled_stdin_in_wait_for_response_skips_cancel_and_preserves_writer_thread(self) -> None:
        # Review5 P2-3: when replying to session/request_permission inside _wait_for_response
        # stalls on stdin, stdin_stalled must prevent _cancel_active_prompt, prevent spawning
        # a second writer thread, and preserve the live writer thread reference.
        in_file = os.path.join(self.ws, "a.py")

        def _make_fake_stdout() -> Any:
            frames = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}).encode() + b"\n",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s_stall"}}).encode() + b"\n",
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": "s_stall",
                        "toolCall": {"toolCallId": "tc1", "kind": "edit", "locations": [{"path": in_file}]},
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                        ],
                    },
                }).encode() + b"\n",
            ]
            idx = 0
            stop_read = threading.Event()

            class _FakeStdout:
                def readline(self, _n: int = -1) -> bytes:
                    nonlocal idx
                    if idx < len(frames):
                        b = frames[idx]
                        idx += 1
                        return b
                    stop_read.wait(timeout=2.0)
                    return b""

                def close(self) -> None:
                    stop_read.set()

            return _FakeStdout(), stop_read

        # 1. Windows writer-thread path: 4th write (permission reply) blocks -> timeout,
        # NO session/cancel attempted, NO 5th write/thread spawned, proc.stdin NOT closed.
        unblock = threading.Event()
        fake_stdout_w, stop_read_w = _make_fake_stdout()
        fake_stdin_w = mock.MagicMock()
        fake_stdin_w.fileno.return_value = 9998
        fake_stderr_w = mock.MagicMock()
        fake_stderr_w.read.return_value = b""
        fake_proc_w = mock.MagicMock()
        fake_proc_w.stdin = fake_stdin_w
        fake_proc_w.stdout = fake_stdout_w
        fake_proc_w.stderr = fake_stderr_w
        fake_proc_w.poll.return_value = 0
        fake_proc_w.returncode = 0

        orig_os_write = os.write
        written_msgs_w: List[Dict[str, Any]] = []
        write_calls_w = 0

        def win_os_write(fd: int, data: Any) -> int:
            nonlocal write_calls_w
            if fd != 9998:
                return orig_os_write(fd, data)
            raw = bytes(data)
            write_calls_w += 1
            msg = json.loads(raw.decode("utf-8"))
            written_msgs_w.append(msg)
            # 1: initialize, 2: session/new, 3: session/prompt, 4: permission reply (blocks!)
            if write_calls_w >= 4:
                unblock.wait(timeout=5.0)
                raise BrokenPipeError("unblocked after test")
            return len(raw)

        terminate_calls_w: List[Dict[str, Any]] = []

        def spy_term_w(proc: Any, job: Any, **kw: Any) -> None:
            terminate_calls_w.append(dict(kw))
            stop_read_w.set()

        try:
            with mock.patch.object(acp_client.sys, "platform", "win32"), \
                    mock.patch.object(acp_client, "_can_use_win_jobs", return_value=False), \
                    mock.patch("mesh.adapters.acp_client.plat_perms.fchmod_private"), \
                    mock.patch(
                        "mesh.adapters.acp_client.open_regular_nofollow",
                        side_effect=lambda p, fl, mode=0o600, label="": os.open(p, fl, mode),
                    ), \
                    mock.patch("mesh.adapters.acp_client.subprocess.Popen", return_value=fake_proc_w), \
                    mock.patch("mesh.adapters.acp_client.os.write", side_effect=win_os_write), \
                    mock.patch("mesh.adapters.acp_client._terminate_child", side_effect=spy_term_w):
                rc_w, doc_w = acp_client.run_acp_session(
                    agent_argv=["fake"],
                    prompt_text="hi",
                    cwd=self.ws,
                    run_dir=self.run_dir,
                    profile="edit",
                    timeout_s=0.25,
                    handshake_timeout_s=0.25,
                    cancel_grace_s=1.0,
                    env=_base_env(),
                )
        finally:
            stop_read_w.set()
            unblock.set()

        self.assertEqual(rc_w, 124, doc_w)
        self.assertEqual(doc_w["error_kind"], "timeout")
        # Exactly 4 writes (init, session/new, session/prompt, stalled permission reply); never session/cancel!
        self.assertEqual(write_calls_w, 4, written_msgs_w)
        self.assertFalse(any(m.get("method") == "session/cancel" for m in written_msgs_w))
        events_w = Path(self.run_dir, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("session_cancel_sent", events_w)
        self.assertEqual(len(terminate_calls_w), 1)
        self.assertFalse(terminate_calls_w[0].get("close_stdin"))
        fake_stdin_w.close.assert_not_called()

        # 2. POSIX path: stalled permission reply sets stdin_stalled and skips session/cancel without extra grace delay
        if sys.platform != "win32":
            run_dir_p = os.path.join(self.tmp, "run_posix_stall")
            os.makedirs(run_dir_p, exist_ok=True)
            r_fd, w_fd = os.pipe()
            self.addCleanup(lambda: os.close(r_fd))
            fake_stdin_p = os.fdopen(w_fd, "wb", buffering=0)
            self.addCleanup(lambda: fake_stdin_p.close() if not fake_stdin_p.closed else None)
            fake_stdout_p, stop_read_p = _make_fake_stdout()
            fake_stderr_p = mock.MagicMock()
            fake_stderr_p.read.return_value = b""
            fake_proc_p = mock.MagicMock()
            fake_proc_p.stdin = fake_stdin_p
            fake_proc_p.stdout = fake_stdout_p
            fake_proc_p.stderr = fake_stderr_p
            fake_proc_p.poll.return_value = 0
            fake_proc_p.returncode = 0

            written_msgs_p: List[Dict[str, Any]] = []
            write_calls_p = 0

            def posix_os_write(fd: int, data: Any) -> int:
                nonlocal write_calls_p
                if fd != w_fd or fake_stdin_p.closed:
                    return orig_os_write(fd, data)
                raw = bytes(data)
                if write_calls_p >= 3:
                    raise BlockingIOError("simulated full stdin pipe")
                write_calls_p += 1
                written_msgs_p.append(json.loads(raw.decode("utf-8")))
                return len(raw)

            t0 = time.monotonic()
            try:
                with mock.patch("mesh.adapters.acp_client.subprocess.Popen", return_value=fake_proc_p), \
                        mock.patch("mesh.adapters.acp_client.os.write", side_effect=posix_os_write), \
                        mock.patch(
                            "mesh.adapters.acp_client._terminate_child",
                            side_effect=lambda *a, **kw: stop_read_p.set(),
                        ):
                    rc_p, doc_p = acp_client.run_acp_session(
                        agent_argv=["fake"],
                        prompt_text="hi",
                        cwd=self.ws,
                        run_dir=run_dir_p,
                        profile="edit",
                        timeout_s=0.2,
                        handshake_timeout_s=0.2,
                        cancel_grace_s=2.0,
                        env=_base_env(),
                    )
            finally:
                stop_read_p.set()
            elapsed_p = time.monotonic() - t0
            self.assertEqual(rc_p, 124, doc_p)
            self.assertEqual(doc_p["error_kind"], "timeout")
            self.assertFalse(any(m.get("method") == "session/cancel" for m in written_msgs_p))
            events_p = Path(run_dir_p, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("session_cancel_sent", events_p)
            # Must not stall for cancel_grace_s=2.0s after timeout_s=0.2s
            self.assertLess(elapsed_p, 1.5, f"stalled POSIX stdin waited {elapsed_p:.2f}s (cancel_grace_s leak)")

    def test_events_writer_never_appends_smaller_events_after_events_truncated(self) -> None:
        # Review5 P3-4: once events_truncated is written, smaller subsequent events must NOT be appended.
        ev_path = os.path.join(self.tmp, "trunc_events.jsonl")
        writer = acp_client._EventsWriter(ev_path, max_bytes=120, emit_stdout=False)
        try:
            writer.write_event({"event": "first", "n": 1})
            # Large event overflows max_bytes -> emits events_truncated
            writer.write_event({"event": "huge", "pad": "X" * 200})
            self.assertTrue(writer.truncated)
            # Tiny subsequent event must NOT be written even if written + len(line) <= max_bytes
            writer.write_event({"e": "tiny"})
        finally:
            writer.close()
        lines = [json.loads(ln) for ln in Path(ev_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(lines[-1]["event"], "events_truncated")
        self.assertFalse(any(ev.get("e") == "tiny" for ev in lines))

    def test_newline_free_stream_emits_stdout_activity_heartbeat_without_leaking_secrets(self) -> None:
        # Review4 P3-2: slow newline-free agent_message_chunk stream must emit rate-limited,
        # secret-free JSONL activity heartbeats to stdout before turn completion.
        recorded_stdout: List[tuple[float, str]] = []

        class _RecordingStdout:
            encoding = "utf-8"

            def write(self, s: str) -> int:
                recorded_stdout.append((time.monotonic(), s))
                return len(s)

            def flush(self) -> None:
                pass

        with mock.patch.object(sys, "stdout", _RecordingStdout()):
            rc, doc = acp_client.run_acp_session(
                agent_argv=_fake_agent_argv(),
                prompt_text="slow stream",
                cwd=self.ws,
                run_dir=self.run_dir,
                profile="readonly",
                timeout_s=10.0,
                heartbeat_interval_s=0.05,
                emit_stdout=True,
                env=_base_env({
                    "FAKE_ACP_MODE": "slow_newline_free_chunks",
                    "FAKE_ACP_CHUNK_DELAY_S": "0.08",
                }),
            )
        self.assertEqual(rc, 0, doc)
        self.assertIn("hello ", doc["final_text"])
        self.assertIn("world", doc["final_text"])
        self.assertIn("[REDACTED]", doc["final_text"])
        self.assertNotIn("sk-ant-api03-", doc["final_text"])
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890", doc["final_text"])

        # Every stdout line must be valid JSONL and never leak the split secret
        parsed_stdout_lines: List[Dict[str, Any]] = []
        stdout_text = "".join(s for _, s in recorded_stdout)
        self.assertNotIn("sk-ant-", stdout_text)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890", stdout_text)
        for line in stdout_text.splitlines():
            parsed_stdout_lines.append(json.loads(line))

        heartbeat_idxs = [i for i, ev in enumerate(parsed_stdout_lines) if ev.get("event") == "stream_activity"]
        finished_idxs = [i for i, ev in enumerate(parsed_stdout_lines) if ev.get("event") == "prompt_finished"]
        self.assertTrue(heartbeat_idxs, f"expected stream_activity heartbeat in stdout: {parsed_stdout_lines}")
        self.assertTrue(finished_idxs)
        self.assertLess(heartbeat_idxs[0], finished_idxs[0])

        # Heartbeats must stay stdout-only and not pollute acp-events.jsonl
        events_raw = Path(self.run_dir, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("stream_activity", events_raw)
        self.assertNotIn("sk-ant-", events_raw)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890", events_raw)

    def test_events_writer_symlink_returns_error_result_without_raising(self) -> None:
        # Review2 P3-5: pre-planted symlink at acp-events.jsonl fails closed into acp-result.json
        if sys.platform == "win32":
            self.skipTest("POSIX symlink test")
        target = os.path.join(self.tmp, "symlink_target.txt")
        with open(target, "w", encoding="utf-8") as f:
            f.write("untouched")
        events_path = os.path.join(self.run_dir, acp_client.ACP_EVENTS_FILENAME)
        os.symlink(target, events_path)

        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="hi",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            timeout_s=5.0,
            env=_base_env({"FAKE_ACP_MODE": "happy"}),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(doc["error_kind"], "io_error")
        self.assertIsNotNone(doc["error"])
        self.assertEqual(Path(target).read_text(encoding="utf-8"), "untouched")
        self.assertTrue(os.path.isfile(os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME)))

    def test_malformed_json_redacts_before_slicing_sample(self) -> None:
        # Review6 P2-1: malformed_json samples (both invalid JSON and non-object JSON)
        # must be redacted BEFORE slicing to 200 chars so secrets spanning index 200 never leak prefixes.
        exact_secret = "gemini_exact_secret_9876543210_TAIL"
        aiza_secret = "AIza" + "SyAbCdEfGhIjKlMn" + "OpQrStUvWxYz0123456789"
        url_secret = "url" + "secret_pass_" + "123456"
        sk_secret = "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"

        cases = [
            (
                "exact_env_invalid_json",
                "{" + ("P" * 189) + " " + exact_secret + " trailing",
                {"GEMINI_API_KEY": exact_secret},
                ["gemini_exact", "9876543210"],
            ),
            (
                "aiza_regex_invalid_json",
                "{" + ("Q" * 189) + " " + aiza_secret + " trailing",
                {},
                ["AIzaSyAbCd", "EfGhIjKlMn"],
            ),
            (
                "url_cred_invalid_json",
                "{" + ("R" * 172) + f" https://alice:{url_secret}@example.com/repo",
                {},
                ["urlsecret_", "pass_123456"],
            ),
            (
                "non_object_json_array_sk_token",
                json.dumps([("S" * 186) + " " + sk_secret]),
                {},
                ["sk-ant-api", "ABCDEFGHIJ"],
            ),
        ]

        for idx, (label, raw_line, extra_env, forbidden_fragments) in enumerate(cases):
            with self.subTest(case=label):
                rd = os.path.join(self.tmp, f"run_malformed_sec_{idx}")
                os.makedirs(rd, exist_ok=True)
                recorded_stdout: List[str] = []

                class _CapStdout:
                    encoding = "utf-8"

                    def write(self, s: str) -> int:
                        recorded_stdout.append(s)
                        return len(s)

                    def flush(self) -> None:
                        pass

                env = _base_env({
                    "FAKE_ACP_MODE": "malformed_json_custom",
                    "FAKE_ACP_MALFORMED_LINE": raw_line,
                    **extra_env,
                })
                with mock.patch.object(sys, "stdout", _CapStdout()):
                    rc, doc = acp_client.run_acp_session(
                        agent_argv=_fake_agent_argv(),
                        prompt_text="hi",
                        cwd=self.ws,
                        run_dir=rd,
                        profile="readonly",
                        timeout_s=5.0,
                        emit_stdout=True,
                        env=env,
                    )
                self.assertEqual(rc, 1, doc)
                self.assertEqual(doc["error_kind"], "malformed_json")
                self.assertEqual(doc["malformed_lines"], 1)

                events_raw = Path(rd, acp_client.ACP_EVENTS_FILENAME).read_text(encoding="utf-8")
                stdout_raw = "".join(recorded_stdout)
                for frag in forbidden_fragments:
                    self.assertNotIn(frag, events_raw, f"{label}: leaked {frag!r} in events")
                    self.assertNotIn(frag, stdout_raw, f"{label}: leaked {frag!r} in stdout")

                malformed_events = [
                    json.loads(ln)
                    for ln in events_raw.splitlines()
                    if ln.strip() and json.loads(ln).get("event") == "malformed_json"
                ]
                self.assertEqual(len(malformed_events), 1)
                sample = malformed_events[0]["sample"]
                self.assertLessEqual(len(sample), 200)
                self.assertIn("[REDACTED", sample)

    def test_stderr_tail_redacts_stream_before_truncation_boundaries(self) -> None:
        # Review6 P2-2: rolling stderr_tail must stream through StreamRedactor before tail trimming
        # so credentials straddling the max_stderr_bytes boundary (including evicted PEM headers) never leak.
        exact_secret = "gemini_exact_stderr_9876543210_SECRETSUFFIX"
        cases = [
            (
                "boundary_bearer",
                {},
                ["bearer_supersecret", "value_1234567890", "1234567890"],
                "TAIL_END_OK",
            ),
            (
                "boundary_url",
                {},
                ["urlpass_secret", "1234567890"],
                "TAIL_END_OK",
            ),
            (
                "boundary_token",
                {},
                ["sk-ant-api03", "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "1234567890"],
                "TAIL_END_OK",
            ),
            (
                "boundary_exact",
                {"GEMINI_API_KEY": exact_secret},
                ["gemini_exact_stderr", "9876543210_SECRETSUFFIX", "SECRETSUFFIX"],
                "TAIL_END_OK",
            ),
            (
                "boundary_pem",
                {},
                ["MIIEpAIBAAKCAQEA", "SECRETKEYBODYLINE"],
                "AFTER_PEM_OK",
            ),
        ]
        adapter = AgyAcpAdapter()
        for idx, (case_name, extra_env, forbidden, expected_tail) in enumerate(cases):
            with self.subTest(case=case_name):
                rd = os.path.join(self.tmp, f"run_stderr_sec_{idx}")
                os.makedirs(rd, exist_ok=True)
                rc, doc = acp_client.run_acp_session(
                    agent_argv=_fake_agent_argv(),
                    prompt_text="hi",
                    cwd=self.ws,
                    run_dir=rd,
                    profile="readonly",
                    timeout_s=5.0,
                    max_stderr_bytes=128,
                    env=_base_env({
                        "FAKE_ACP_MODE": "stderr_overflow_secrets",
                        "FAKE_ACP_STDERR_CASE": case_name,
                        **extra_env,
                    }),
                )
                self.assertEqual(rc, 1, doc)
                tail = doc["stderr_tail"]
                self.assertIn(expected_tail, tail)
                for frag in forbidden:
                    self.assertNotIn(frag, tail, f"{case_name}: leaked {frag!r} in stderr_tail={tail!r}")
                parsed = adapter.parse(rd)
                assert parsed.usage is not None
                parsed_tail = parsed.usage.get("stderr_tail", "")
                for frag in forbidden:
                    self.assertNotIn(frag, parsed_tail, f"{case_name}: leaked {frag!r} in parsed stderr_tail")

        # Direct unit test of _stderr_drainer_thread: multi-byte UTF-8 split across chunks
        # and trailing non-newline-terminated secret flushed cleanly on EOF.
        raw_stream_bytes = (
            ("é" * 40 + "\n").encode("utf-8")
            + (b"pass" + b"word=")
            + (b"nonl_tail_" + b"secret_9876543210")
        )

        class _ChunkedStream:
            def __init__(self, data: bytes, step: int = 3) -> None:
                self._data = data
                self._pos = 0
                self._step = step

            def read(self, _n: int = 4096) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                out = self._data[self._pos:self._pos + self._step]
                self._pos += self._step
                return out

        buf = bytearray()
        lock = threading.Lock()
        acp_client._stderr_drainer_thread(_ChunkedStream(raw_stream_bytes, step=3), buf, 64, lock, exact_values=[])
        lead = 0
        while lead < len(buf) and (buf[lead] & 0xC0) == 0x80:
            lead += 1
        decoded = bytes(buf[lead:]).decode("utf-8", errors="replace")
        self.assertIn("password=[REDACTED]", decoded)
        self.assertNotIn("nonl_tail_secret", decoded)
        self.assertNotIn("\ufffd", decoded)

    def test_permission_request_validates_phase_and_active_session_id(self) -> None:
        # Review6 P3-3: session/request_permission must fail closed outside session/prompt
        # or with missing/mismatched sessionId, without polluting tracked_tool_calls.
        trace_path = os.path.join(self.tmp, "perm_invalid_trace.jsonl")
        rc, doc = acp_client.run_acp_session(
            agent_argv=_fake_agent_argv(),
            prompt_text="check session validation",
            cwd=self.ws,
            run_dir=self.run_dir,
            profile="readonly",
            model="gemini-acp-pro",
            timeout_s=5.0,
            env=_base_env({
                "FAKE_ACP_MODE": "perm_invalid_session",
                "FAKE_ACP_ADVERTISE_MODEL": "1",
                "FAKE_ACP_TRACE": trace_path,
            }),
        )
        self.assertEqual(rc, 0, doc)
        self.assertEqual(doc["stop_reason"], "end_turn")
        self.assertEqual(doc["permission_allowed"], 1)
        self.assertEqual(doc["permission_denied"], 6)

        trace_entries = [
            json.loads(ln)
            for ln in Path(trace_path).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        by_phase = {e["perm_phase"]: e["reply"] for e in trace_entries if "perm_phase" in e}
        for denied_phase in ("initialize", "session/new", "session/set_config_option", "wrong_sid", "missing_sid"):
            self.assertIn(denied_phase, by_phase)
            self.assertEqual(
                by_phase[denied_phase]["result"],
                {"outcome": {"outcome": "cancelled"}},
                f"{denied_phase} must fail closed with cancelled",
            )
        # Valid read during session/prompt with active sessionId is allowed
        self.assertEqual(
            by_phase["valid_sid"]["result"],
            {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        # Follow-up reusing tc_spoof without kind must fail closed (wrong_sid must not pollute tracked_tool_calls)
        self.assertEqual(
            by_phase["spoof_followup"]["result"],
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )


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
            ("cancelled", "incomplete"),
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

        # 6. P3-3: timeout & terminated error_kinds map to incomplete
        for ek in ("timeout", "terminated"):
            with open(res_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "session_id": "sess_1",
                        "stop_reason": "cancelled",
                        "final_text": "",
                        "error": ek,
                        "error_kind": ek,
                    },
                    f,
                )
            res = self.adapter.parse(self.run_dir)
            self.assertEqual(res.vendor_exit_meaning, "incomplete", ek)

        # 7. P3-4: _scan_events_fallback bounds accumulated text size
        big_events = os.path.join(self.tmp, "big_events.jsonl")
        with open(big_events, "w", encoding="utf-8") as f:
            for i in range(20):
                f.write(
                    json.dumps({
                        "event": "session_update",
                        "params": {
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"chunk{i:02d}_" + ("Z" * 30)},
                            }
                        },
                    }) + "\n"
                )
        fb_bounded = _scan_events_fallback(big_events, max_text_bytes=128)
        self.assertTrue(fb_bounded["text_truncated"])
        self.assertLessEqual(len(fb_bounded["text"].encode("utf-8")), 128)

        # 8. Review2 P3-1: non-numeric counters in acp-result.json must never raise
        with open(res_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "schema_version": 1,
                    "session_id": "sess_corrupt_cnt",
                    "stop_reason": "end_turn",
                    "final_text": "still parsed",
                    "error": None,
                    "permission_allowed": "not-an-int",
                    "permission_denied": {"bad": 1},
                    "malformed_lines": "NaN",
                    "oversized_lines": ["oops"],
                },
                f,
            )
        r_corrupt = self.adapter.parse(self.run_dir)
        self.assertIsNone(r_corrupt.vendor_exit_meaning)
        self.assertEqual(r_corrupt.final_text, "still parsed")
        assert r_corrupt.usage is not None
        self.assertEqual(r_corrupt.usage["permission_allowed"], 0)
        self.assertEqual(r_corrupt.usage["permission_denied"], 0)
        self.assertNotIn("malformed_lines", r_corrupt.usage)
        self.assertNotIn("oversized_lines", r_corrupt.usage)

        # 9. Review5 P3-6: parse() re-redacts doc["usage"] for defense in depth
        with open(res_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "schema_version": 1,
                    "session_id": "sess_usage_sec",
                    "stop_reason": "end_turn",
                    "final_text": "ok",
                    "error": None,
                    "usage": {
                        "inputTokens": 42,
                        "api_key": "raw-usage-secret-should-redact",
                        "note": "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
                    },
                },
                f,
            )
        r_usec = self.adapter.parse(self.run_dir)
        assert r_usec.usage is not None
        self.assertEqual(r_usec.usage["inputTokens"], 42)
        usage_json = json.dumps(r_usec.usage["agent_usage"])
        self.assertNotIn("raw-usage-secret-should-redact", usage_json)
        self.assertNotIn("sk-ant-api03-", usage_json)
        self.assertIn("[REDACTED]", usage_json)

    def test_scan_events_fallback_redacts_before_clipping(self) -> None:
        # Review6 P3-4a: _scan_events_fallback must redact BEFORE clipping to max_text_bytes
        # so unredacted/tampered event logs cannot leak secret prefixes at the truncation boundary.
        ev_path = os.path.join(self.tmp, "tampered_events_fallback.jsonl")
        with open(ev_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "event": "session_update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": ("A" * 84) + " sk-ant-api03-"},
                    }
                },
            }) + "\n")
            f.write(json.dumps({
                "event": "session_update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 trailing_overflow\n"},
                    }
                },
            }) + "\n")
            f.write(json.dumps({
                "event": "prompt_finished",
                "stop_reason": "err sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
            }) + "\n")
        fb = _scan_events_fallback(ev_path, max_text_bytes=96)
        self.assertTrue(fb["text_truncated"])
        self.assertLessEqual(len(fb["text"].encode("utf-8")), 96)
        self.assertNotIn("sk-ant-api", fb["text"])
        self.assertNotIn("ABCDEFGHIJ", fb["text"])
        self.assertIn("[REDACTED", fb["text"])
        self.assertNotIn("sk-ant-api", fb["stop_reason"] or "")

        # URL credential straddling max_text_bytes
        ev_url_path = os.path.join(self.tmp, "tampered_events_url.jsonl")
        with open(ev_url_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "event": "session_update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {
                            "type": "text",
                            "text": ("B" * 74) + " https://alice:fb_url_secret_987654@example.com/x\n",
                        },
                    }
                },
            }) + "\n")
        fb_url = _scan_events_fallback(ev_url_path, max_text_bytes=96)
        self.assertTrue(fb_url["text_truncated"])
        self.assertLessEqual(len(fb_url["text"].encode("utf-8")), 96)
        self.assertNotIn("fb_url_secret", fb_url["text"])

    def test_parse_bounds_and_validates_model_requested_and_agent_exit_code(self) -> None:
        # Review6 P3-4b: parse() must type-check, redact, and bound model_requested / agent_exit_code /
        # stop_reason / error_kind for defense in depth against tampered acp-result.json.
        res_path = os.path.join(self.run_dir, acp_client.ACP_RESULT_FILENAME)

        # 1. Wrong types (non-str model_requested, bool/str agent_exit_code) are dropped
        for bad_rc in (True, False, "0", {"rc": 1}, [0]):
            with open(res_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "session_id": "sess_type_check",
                        "stop_reason": "end_turn",
                        "final_text": "ok",
                        "error": None,
                        "model_requested": {"api_key": "raw-dict-secret-never-copy"},
                        "model_applied": True,
                        "agent_exit_code": bad_rc,
                    },
                    f,
                )
            r_bad_types = self.adapter.parse(self.run_dir)
            assert r_bad_types.usage is not None
            self.assertNotIn("model_requested", r_bad_types.usage)
            self.assertNotIn("model_applied", r_bad_types.usage)
            self.assertNotIn("agent_exit_code", r_bad_types.usage)
            self.assertNotIn("raw-dict-secret-never-copy", json.dumps(r_bad_types.usage))

        # 2. Secret + oversized strings in model_requested, stop_reason, error_kind are redacted & bounded;
        # valid negative POSIX signal agent_exit_code (e.g. -15) is preserved.
        with open(res_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "schema_version": 1,
                    "session_id": "sess_bound_check",
                    "stop_reason": "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 " + ("S" * 600),
                    "final_text": "ok",
                    "error": None,
                    "error_kind": "https://user:kindpass_999@example.com/e " + ("E" * 600),
                    "model_requested": "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 " + ("M" * 600),
                    "model_applied": False,
                    "agent_exit_code": -15,
                },
                f,
            )
        r_bound = self.adapter.parse(self.run_dir)
        assert r_bound.usage is not None
        self.assertEqual(r_bound.usage["agent_exit_code"], -15)
        for field in ("model_requested", "stop_reason", "error_kind"):
            val = r_bound.usage[field]
            self.assertIsInstance(val, str)
            self.assertLessEqual(len(val), 520, field)
            self.assertTrue(val.endswith("...[truncated]"), field)
            self.assertNotIn("sk-ant-api03-", val, field)
            self.assertNotIn("kindpass_999", val, field)
            self.assertIn("[REDACTED]", val, field)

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

        # Review5 P3-7: colon-suffixed help entry ("  acp: ...") probes as partially_verified
        def fake_ro_colon(argv: List[str], timeout_s: float = 5.0, **_kw: Any) -> ReadonlyCmdResult:
            if argv[1:] == ["--version"]:
                return ReadonlyCmdResult(0, "agy 1.6.0\n", "", "h1", "agy 1.6.0\n")
            help_txt = "Usage: agy [command]\nCommands:\n  acp: Run ACP stdio server\n"
            return ReadonlyCmdResult(0, help_txt, "", "h2", help_txt)

        with mock.patch.object(AgyAcpAdapter, "resolve_binary", return_value="/fake/bin/agy"), \
                mock.patch("mesh.adapters.agy_acp.run_readonly_cmd", side_effect=fake_ro_colon):
            p_col = self.adapter.probe()
        self.assertEqual(p_col.status, "partially_verified")
        self.assertEqual(p_col.capabilities["headless"]["verification"], "help")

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
            if ad_self.id in ("claude", "agy", "agy-acp"):
                return f"/fake/bin/{ad_self.binary_names[0]}"
            return None

        def fake_cmd(argv: List[str], timeout_s: float = 5.0, **_kw: Any) -> ReadonlyCmdResult:
            return ReadonlyCmdResult(0, "1.6.0", "", "h", "1.6.0")

        mocked_auth = {"state": "unknown", "method": "none", "detail": "mocked"}
        with mock.patch("mesh.adapters.base.Adapter.resolve_binary", new=fake_resolve), \
                mock.patch("mesh.adapters.base.run_readonly_cmd", side_effect=fake_cmd), \
                mock.patch("mesh.adapters.claude.run_readonly_cmd", side_effect=fake_cmd), \
                mock.patch.object(DesktopBridge, "_passive_cli_auth_probe", return_value=mocked_auth):
            res = bridge.detect_local_clis()

        self.assertTrue(res["ok"], res)
        by_id = {item["id"]: item for item in res["data"]["clis"]}
        self.assertIn("agy-acp", by_id)
        self.assertTrue(by_id["agy-acp"]["installed"])
        self.assertFalse(by_id["agy-acp"]["can_lead_eligible"])
        self.assertNotIn("agy-acp", res["data"]["eligible_leads"])
        self.assertIn("claude", res["data"]["eligible_leads"])
        # Review2 P3-5: agy and agy-acp share /fake/bin/agy, so installed_count deduplicates them (claude + agy = 2)
        self.assertEqual(res["data"]["installed_count"], 2)


if __name__ == "__main__":
    unittest.main()
