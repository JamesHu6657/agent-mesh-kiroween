"""Unit/DB/supervisor/recovery/authz regression tests for batch7 PR #43 review findings (r1)."""

import json
import os
import select
import signal
import subprocess
import sys
import time
import unittest
from typing import Any, Dict, Optional

import mesh.constants as c
from mesh.core.auth import generate_run_token
from mesh.core.authz import check_authz
from mesh.core.clock import now_iso_utc
from mesh.core.db import transaction
from mesh.core.proc import get_proc_stat
from mesh.daemon import recovery, supervisor, terminate
from mesh.daemon.handlers.base import HandlerContext
from mesh.daemon.handlers.project import handle_project_cancel
from mesh.daemon.handlers.run import handle_run_release
from mesh.daemon.handlers.task import handle_task_reject
from mesh.daemon.server import DaemonServer
from mesh.errors import MeshError
from tests.unit.test_batch7_g2 import _Batch7G2Base, _is_pid_dead, _wait_until

# Tests spawn real child processes and scan real /proc: hold host-wide /proc lock shared.
MESH_PROC_LOCK = "shared"


class TestBatch7PR43R1Unit(_Batch7G2Base):
    """Focused unit tests for PR #43 review findings (P1-1, P1-3, P2-1, P2-2)."""

    _home_prefix = "mh-pr43r1-u-"

    def _make_lead_turn_run(
        self,
        run_id: str,
        wrapper_pid: Optional[int],
        pgid: Optional[int],
        wrapper_st: Optional[int],
        status: str = "running",
        exit_info: Optional[Dict[str, Any]] = None,
        stdout_text: str = "",
        deadline_at: Optional[str] = None,
        assignment_id: str = "lead_1",
        with_wake_row: bool = False,
    ) -> str:
        run_dir = os.path.join(self.home, "runs", run_id)
        os.makedirs(run_dir, mode=0o700, exist_ok=True)
        if exit_info is not None:
            with open(os.path.join(run_dir, "exit.json"), "w", encoding="utf-8") as f:
                json.dump(exit_info, f)
        if stdout_text:
            with open(os.path.join(run_dir, "stdout.log"), "w", encoding="utf-8") as f:
                f.write(stdout_text)
        now = now_iso_utc()
        _, lookup, tok_hash = generate_run_token()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO runs (id, kind, project_id, agent_id, attempt, fence, adapter, status, "
                "boot_id, wrapper_pid, pgid, proc_starttime, run_dir, started_at, deadline_at, lead_assignment_id) "
                "VALUES (?, 'lead_turn', 'prj_1', 'agt_1', 0, 1, 'fake', ?, 'boot_cur', ?, ?, ?, ?, ?, ?, ?);",
                (run_id, status, wrapper_pid, pgid, wrapper_st, run_dir, now, deadline_at or now_iso_utc(time.time() + 300), assignment_id),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO leases (key, run_id, holder_kind, holder, agent_id, fence, acquired_at, expires_at, heartbeat_at) "
                "VALUES ('leadturn:prj_1', ?, 'meshd', 'boot_cur', 'agt_1', 1, ?, ?, ?);",
                (run_id, now, now_iso_utc(time.time() + 300), now),
            )
            self.conn.execute(
                "INSERT INTO credentials (id, principal_id, kind, lookup, secret_hash, scope_json, created_at, expires_at) "
                "VALUES (?, 'agt_1', 'run_token', ?, ?, ?, ?, ?);",
                (
                    f"cred_{run_id}",
                    lookup,
                    tok_hash,
                    json.dumps({"role": "lead", "project_id": "prj_1", "lead_assignment_id": assignment_id}),
                    now,
                    now_iso_utc(time.time() + 300),
                ),
            )
            if with_wake_row:
                self.conn.execute(
                    "INSERT INTO outbox (id, event_seq, recipient_id, channel, dedup_key, project_id, type, payload_json, "
                    "status, delivering_run_id, attempts, next_attempt_at, created_at) "
                    "VALUES (?, 1, 'agt_1', 'lead_wake', ?, 'prj_1', 'task.failed', '{}', 'delivering', ?, 0, ?, ?);",
                    (f"msg_{run_id}", f"wake:{run_id}", run_id, now, now),
                )
        return run_dir

    # ------------------------------------------------------------------
    # P1-3: seen_held() must allow release after crash recovery even when
    # seen.json has reason='spawn_abort_pending', while still refusing when
    # run_id is in supervisor._SPAWN_ABORTS.
    # ------------------------------------------------------------------
    @unittest.skipUnless(sys.platform != "win32", "POSIX os.fork/PGID detached carrier and select() pipe helper (Windows carrier termination covered in test_win_close_gate_jobs)")
    def test_p1_3_seen_held_allows_release_after_spawn_abort_recovery(self) -> None:
        run_id = "run_p13"
        run_dir = os.path.join(self.home, "runs", run_id)
        os.makedirs(run_dir, mode=0o700, exist_ok=True)
        grp = self._spawn_detached_group(run_id, keep_env=False)
        self._stop_group_leader(grp)

        now = now_iso_utc()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO tasks (id, project_id, title, spec, kind, status, assignee_agent_id, model, "
                "profile, timeout_s, max_attempts, attempt, fence_seq, created_by, created_at, updated_at) "
                "VALUES ('tsk_p13', 'prj_1', 'T13', 'S', 'general', 'running', 'agt_1', 'model-a', "
                "'edit', 600, 3, 1, 1, 'usr_1', ?, ?);",
                (now, now),
            )
            self.conn.execute(
                "INSERT INTO runs (id, kind, task_id, project_id, agent_id, attempt, fence, adapter, status, "
                "boot_id, wrapper_pid, pgid, proc_starttime, run_dir, started_at, deadline_at) "
                "VALUES (?, 'task', 'tsk_p13', 'prj_1', 'agt_1', 1, 1, 'fake', 'running', 'boot_old', ?, ?, ?, ?, ?, ?);",
                (run_id, grp["wrapper_pid"], grp["pgid"], grp["wrapper_st"], run_dir, now, now),
            )
            self.conn.execute(
                "INSERT INTO leases (key, run_id, holder_kind, holder, agent_id, fence, acquired_at, expires_at, heartbeat_at) "
                "VALUES ('task:tsk_p13', ?, 'meshd', 'boot_old', 'agt_1', 1, ?, ?, ?);",
                (run_id, now, now, now),
            )
        with open(os.path.join(run_dir, "seen.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"mesh_seen_marker": "unusable", "run_id": run_id, "reason": "spawn_abort_pending", "prior_members": []},
                f,
            )

        summary = recovery.recover(self.conn, self.home, "boot_cur")
        self.assertGreaterEqual(summary["runs_terminating"], 1)
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?;", (run_id,)).fetchone()
        self.assertTrue(supervisor.seen_hold(run))
        ev = self.conn.execute(
            "SELECT payload_json FROM events WHERE run_id = ? AND type = 'run.seen_unusable';", (run_id,)
        ).fetchone()
        self.assertIsNotNone(ev)

        # In-process _SPAWN_ABORTS guard still returns False.
        supervisor._SPAWN_ABORTS[run_id] = object()  # type: ignore[assignment]
        try:
            self.assertFalse(supervisor.seen_held(run, self.home))
        finally:
            supervisor._SPAWN_ABORTS.pop(run_id, None)

        # After crash recovery (_SPAWN_ABORTS empty), only envless occupant remains -> seen_held is True!
        self.assertTrue(supervisor.seen_held(run, self.home))

        ctx = HandlerContext(
            conn=self.conn,
            principal={"id": "usr_1", "kind": "user", "name": "user"},
            actor_kind="user",
            via="direct",
            request_id="req_p13",
            home=self.home,
            cmd="run.release",
            args={"run_id": run_id, "force_seen_unusable": True},
            testing_mode=True,
        )
        with transaction(self.conn):
            res = handle_run_release(ctx)
        self.assertTrue(res.data["released"])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM leases WHERE key = 'task:tsk_p13';").fetchone())
        self.assertEqual(self.conn.execute("SELECT status FROM runs WHERE id = ?;", (run_id,)).fetchone()["status"], "lost")

    # ------------------------------------------------------------------
    # P1-1: handle_task_reject checks spec+rework prompt length for launch agents
    # ------------------------------------------------------------------
    def test_p1_1_reject_checks_spec_prompt_length_for_launch(self) -> None:
        kiro_name = "kiro-cli.cmd" if sys.platform == "win32" else "kiro-cli"
        kiro_bin = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "shims", kiro_name))
        now = now_iso_utc()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO settings (key, value_json, updated_at, updated_by) "
                "VALUES ('adapter.evidence_mode', '\"warn\"', ?, 'usr_1');",
                (now,),
            )
            self.conn.execute(
                "INSERT INTO principals (id, kind, name, created_at) VALUES ('agt_kiro', 'agent', 'kirow', ?);",
                (now,),
            )
            self.conn.execute(
                "INSERT INTO agents (id, adapter, binary_path, delivery, can_lead, default_profile, "
                "max_unapproved_profile, default_model, allowed_models_json, max_concurrency, created_at, updated_at) "
                "VALUES ('agt_kiro', 'kiro', ?, 'launch', 0, 'readonly', 'dev', 'claude-sonnet-4.5', "
                "'[\"claude-sonnet-4.5\"]', 1, ?, ?);",
                (kiro_bin, now, now),
            )
            # 98,500-byte spec fits <= 100,000, but 2,000-byte deliverable summary + 1,000-byte reject reason exceeds 100,000.
            self.conn.execute(
                "INSERT INTO tasks (id, project_id, title, spec, kind, status, assignee_agent_id, model, "
                "profile, timeout_s, max_attempts, attempt, fence_seq, deliverable_json, created_by, created_at, updated_at) "
                "VALUES ('tsk_len', 'prj_1', 'Long Kiro', ?, 'general', 'submitted', 'agt_kiro', 'claude-sonnet-4.5', "
                "'readonly', 600, 3, 1, 1, ?, 'usr_1', ?, ?);",
                (
                    "S" * 98_500,
                    json.dumps({"deliverable": {"summary": "D" * 2_000}, "submitted_by": "agt_kiro"}),
                    now,
                    now,
                ),
            )

        ctx = HandlerContext(
            conn=self.conn,
            principal={"id": "usr_1", "kind": "user", "name": "user"},
            actor_kind="user",
            via="direct",
            request_id="req_p11_len",
            home=self.home,
            cmd="task.reject",
            args={"task_id": "tsk_len", "reason": "R" * 1_000},
            testing_mode=True,
        )
        with self.assertRaises(MeshError) as cm:
            with transaction(self.conn):
                handle_task_reject(ctx)
        self.assertEqual(cm.exception.code, c.PROMPT_TOO_LONG)
        self.assertEqual(
            self.conn.execute("SELECT status FROM tasks WHERE id = 'tsk_len';").fetchone()["status"],
            "submitted",
        )

    # ------------------------------------------------------------------
    # P2-1: _check_lead_run_token matches persistent token semantics:
    # allow completed (deliver/prune) and paused ops, block only cancelled.
    # ------------------------------------------------------------------
    def test_p2_1_lead_run_token_completed_paused_vs_cancelled(self) -> None:
        principal = {
            "id": "agt_1",
            "kind": "agent",
            "name": "worker",
            "capabilities": ["intake"],
            "scope": {"role": "lead", "project_id": "prj_1", "lead_assignment_id": "lead_1"},
        }
        now = now_iso_utc()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO tasks (id, project_id, title, spec, kind, status, assignee_agent_id, model, "
                "profile, timeout_s, max_attempts, attempt, fence_seq, created_by, created_at, updated_at) "
                "VALUES ('tsk_p21', 'prj_1', 'T21', 'S', 'general', 'assigned', 'agt_1', 'model-a', "
                "'edit', 600, 3, 0, 0, 'usr_1', ?, ?);",
                (now, now),
            )

        # 1. Completed project: project.deliver and workspace.prune pass authz for both token & run_token.
        with transaction(self.conn):
            self.conn.execute("UPDATE projects SET status = 'completed' WHERE id = 'prj_1';")
        for cmd, kwargs in (
            ("project.deliver", {"project_id": "prj_1"}),
            ("workspace.prune", {"project_id": "prj_1"}),
        ):
            check_authz(self.conn, cmd, principal, "agent", "token", **kwargs)
            check_authz(self.conn, cmd, principal, "agent", "run_token", **kwargs)

        # 2. Paused project: task.* and workspace.prune pass authz for both token & run_token.
        with transaction(self.conn):
            self.conn.execute("UPDATE projects SET status = 'paused' WHERE id = 'prj_1';")
        for cmd, kwargs in (
            ("task.create", {"project_id": "prj_1"}),
            ("task.assign", {"project_id": "prj_1", "task_id": "tsk_p21"}),
            ("task.reassign", {"project_id": "prj_1", "task_id": "tsk_p21"}),
            ("task.cancel", {"project_id": "prj_1", "task_id": "tsk_p21"}),
            ("workspace.prune", {"project_id": "prj_1"}),
            ("project.deliver", {"project_id": "prj_1"}),
            ("inbox.ack", {}),
        ):
            check_authz(self.conn, cmd, principal, "agent", "token", **kwargs)
            check_authz(self.conn, cmd, principal, "agent", "run_token", **kwargs)

        # 3. Cancelled project: run_token blocks mutating cmds immediately with PROJECT_NOT_ACTIVE.
        with transaction(self.conn):
            self.conn.execute("UPDATE projects SET status = 'cancelled' WHERE id = 'prj_1';")
        for cmd, kwargs in (
            ("task.create", {"project_id": "prj_1"}),
            ("workspace.prune", {"project_id": "prj_1"}),
            ("project.deliver", {"project_id": "prj_1"}),
            ("intake.submit", {"project_id": "prj_1"}),
        ):
            with self.assertRaises(MeshError) as cm:
                check_authz(self.conn, cmd, principal, "agent", "run_token", **kwargs)
            self.assertEqual(cm.exception.code, c.PROJECT_NOT_ACTIVE)

    # ------------------------------------------------------------------
    # P2-2: lead_turn termination during leftovers, gone, and starting windows
    # ------------------------------------------------------------------
    @unittest.skipUnless(sys.platform != "win32", "POSIX os.fork/PGID detached carrier and select() pipe helper (Windows carrier termination covered in test_win_close_gate_jobs)")
    def test_p2_2_lead_turn_cancel_during_leftovers_window(self) -> None:
        run_id = "run_lt_left"
        grp = self._spawn_detached_group(run_id, keep_env=True)
        # Unknown cmd (config.set) in mesh-actions would trigger lead.action_failed -> lead_wake if executed!
        stdout_actions = '```mesh-actions\n[{"cmd": "config.set", "args": {"key": "k", "value": "1"}}]\n```\n'
        self._make_lead_turn_run(
            run_id,
            wrapper_pid=grp["wrapper_pid"],
            pgid=grp["pgid"],
            wrapper_st=grp["wrapper_st"],
            exit_info={"exit_code": 0, "signal": None, "ended_at": now_iso_utc()},
            stdout_text=stdout_actions,
            with_wake_row=True,
        )
        self._stop_group_leader(grp)
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?;", (run_id,)).fetchone()

        # First watch starts leftovers termination.
        self.assertIsNone(supervisor._watch_lead_turn(self.conn, self.home, run))
        t = terminate.get(run_id)
        self.assertIsNotNone(t)
        self.assertEqual(t.end_reason, "leftovers")

        # Now cancel the project and apply DaemonServer effects -> t.end_reason upgraded to project_cancelled.
        srv = DaemonServer(home=self.home, testing_mode=True)
        srv.db_conn = self.conn
        ctx = HandlerContext(
            conn=self.conn,
            principal={"id": "usr_1", "kind": "user", "name": "user"},
            actor_kind="user",
            via="direct",
            request_id="req_p22_cancel",
            home=self.home,
            cmd="project.cancel",
            args={"project_id": "prj_1"},
            testing_mode=True,
        )
        with transaction(self.conn):
            handle_project_cancel(ctx)
        srv.execute_effects(ctx.effects)
        self.assertEqual(terminate.get(run_id).end_reason, "project_cancelled")

        # Kill leftover child and advance until closed -> killed / project_cancelled, 0 actions run, 0 pending wakes.
        self._kill_pid(grp["member_pid"], grp["member_st"])
        self.assertTrue(
            _wait_until(
                lambda: (
                    supervisor.advance_terminations(self.conn, self.home),
                    self.conn.execute("SELECT status FROM runs WHERE id = ?;", (run_id,)).fetchone()["status"] == "killed",
                )[1],
                timeout=5.0,
            )
        )
        closed = self.conn.execute("SELECT status, end_reason FROM runs WHERE id = ?;", (run_id,)).fetchone()
        self.assertEqual((closed["status"], closed["end_reason"]), ("killed", "project_cancelled"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ? AND type = 'lead.action_result';", (run_id,)).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM outbox WHERE project_id = 'prj_1' AND channel = 'lead_wake' AND status = 'pending';").fetchone()[0],
            0,
        )

    @unittest.skipUnless(sys.platform != "win32", "POSIX os.fork/PGID detached carrier and select() pipe helper (Windows carrier termination covered in test_win_close_gate_jobs)")
    def test_p2_2_lead_turn_set_lead_finalize_fallback_and_gone_no_leftovers(self) -> None:
        # Case A: _finalize_termination fallback when lead was superseded while t.end_reason was still 'leftovers'.
        run_id = "run_lt_sup"
        grp = self._spawn_detached_group(run_id, keep_env=True)
        stdout_actions = '```mesh-actions\n[{"cmd": "config.set", "args": {"key": "k", "value": "1"}}]\n```\n'
        self._make_lead_turn_run(
            run_id,
            wrapper_pid=grp["wrapper_pid"],
            pgid=grp["pgid"],
            wrapper_st=grp["wrapper_st"],
            exit_info={"exit_code": 0, "signal": None, "ended_at": now_iso_utc()},
            stdout_text=stdout_actions,
        )
        self._stop_group_leader(grp)
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?;", (run_id,)).fetchone()
        supervisor._watch_lead_turn(self.conn, self.home, run)
        self.assertEqual(terminate.get(run_id).end_reason, "leftovers")

        # Simulate lead superseded in DB directly (bypassing _terminate_lead_turn).
        now = now_iso_utc()
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO principals (id, kind, name, created_at) VALUES ('agt_2', 'agent', 'lead2', ?);",
                (now,),
            )
            self.conn.execute(
                "INSERT INTO agents (id, adapter, delivery, can_lead, default_profile, max_unapproved_profile, "
                "default_model, allowed_models_json, max_concurrency, created_at, updated_at) "
                "VALUES ('agt_2', 'fake', 'launch', 1, 'edit', 'dev', 'model-a', '[\"model-a\"]', 2, ?, ?);",
                (now, now),
            )
            self.conn.execute("UPDATE lead_assignments SET ended_at = ?, ended_reason = 'switch' WHERE id = 'lead_1';", (now,))
            self.conn.execute(
                "INSERT INTO lead_assignments (id, project_id, agent_id, assigned_by, via, started_at) "
                "VALUES ('lead_2', 'prj_1', 'agt_2', 'usr_1', 'direct', ?);",
                (now,),
            )

        self._kill_pid(grp["member_pid"], grp["member_st"])
        self.assertTrue(
            _wait_until(
                lambda: (
                    supervisor.advance_terminations(self.conn, self.home),
                    self.conn.execute("SELECT status FROM runs WHERE id = ?;", (run_id,)).fetchone()["status"] == "killed",
                )[1],
                timeout=5.0,
            )
        )
        closed = self.conn.execute("SELECT status, end_reason FROM runs WHERE id = ?;", (run_id,)).fetchone()
        self.assertEqual((closed["status"], closed["end_reason"]), ("killed", "lead_superseded"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ? AND type = 'lead.action_result';", (run_id,)).fetchone()[0],
            0,
        )

        # Case B: _watch_lead_turn gone path with NO leftovers when project is already cancelled.
        run_gone = "run_lt_gone"
        dead = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={},
        )
        dead_st = int((get_proc_stat(dead.pid) or {"starttime": 1})["starttime"])
        dead.wait(timeout=5)
        self.assertTrue(_wait_until(lambda: _is_pid_dead(dead.pid, dead_st, dead), timeout=5.0))
        self._make_lead_turn_run(
            run_gone,
            wrapper_pid=dead.pid,
            pgid=dead.pid,
            wrapper_st=dead_st,
            exit_info={"exit_code": 0, "signal": None, "ended_at": now_iso_utc()},
            stdout_text=stdout_actions,
            assignment_id="lead_2",
        )
        with transaction(self.conn):
            self.conn.execute("UPDATE projects SET status = 'cancelled' WHERE id = 'prj_1';")
        run_g = self.conn.execute("SELECT * FROM runs WHERE id = ?;", (run_gone,)).fetchone()
        self.assertTrue(
            _wait_until(
                lambda: (
                    supervisor._watch_one(self.conn, self.home, run_g),
                    self.conn.execute("SELECT status FROM runs WHERE id = ?;", (run_gone,)).fetchone()["status"] == "killed",
                )[1],
                timeout=5.0,
                step=terminate.POLL_S / 2.0,
            )
        )
        closed_g = self.conn.execute("SELECT status, end_reason FROM runs WHERE id = ?;", (run_gone,)).fetchone()
        self.assertEqual((closed_g["status"], closed_g["end_reason"]), ("killed", "project_cancelled"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ? AND type = 'lead.action_result';", (run_gone,)).fetchone()[0],
            0,
        )

    @unittest.skipUnless(sys.platform != "win32", "POSIX os.fork/PGID detached carrier and select() pipe helper (Windows carrier termination covered in test_win_close_gate_jobs)")
    def test_p2_2_terminate_lead_turn_starting_window_and_expired_leftovers_control(self) -> None:
        # Subcase A: starting window (wrapper_pid IS NULL in DB, wrapper.json on disk)
        run_start = "run_lt_start"
        wrap = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={"MESH_RUN_ID": run_start},
        )
        wrap_st = int(get_proc_stat(wrap.pid)["starttime"])
        self.addCleanup(lambda: (self._kill_pid(wrap.pid, wrap_st), wrap.wait(timeout=5)))
        run_dir = self._make_lead_turn_run(
            run_start, wrapper_pid=None, pgid=None, wrapper_st=None, status="starting"
        )
        with open(os.path.join(run_dir, "wrapper.json"), "w", encoding="utf-8") as f:
            json.dump({"pid": wrap.pid, "pgid": wrap.pid, "starttime": wrap_st}, f)

        srv = DaemonServer(home=self.home, testing_mode=True)
        srv.db_conn = self.conn
        srv._terminate_lead_turn(run_start, "project_cancelled")
        t = terminate.get(run_start)
        self.assertIsNotNone(t)
        self.assertEqual(t.end_reason, "project_cancelled")
        wrap.wait(timeout=5)
        terminate.forget(run_start)

        # Subcase B (control): exited-0 lead turn with expired deadline_at & leftovers still closes as exited.
        run_ctrl = "run_lt_ctrl"
        grp = self._spawn_detached_group(run_ctrl, keep_env=True)
        self._make_lead_turn_run(
            run_ctrl,
            wrapper_pid=grp["wrapper_pid"],
            pgid=grp["pgid"],
            wrapper_st=grp["wrapper_st"],
            exit_info={"exit_code": 0, "signal": None, "ended_at": now_iso_utc()},
            deadline_at=now_iso_utc(time.time() - 60),
        )
        self._stop_group_leader(grp)
        run_c = self.conn.execute("SELECT * FROM runs WHERE id = ?;", (run_ctrl,)).fetchone()
        supervisor._watch_lead_turn(self.conn, self.home, run_c)
        self.assertEqual(terminate.get(run_ctrl).end_reason, "leftovers")
        self._kill_pid(grp["member_pid"], grp["member_st"])
        self.assertTrue(
            _wait_until(
                lambda: (
                    supervisor.advance_terminations(self.conn, self.home),
                    self.conn.execute("SELECT status FROM runs WHERE id = ?;", (run_ctrl,)).fetchone()["status"] == "exited",
                )[1],
                timeout=5.0,
            )
        )
        ctrl_row = self.conn.execute("SELECT status, end_reason FROM runs WHERE id = ?;", (run_ctrl,)).fetchone()
        self.assertEqual((ctrl_row["status"], ctrl_row["end_reason"]), ("exited", "exited"))


if __name__ == "__main__":
    unittest.main()
