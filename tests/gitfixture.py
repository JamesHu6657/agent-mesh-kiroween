"""Hermetic git fixtures for the M2 workspace/merge tests (checklist section K, fixture K0).

Safety rule (hard, enforced by assertions in this module):

- Never point any helper at the Mesh checkout (or any worktree of it) or at any directory outside
  `/tmp/mh-*`. Every git call made here has an explicit `cwd` under the fixture base
  directory. Before a process starts, `git()` also refuses the repository-selecting
  options `-C`, `--git-dir`/`--git-dir=*`, `--work-tree`/`--work-tree=*` and any
  *absolute* path argument that is not under `/tmp/mh-`. Relative arguments and `-c`
  values are not inspected, so the `cwd` guard above is what keeps git inside the
  fixture.
- Tests never push. The bare "remote" is created with `git clone --bare` from the local
  repo, so `git ls-remote origin` works without any network or push.
- The git environment is hermetic: every inherited `GIT_*` variable is dropped, then an
  empty global config file, `GIT_CONFIG_NOSYSTEM=1`, no terminal prompt and
  `GIT_CEILING_DIRECTORIES=<base>` are set, so an unknown global git config on the box
  (plan risk 6), an inherited `GIT_DIR`/`GIT_WORK_TREE` and auto-detected identities cannot
  influence a test. `GIT_AUTHOR_*`/`GIT_COMMITTER_*` are never set here; commits use
  `-c user.name=... -c user.email=...` or the repo-local identity that `make_k0` writes
  (a test fixture config, not Mesh config).

This module is stdlib only and is not collected as a test (its name does not start with
`test_`).
"""

import fnmatch
import os
import secrets
import shutil
import stat
import subprocess
import sys
from typing import Callable, Dict, List, Optional, Tuple

from mesh.platform import paths as plat_paths, perms as plat_perms
from tests.helpers import MeshHarness, rmtree_deep

BASE_PREFIX = os.path.join(plat_paths.temp_root(), "mh-")


def _norm_win_path(path: str) -> str:
    """Expand 8.3 short components and normalize case/separators for Windows comparisons."""
    return plat_paths.norm_cmp_win(plat_paths.long_path_win(path))

CALC_PY = "def add(a, b):\n    return a + b\n"

TEST_CALC_PY = (
    "import unittest\n"
    "\n"
    "from calc import add\n"
    "\n"
    "\n"
    "class TestCalc(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(1, 2), 3)\n"
    "\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    unittest.main()\n"
)


class GitFixture:
    """Owns a `/tmp/mh-<rand8>-git/` base dir holding K0 repos and their bare remotes."""

    def __init__(self) -> None:
        self.base = f"{BASE_PREFIX}{secrets.token_hex(4)}-git"
        os.makedirs(self.base, mode=0o700, exist_ok=True)
        plat_perms.set_private_dir_acl(self.base, 0o700)
        self.empty_gitconfig = os.path.join(self.base, "empty.gitconfig")
        with open(self.empty_gitconfig, "w", encoding="utf-8", newline="\n") as f:
            if sys.platform == "win32":
                # Keep git_env_vars() free of extra GIT_CONFIG_* keys while disabling
                # Windows MAX_PATH failures and CRLF mutation across all fixture git runs.
                f.write("[core]\n\tlongpaths = true\n\tautocrlf = false\n")
            else:
                f.write("")
        # Directories git calls may run in: the base dir, plus roots registered with
        # allow_root() (a GitMeshHarness registers its own home, where Mesh creates the
        # integration, lead and task worktrees).
        self.allowed_roots: List[str] = [self.base]

    def allow_root(self, root: str) -> None:
        """Register another `/tmp/mh-*` directory (an existing one) as a valid git cwd/path root.

        Refuses anything outside `/tmp/mh-` and any Mesh checkout; never widens beyond the
        given directory.
        """
        if sys.platform == "win32":
            assert isinstance(root, str), f"git fixture refuses allowed root outside {BASE_PREFIX}: {root!r}"
            long_root = plat_paths.long_path_win(root)
            assert plat_paths.norm_cmp_win(long_root).startswith(
                _norm_win_path(BASE_PREFIX)
            ), f"git fixture refuses allowed root outside {BASE_PREFIX}: {root!r}"
            real = os.path.realpath(long_root)
            real_prefix = _norm_win_path(os.path.join(os.path.realpath(plat_paths.temp_root()), "mh-"))
            real_cmp = _norm_win_path(real)
            assert real_cmp.startswith(real_prefix), (
                f"git fixture refuses allowed root that resolves outside {real_prefix}: {root!r} -> {real!r}"
            )
            assert "mesh-fresh-v1" not in real_cmp and "mesh-wt-" not in real_cmp, (
                f"refusing Mesh checkout {real!r}"
            )
            long_root_cmp = plat_paths.norm_cmp_win(long_root)
            if all(_norm_win_path(r) != long_root_cmp for r in self.allowed_roots):
                self.allowed_roots.append(long_root)
            return
        assert isinstance(root, str) and root.startswith(BASE_PREFIX), (
            f"git fixture refuses allowed root outside {BASE_PREFIX}: {root!r}"
        )
        real = os.path.realpath(root)
        assert real.startswith(os.path.realpath("/tmp") + os.sep + "mh-"), (
            f"git fixture refuses allowed root that resolves outside /tmp/mh-: {root!r} -> {real!r}"
        )
        assert "mesh-fresh-v1" not in real and "mesh-wt-" not in real, f"refusing Mesh checkout {real!r}"
        if root not in self.allowed_roots:
            self.allowed_roots.append(root)

    # --- guards ---------------------------------------------------------------

    def _assert_under_base(self, path: str) -> str:
        """Refuse any path that is not inside the base dir or an allowed root (before any spawn)."""
        assert isinstance(path, str) and path, f"git fixture path must be a non-empty string, got {path!r}"
        if sys.platform == "win32":
            long_path = plat_paths.long_path_win(path)
            assert plat_paths.norm_cmp_win(long_path).startswith(_norm_win_path(BASE_PREFIX)), (
                f"git fixture refuses path outside {BASE_PREFIX}: {path}"
            )
            win_realpath = lambda p: plat_paths.long_path_win(os.path.realpath(p))
            for root in self.allowed_roots:
                if plat_paths.is_path_equal_or_parent_win(root, long_path, realpath_fn=win_realpath):
                    return path
            raise AssertionError(f"git fixture refuses path outside its roots {self.allowed_roots}: {path}")
        assert path.startswith(BASE_PREFIX), f"git fixture refuses path outside {BASE_PREFIX}: {path}"
        real = os.path.realpath(path)
        for root in self.allowed_roots:
            root_real = os.path.realpath(root)
            if real == root_real or real.startswith(root_real + os.sep):
                return path
        raise AssertionError(f"git fixture refuses path outside its roots {self.allowed_roots}: {path}")

    def path(self, *parts: str) -> str:
        """Join parts onto the base dir, refusing anything that escapes it."""
        return self._assert_under_base(os.path.join(self.base, *parts))

    # --- environment ----------------------------------------------------------

    def git_env_vars(self) -> Dict[str, str]:
        """Only the hermetic git keys (no copy of `os.environ`).

        Used both for fixture git calls and to extend a `MeshHarness` env without
        overwriting the harness' own `PATH`/`MESH_*` values.
        """
        return {
            "GIT_CONFIG_GLOBAL": self.empty_gitconfig,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": self.base,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }

    def env(self) -> Dict[str, str]:
        """Hermetic git environment: inherited `GIT_*` dropped, then the hermetic keys."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(self.git_env_vars())
        return env

    # --- git ------------------------------------------------------------------

    def _assert_safe_args(self, args: List[str]) -> None:
        """Refuse repository-selecting options and absolute paths outside `/tmp/mh-`."""
        for arg in args:
            assert arg not in ("-C", "--git-dir", "--work-tree"), (
                f"git fixture refuses repository-selecting option {arg!r} (cwd must select the repo)"
            )
            assert not arg.startswith("--git-dir="), f"git fixture refuses {arg!r}"
            assert not arg.startswith("--work-tree="), f"git fixture refuses {arg!r}"
            if sys.platform == "win32":
                is_rooted = (
                    arg.startswith("/")
                    or arg.startswith("\\")
                    or os.path.isabs(arg)
                    or (len(arg) >= 2 and arg[1] == ":" and arg[0].isascii() and arg[0].isalpha())
                )
                if is_rooted:
                    assert _norm_win_path(arg).startswith(
                        _norm_win_path(BASE_PREFIX)
                    ), f"git fixture refuses absolute path argument outside {BASE_PREFIX}: {arg}"
            elif arg.startswith("/"):
                assert arg.startswith(BASE_PREFIX), (
                    f"git fixture refuses absolute path argument outside {BASE_PREFIX}: {arg}"
                )

    def git(
        self,
        repo: str,
        *args: str,
        check: bool = True,
        identity: bool = False,
        input: Optional[str] = None,
    ) -> subprocess.CompletedProcess:
        """Run git with cwd=repo (must be under the base dir) and the hermetic env."""
        self._assert_under_base(repo)
        self._assert_safe_args(list(args))
        cmd: List[str] = ["git"]
        if identity:
            cmd.extend(["-c", "user.name=t", "-c", "user.email=t@example.invalid"])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            cwd=repo,
            env=self.env(),
            check=check,
            capture_output=True,
            text=True,
            input=input,
        )

    # --- K0 -------------------------------------------------------------------

    def make_k0(self, name: str = "R", identity: bool = True) -> str:
        """Create the K0 repo: branch main, repo-local identity, passing unittest suite, bare origin."""
        repo = self.path(name)
        origin = self.path(f"{name}-origin.git")
        self.git(self.base, "init", "-b", "main", repo)
        if sys.platform == "win32":
            self.git(repo, "config", "core.longpaths", "true")
            self.git(repo, "config", "core.autocrlf", "false")
        if identity:
            self.git(repo, "config", "user.name", "t")
            self.git(repo, "config", "user.email", "t@example.invalid")
        with open(os.path.join(repo, "calc.py"), "w", encoding="utf-8", newline="\n") as f:
            f.write(CALC_PY)
        tests_dir = os.path.join(repo, "tests")
        os.makedirs(tests_dir, exist_ok=True)
        with open(os.path.join(tests_dir, "__init__.py"), "w", encoding="utf-8", newline="\n") as f:
            f.write("")
        with open(os.path.join(tests_dir, "test_calc.py"), "w", encoding="utf-8", newline="\n") as f:
            f.write(TEST_CALC_PY)
        # Keep the tree clean after a test run (bytecode would otherwise show up as untracked).
        with open(os.path.join(repo, ".gitignore"), "w", encoding="utf-8", newline="\n") as f:
            f.write("__pycache__/\n")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-m", "init", identity=not identity)
        # Bare "remote" built locally: no push, no network, no remote creation outside the fixture.
        self.git(self.base, "clone", "--bare", repo, origin)
        self.git(repo, "remote", "add", "origin", origin)
        if not identity:
            self.git(repo, "config", "--unset", "user.name", check=False)
            self.git(repo, "config", "--unset", "user.email", check=False)
            self.git(repo, "config", "user.useConfigOnly", "true")
        return repo

    # --- queries --------------------------------------------------------------

    def remote_refs(self, repo: str) -> List[str]:
        """Sorted `git ls-remote origin` lines (read-only; never a push)."""
        cp = self.git(repo, "ls-remote", "origin")
        return sorted(line for line in cp.stdout.splitlines() if line.strip())

    def head(self, repo: str, ref: str = "HEAD") -> str:
        return self.git(repo, "rev-parse", ref).stdout.strip()

    def is_clean(self, repo: str) -> bool:
        return self.git(repo, "status", "--porcelain").stdout.strip() == ""

    def has_merge_head(self, repo: str) -> bool:
        cp = self.git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)
        return cp.returncode == 0

    def branches(self, repo: str, pattern: str = "*") -> List[str]:
        """Plain branch names matching `pattern` (worktree-checked-out branches included).

        `git branch --list` prefixes a branch checked out in another worktree with `+ `,
        which would corrupt the name; `--format=%(refname:short)` prints the bare name.
        The pattern is passed through unchanged and matched with `fnmatch` semantics, so a
        `*` crosses `/` and `mesh/*` also matches `mesh/<prj>/<tsk>`.
        """
        cp = self.git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/**")
        names = [line.strip() for line in cp.stdout.splitlines() if line.strip()]
        return sorted(name for name in names if fnmatch.fnmatchcase(name, pattern))

    def worktrees(self, repo: str) -> List[Dict[str, object]]:
        """Parse `git worktree list --porcelain` into dicts."""
        cp = self.git(repo, "worktree", "list", "--porcelain")
        entries: List[Dict[str, object]] = []
        current: Dict[str, object] = {}
        for line in cp.stdout.splitlines():
            if not line.strip():
                if current:
                    entries.append(current)
                    current = {}
                continue
            key, _, value = line.partition(" ")
            if key == "worktree":
                current["worktree"] = value
            elif key == "HEAD":
                current["head"] = value
            elif key == "branch":
                current["branch"] = value
            elif key == "detached":
                current["detached"] = True
        if current:
            entries.append(current)
        return entries

    # --- teardown -------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove the base dir (re-checking the /tmp/mh- prefix first)."""
        if sys.platform == "win32":
            if not _norm_win_path(self.base).startswith(_norm_win_path(BASE_PREFIX)):
                raise AssertionError(f"refusing to remove non-{BASE_PREFIX} path: {self.base}")
            rmtree_deep(self.base)
            return
        if not self.base.startswith(BASE_PREFIX):
            raise AssertionError(f"refusing to remove non-/tmp/mh- path: {self.base}")
        shutil.rmtree(self.base, ignore_errors=True)


class GitMeshHarness(MeshHarness):
    """MeshHarness whose meshd (and every child it launches) sees the fixture's git env."""

    def __init__(self, fixture: GitFixture, **kwargs: object) -> None:
        self.git_fixture = fixture
        super().__init__(**kwargs)  # type: ignore[arg-type]
        # Integration, lead and task worktrees live under $H/workspaces: let the fixture's
        # git helpers (worktree queries, test-made commits) run there too.
        fixture.allow_root(self.home)

    def get_env(self) -> Dict[str, str]:
        """Harness env (shims on PATH, MESH_HOME, MESH_TESTING, tripwire) plus the git keys.

        Every inherited `GIT_*` key is dropped first, so an outer `GIT_DIR`/`GIT_WORK_TREE`
        (a git hook or wrapper exporting them) or an inherited `GIT_AUTHOR_*`/
        `GIT_COMMITTER_*` can never reach meshd or the git calls it makes. Only the
        hermetic git keys are added back: the raw `os.environ` is never re-applied, so the
        shims stay on `PATH` and the per-harness tripwire file is not replaced.
        """
        env = {k: v for k, v in super().get_env().items() if not k.startswith("GIT_")}
        env.update(self.git_fixture.git_env_vars())
        return env

    def create_repo_project(
        self,
        name: str,
        *,
        test_command: str = "none",
        with_gitlink: bool = False,
        identity: bool = True,
        via: str = "project_create",
        title: Optional[str] = None,
        goal: str = "G",
        criterion: str = "C1",
        lead: str = "lead1",
        token: Optional[str] = None,
        before_submit: Optional[Callable[[str], None]] = None,
    ) -> Tuple[str, str]:
        """Create a K0 repo (optionally with a gitlink) and register a project on it."""
        repo = self.git_fixture.make_k0(name, identity=identity)
        if with_gitlink:
            base_sha = self.git_fixture.head(repo, "main")
            self.git_fixture.git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base_sha},vendor_sub")
            os.makedirs(os.path.join(repo, "vendor_sub"), exist_ok=True)
            self.git_fixture.git(repo, "commit", "-q", "-m", "add gitlink vendor_sub")
        if before_submit is not None:
            before_submit(repo)
        subcmd = ("intake", "submit") if via == "intake" else ("project", "create")
        proj_title = title if title is not None else (f"Code {name}" if via == "intake" else f"P-{name}")
        cli_kw = {"token": token} if token is not None else {"user": True}
        rc, resp = self.cli(
            *subcmd,
            "--title", proj_title,
            "--goal", goal,
            "--criterion", criterion,
            "--repo", repo,
            "--base-branch", "main",
            "--test-command", test_command,
            "--lead", lead,
            **cli_kw,
        )
        assert rc == 0, f"{' '.join(subcmd)} failed: {resp}"
        return repo, resp["data"]["id"]

    def start_commit_submit_accept(
        self,
        prj: str,
        title: str,
        fname: str,
        *,
        content: Optional[str] = None,
        lead_token: str,
        ibx_token: str,
        spec: str = "S",
        assignee: str = "ibx",
    ) -> Tuple[str, str]:
        """Create, start, commit *fname*, submit, and accept a code task; return ``(task_id, workspace)``."""
        rc, resp = self.cli(
            "task", "create", "--project", prj, "--title", title, "--spec", spec,
            "--assignee", assignee, token=lead_token,
        )
        assert rc == 0, f"task create failed: {resp}"
        tsk = resp["data"]["id"]
        rc, st = self.cli("task", "start", tsk, token=ibx_token)
        assert rc == 0, f"task start failed: {st}"
        ws = st["data"]["workspace"]
        full = os.path.join(ws, fname)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content if content is not None else (fname + "\n"))
        self.git_fixture.git(ws, "add", fname)
        self.git_fixture.git(ws, "commit", "-m", title, identity=True)
        rc, sub = self.cli(
            "task", "submit", tsk, "--run", st["data"]["run_id"], "--fence", str(st["data"]["fence"]),
            "--summary", "done", token=ibx_token,
        )
        assert rc == 0, f"task submit failed: {sub}"
        rc, acc = self.cli("task", "accept", tsk, token=lead_token)
        assert rc == 0, f"task accept failed: {acc}"
        return tsk, ws

    def doctor_and_audit_ok(self, *, timeout: float = 60.0) -> None:
        """Assert both ``doctor --check-invariants`` and ``audit verify`` succeed."""
        rc_d, resp_d = self.cli("doctor", "--check-invariants", user=True, timeout=timeout)
        assert rc_d == 0, f"doctor --check-invariants failed: {resp_d}"
        rc_a, resp_a = self.cli("audit", "verify", user=True, timeout=timeout)
        assert rc_a == 0, f"audit verify failed: {resp_a}"

    def teardown(self) -> None:
        """Harness teardown first (daemon, invariants, tripwire), then the git fixture."""
        try:
            super().teardown()
        finally:
            self.git_fixture.cleanup()
