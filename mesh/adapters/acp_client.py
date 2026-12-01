"""Stdlib-only ACP (Agent Client Protocol) JSON-RPC over stdio client runner.

Runnable as ``python -m mesh.adapters.acp_client``. Spawns an ACP-speaking agent
subprocess (default ``agy acp``), performs the one-shot ACP lifecycle:

1. ``initialize`` (protocolVersion 1, fs read/write false, terminal false)
2. ``session/new`` (cwd = worktree, mcpServers = [])
3. optional ``session/set_config_option`` for ``model`` when ``--model`` is
   requested (fails with ``error_kind="model_unsupported"`` before prompting if
   the requested model is not advertised or not accepted)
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
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from mesh.constants import build_external_env
from mesh.core.redact import StreamRedactor, collect_exact_values, redact, redact_value
from mesh.platform import paths as plat_paths
from mesh.platform import perms as plat_perms
from mesh.platform import pipe_pump as plat_pipe_pump
from mesh.platform import proc as plat_proc
from mesh.platform.fs import atomic_replace, open_regular_nofollow

ACP_PROTOCOL_VERSION = 1
ACP_EVENTS_FILENAME = "acp-events.jsonl"
ACP_RESULT_FILENAME = "acp-result.json"

DEFAULT_TIMEOUT_S = 600.0
DEFAULT_HANDSHAKE_TIMEOUT_S = 30.0
DEFAULT_CANCEL_GRACE_S = 1.0
DEFAULT_KILL_GRACE_S = 2.0
DEFAULT_STREAM_HEARTBEAT_INTERVAL_S = 1.0
DEFAULT_MAX_LINE_BYTES = 1 * 1024 * 1024       # 1 MiB per JSON-RPC stdout line
DEFAULT_MAX_EVENTS_BYTES = 16 * 1024 * 1024    # 16 MiB events JSONL cap
DEFAULT_MAX_TEXT_BYTES = 2 * 1024 * 1024       # 2 MiB collected agent text cap
DEFAULT_MAX_STDERR_BYTES = 64 * 1024           # 64 KiB stderr capture cap
_QUEUE_MAX_ITEMS = 256

READ_ONLY_KINDS = frozenset({"read", "search", "think"})
EDIT_KINDS = frozenset({"edit", "delete", "move"})
EXEC_KINDS = frozenset({"execute"})
UNRESTRICTED_KNOWN_KINDS = READ_ONLY_KINDS | EDIT_KINDS | EXEC_KINDS | frozenset({"fetch", "switch_mode", "other"})

_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")

_MOVE_SRC_KEY_NORMS = frozenset({
    "oldpath",
    "oldfile",
    "oldfilename",
    "olduri",
    "oldname",
    "oldlocation",
    "origpath",
    "originalpath",
    "originalfile",
    "currentpath",
    "currentfile",
    "src",
    "srcpath",
    "srcfile",
    "srcuri",
    "srcdir",
    "srclocation",
    "source",
    "sourcepath",
    "sourcefile",
    "sourceuri",
    "sourcedir",
    "sourcelocation",
    "sourcename",
    "from",
    "frompath",
    "fromfile",
    "fromuri",
    "fromlocation",
})
_MOVE_DST_KEY_NORMS = frozenset({
    "newpath",
    "newfile",
    "newfilename",
    "newuri",
    "newname",
    "newlocation",
    "dest",
    "destpath",
    "destfile",
    "desturi",
    "destdir",
    "destlocation",
    "destname",
    "destination",
    "destinationpath",
    "destinationfile",
    "destinationuri",
    "destinationdir",
    "destinationlocation",
    "destinationname",
    "dst",
    "dstpath",
    "dstfile",
    "dsturi",
    "dstdir",
    "to",
    "topath",
    "tofile",
    "touri",
    "tolocation",
    "target",
    "targetpath",
    "targetfile",
    "targeturi",
    "targetdir",
    "targetname",
    "renameto",
    "moveto",
})
_CONTEXT_DIR_KEY_NORMS = frozenset({
    "cwd",
    "dir",
    "dirpath",
    "directory",
    "directorypath",
    "folder",
    "folderpath",
    "workdir",
    "workingdir",
    "workingdirectory",
    "workingfolder",
    "basedir",
    "basedirectory",
    "basefolder",
    "basepath",
    "rootdir",
    "rootdirectory",
    "rootfolder",
    "rootpath",
    "workspacedir",
    "workspacedirectory",
    "workspacefolder",
    "workspacepath",
    "workspaceroot",
    "projectdir",
    "projectdirectory",
    "projectfolder",
    "projectpath",
    "projectroot",
    "repodir",
    "repodirectory",
    "repofolder",
    "repopath",
    "reporoot",
    "currentdir",
    "currentdirectory",
    "currentworkingdir",
    "currentworkingdirectory",
    "parentdir",
    "parentdirectory",
    "parentfolder",
    "contextdir",
    "contextdirectory",
})
_GENERIC_PATH_KEY_NORMS = frozenset({
    "path",
    "filepath",
    "file",
    "filename",
    "absolutepath",
    "uri",
    "fileuri",
})
_SINGLE_PATH_KEY_NORMS = _MOVE_SRC_KEY_NORMS | _MOVE_DST_KEY_NORMS | _GENERIC_PATH_KEY_NORMS
_LIST_PATH_KEY_NORMS = frozenset({
    "paths",
    "files",
    "filepaths",
    "targetfiles",
    "targetpaths",
    "uris",
    "fileuris",
    "locations",
})
_NESTED_EDIT_LIST_KEY_NORMS = frozenset({
    "edits",
    "changes",
    "operations",
    "moves",
    "renames",
})
_DYNAMIC_PATH_SUFFIXES = ("path", "file", "filename", "uri", "location")
_DYNAMIC_DIR_SUFFIXES = ("dir", "directory", "folder")
_BOOL_FLAG_PREFIXES = (
    "is",
    "has",
    "allow",
    "create",
    "overwrite",
    "require",
    "preserve",
    "keep",
    "ignore",
    "skip",
    "delete",
    "remove",
    "follow",
)
_SRC_KEY_PREFIXES = ("old", "src", "source", "from", "orig", "current")
_DST_KEY_PREFIXES = ("new", "dest", "dst", "to", "target", "rename", "move")


_TRACKED_TOOL_CALL_FIELDS = (
    "toolCallId",
    "kind",
    "title",
    "status",
    "locations",
    "rawInput",
    "content",
)
_MAX_TRACKED_TOOL_CALLS = 1024


def _resolve_win_agent_binary(exe: str, env: Mapping[str, str]) -> str:
    """Resolve bare or extensionless Windows executable names against ``PATH`` + ``PATHEXT``.

    Never searches the current working directory or relative PATH entries, so
    ``.cmd``/``.bat`` shims (such as default ``agy`` -> ``agy.cmd``) are found
    and wrapped by ``prepare_win_cmd_args`` before ``CreateProcessW``.
    """
    if not exe:
        return exe
    raw_pathext = env.get("PATHEXT") or os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    pathext = tuple(e.strip().lower() for e in raw_pathext.split(";") if e.strip()) or (
        ".com",
        ".exe",
        ".bat",
        ".cmd",
    )
    has_sep = ("\\" in exe) or ("/" in exe) or (len(exe) >= 2 and exe[1] == ":")
    if has_sep:
        lower = exe.lower()
        if lower.endswith(pathext):
            return exe
        for ext in pathext:
            cand = exe + ext
            if os.path.isfile(cand):
                return cand
        return exe

    env_path = env.get("PATH") or env.get("Path") or ""
    exe_lower = exe.lower()
    has_pathext = exe_lower.endswith(pathext)
    wanted_lower = [exe_lower]
    if not has_pathext:
        wanted_lower.extend(exe_lower + ext for ext in pathext)
    for raw_entry in env_path.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry:
            continue
        is_abs = (
            os.path.isabs(entry)
            or (len(entry) >= 3 and entry[0].isalpha() and entry[1] == ":" and entry[2] in ("\\", "/"))
            or entry.startswith("\\\\")
        )
        if not is_abs or not os.path.isdir(entry):
            continue
        dir_map: Optional[Dict[str, str]] = None
        if os.name != "nt":
            try:
                dir_map = {fn.lower(): fn for fn in os.listdir(entry)}
            except OSError:
                continue
        for target_l in wanted_lower:
            actual = dir_map.get(target_l) if dir_map is not None else target_l
            if not actual:
                continue
            cand = os.path.join(entry, actual)
            if os.path.isfile(cand) and cand.lower().endswith(pathext):
                return os.path.abspath(cand)
    return exe


def _can_use_win_jobs() -> bool:
    return sys.platform == "win32" and os.name == "nt"


def _json_dumps_safe(
    obj: Any,
    *,
    sort_keys: bool = False,
    separators: Optional[Tuple[str, str]] = None,
) -> str:
    """JSON-serialize with UTF-8 output while escaping lone surrogates as ``\\udXXX``."""
    s = json.dumps(obj, sort_keys=sort_keys, ensure_ascii=False, separators=separators)
    if _LONE_SURROGATE_RE.search(s):
        s = _LONE_SURROGATE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", s)
    return s


def _atomic_write_json(path: str, doc: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    base = os.path.basename(path)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=f".{base}.tmp.", suffix=".json")
    try:
        try:
            plat_perms.fchmod_private(fd, 0o600)
            payload = (_json_dumps_safe(doc, sort_keys=True) + "\n").encode("utf-8")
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


def _collect_session_exact_values(env: Optional[Dict[str, str]] = None) -> List[Tuple[str, str]]:
    """Collect secret env values from current process env (and explicit *env* if provided)."""
    pairs = collect_exact_values()
    if env is not None:
        seen = set(pairs)
        for pair in collect_exact_values(env=env):
            if pair not in seen:
                pairs.append(pair)
                seen.add(pair)
        pairs.sort(key=lambda pair: len(pair[1]), reverse=True)
    return pairs


def _build_agent_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build spawned agent env, preserving ``MESH_RUN_ID`` for Mesh's orphan reaper."""
    if env is not None:
        return dict(env)
    spawn_env = build_external_env()
    mesh_run_id = os.environ.get("MESH_RUN_ID")
    if mesh_run_id:
        spawn_env["MESH_RUN_ID"] = mesh_run_id
    return spawn_env


def is_path_within_worktree(
    raw_path: Any,
    worktree: str,
    *,
    base_dir: Optional[str] = None,
) -> bool:
    """Return True iff *raw_path* resolves inside *worktree* (fail closed).

    When *base_dir* is provided, relative *raw_path* values are resolved against
    *base_dir* (which itself must resolve inside *worktree*) rather than *worktree*.
    """
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or raw_path != raw_path.strip()
        or "\x00" in raw_path
    ):
        return False
    if not isinstance(worktree, str) or not worktree.strip() or "\x00" in worktree:
        return False
    if raw_path.startswith("~"):
        return False
    if _URI_SCHEME_RE.match(raw_path) or raw_path.lower().startswith("file:"):
        return False
    if _WIN_DRIVE_REL_RE.match(raw_path):
        return False
    if (
        sys.platform == "win32"
        and raw_path.startswith(("\\", "/"))
        and not raw_path.startswith(("\\\\", "//"))
    ):
        return False
    try:
        ws_real = os.path.realpath(worktree)
        if os.path.isabs(raw_path):
            candidate = raw_path
        elif base_dir is not None:
            if not is_path_within_worktree(base_dir, worktree):
                return False
            base_candidate = base_dir if os.path.isabs(base_dir) else os.path.join(ws_real, base_dir)
            base_real = os.path.realpath(base_candidate)
            candidate = os.path.join(base_real, raw_path)
        else:
            candidate = os.path.join(ws_real, raw_path)
        return plat_paths.is_path_equal_or_parent(ws_real, candidate)
    except (ValueError, OSError):
        return False


def _norm_key(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "")


def _classify_path_key(norm: str, val: Any) -> Optional[str]:
    """Classify a normalized dict key as ``'src'``, ``'dst'``, ``'generic'``, ``'context_dir'``, or ``None``."""
    if norm in _CONTEXT_DIR_KEY_NORMS:
        return "context_dir"
    if norm in _MOVE_SRC_KEY_NORMS:
        return "src"
    if norm in _MOVE_DST_KEY_NORMS:
        return "dst"
    if norm in _GENERIC_PATH_KEY_NORMS:
        return "generic"
    # Only skip boolean-flag prefixes when the value is actually a bool (never skip string/non-bool paths).
    if isinstance(val, bool) and norm.startswith(_BOOL_FLAG_PREFIXES):
        return None
    if norm.endswith(_DYNAMIC_PATH_SUFFIXES):
        if norm.startswith(_SRC_KEY_PREFIXES):
            return "src"
        if norm.startswith(_DST_KEY_PREFIXES):
            return "dst"
        return "generic"
    if norm.endswith(_DYNAMIC_DIR_SUFFIXES):
        if norm.startswith(_SRC_KEY_PREFIXES):
            return "src"
        if norm.startswith(_DST_KEY_PREFIXES):
            return "dst"
        return "context_dir"
    return None


def _resolve_base_dirs(
    raw_dir: str,
    worktree: str,
    parent_bases: Sequence[str],
) -> Optional[Tuple[str, ...]]:
    """Validate *raw_dir* against *worktree* and *parent_bases*; return canonical bases or None."""
    if not is_path_within_worktree(raw_dir, worktree):
        return None
    ws_real = os.path.realpath(worktree)
    if os.path.isabs(raw_dir):
        return (os.path.realpath(raw_dir),)
    resolved: List[str] = []
    seen = set()
    for base in (ws_real, *parent_bases):
        if not is_path_within_worktree(raw_dir, worktree, base_dir=base):
            return None
        real = os.path.realpath(os.path.join(base, raw_dir))
        if real not in seen:
            seen.add(real)
            resolved.append(real)
    return tuple(resolved)


def _is_entry_within_worktree(raw_path: str, worktree: str, bases: Sequence[str]) -> bool:
    """Return True iff *raw_path* stays within *worktree* relative to both *worktree* and every base in *bases*."""
    if not is_path_within_worktree(raw_path, worktree):
        return False
    if not os.path.isabs(raw_path):
        for base in bases:
            if not is_path_within_worktree(raw_path, worktree, base_dir=base):
                return False
    return True


def _extract_paths_from_dict(
    mapping: Dict[str, Any],
    paths: List[Tuple[str, Tuple[str, ...]]],
    *,
    worktree: str,
    parent_bases: Tuple[str, ...] = (),
    require_path_key: bool = False,
) -> Tuple[bool, bool, Tuple[str, ...]]:
    """Append extracted ``(path, active_bases)`` target entries into *paths*.

    Returns ``(malformed, outside_context, active_bases)``. Working-directory /
    context keys are validated for worktree containment and used as relative-path
    bases, but never satisfy target-path or ``require_path_key`` requirements.
    """
    malformed = False
    outside_context = False
    found_path_key = False

    # Pass 1: collect and validate working-directory / directory context keys first
    # so relative target paths in the same dict (regardless of key order) are resolved against them.
    active_bases_list: List[str] = list(parent_bases)
    seen_bases = set(parent_bases)
    for key, val in mapping.items():
        if not isinstance(key, str):
            continue
        norm = _norm_key(key)
        if norm in _LIST_PATH_KEY_NORMS or norm in _NESTED_EDIT_LIST_KEY_NORMS:
            continue
        role = _classify_path_key(norm, val)
        if role == "context_dir":
            if val is None:
                continue
            if not isinstance(val, str):
                malformed = True
                continue
            resolved = _resolve_base_dirs(val, worktree, parent_bases)
            if resolved is None:
                outside_context = True
            else:
                for b in resolved:
                    if b not in seen_bases:
                        seen_bases.add(b)
                        active_bases_list.append(b)
        elif role in ("src", "dst") and isinstance(val, str) and norm.endswith(_DYNAMIC_DIR_SUFFIXES):
            resolved = _resolve_base_dirs(val, worktree, parent_bases)
            if resolved is None:
                outside_context = True
            else:
                for b in resolved:
                    if b not in seen_bases:
                        seen_bases.add(b)
                        active_bases_list.append(b)

    active_bases = tuple(active_bases_list)

    # Pass 2: extract target path entries and recurse into lists / nested edit objects.
    for key, val in mapping.items():
        if not isinstance(key, str):
            continue
        norm = _norm_key(key)
        if norm in _LIST_PATH_KEY_NORMS:
            if val is None:
                continue
            if not isinstance(val, list):
                malformed = True
                continue
            for item in val:
                if isinstance(item, str):
                    found_path_key = True
                    paths.append((item, active_bases))
                elif isinstance(item, dict):
                    sub_mal, sub_out, _ = _extract_paths_from_dict(
                        item,
                        paths,
                        worktree=worktree,
                        parent_bases=active_bases,
                        require_path_key=True,
                    )
                    if sub_mal:
                        malformed = True
                    else:
                        found_path_key = True
                    if sub_out:
                        outside_context = True
                else:
                    malformed = True
        elif norm in _NESTED_EDIT_LIST_KEY_NORMS:
            if val is None:
                continue
            if not isinstance(val, list):
                malformed = True
                continue
            for item in val:
                if isinstance(item, dict):
                    sub_mal, sub_out, _ = _extract_paths_from_dict(
                        item,
                        paths,
                        worktree=worktree,
                        parent_bases=active_bases,
                        require_path_key=False,
                    )
                    if sub_mal:
                        malformed = True
                    if sub_out:
                        outside_context = True
                else:
                    malformed = True
        else:
            role = _classify_path_key(norm, val)
            if role is None or role == "context_dir":
                continue
            if val is None:
                continue
            if isinstance(val, str):
                found_path_key = True
                paths.append((val, active_bases))
            else:
                malformed = True

    if require_path_key and not found_path_key:
        malformed = True
    return malformed, outside_context, active_bases


def _resolve_worktree_path_key(raw_path: str, worktree: str) -> str:
    ws_real = os.path.realpath(worktree)
    candidate = raw_path if os.path.isabs(raw_path) else os.path.join(ws_real, raw_path)
    return os.path.normcase(os.path.realpath(candidate))


def _paths_have_distinct_endpoints(
    raw_paths: Sequence[str],
    worktree: str,
    bases: Sequence[str] = (),
) -> bool:
    for base in (worktree, *bases):
        distinct = {_resolve_worktree_path_key(p, base) for p in raw_paths}
        if len(distinct) < 2:
            return False
    return True


def _dict_has_move_endpoints(
    mapping: Dict[str, Any],
    worktree: str,
    *,
    parent_bases: Tuple[str, ...] = (),
) -> Tuple[bool, bool]:
    """Return ``(has_any_path, has_complete_move_endpoints)`` for a move/rename dict.

    A move/rename call must expose both source and destination endpoints (never
    approving on a single in-worktree endpoint or counting working-directory
    context keys as a move endpoint).
    """
    src_paths: List[str] = []
    dst_paths: List[str] = []
    generic_paths: List[str] = []
    list_paths: List[str] = []
    nested_has_any = False
    nested_complete = True
    nested_count = 0

    active_bases_list: List[str] = list(parent_bases)
    seen_bases = set(parent_bases)
    for key, val in mapping.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        norm = _norm_key(key)
        if norm in _LIST_PATH_KEY_NORMS or norm in _NESTED_EDIT_LIST_KEY_NORMS:
            continue
        if _classify_path_key(norm, val) == "context_dir":
            resolved = _resolve_base_dirs(val, worktree, parent_bases)
            if resolved:
                for b in resolved:
                    if b not in seen_bases:
                        seen_bases.add(b)
                        active_bases_list.append(b)
    active_bases = tuple(active_bases_list)

    for key, val in mapping.items():
        if not isinstance(key, str) or val is None:
            continue
        norm = _norm_key(key)
        if norm in _LIST_PATH_KEY_NORMS:
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        list_paths.append(item)
                    elif isinstance(item, dict):
                        tmp_entries: List[Tuple[str, Tuple[str, ...]]] = []
                        _extract_paths_from_dict(
                            item,
                            tmp_entries,
                            worktree=worktree,
                            parent_bases=active_bases,
                            require_path_key=False,
                        )
                        list_paths.extend(p for p, _ in tmp_entries)
        elif norm in _NESTED_EDIT_LIST_KEY_NORMS:
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        nested_count += 1
                        item_any, item_ok = _dict_has_move_endpoints(
                            item,
                            worktree,
                            parent_bases=active_bases,
                        )
                        if item_any:
                            nested_has_any = True
                        if not item_ok:
                            nested_complete = False
        else:
            role = _classify_path_key(norm, val)
            if role == "src" and isinstance(val, str):
                src_paths.append(val)
            elif role == "dst" and isinstance(val, str):
                dst_paths.append(val)
            elif role == "generic" and isinstance(val, str):
                generic_paths.append(val)

    has_any = bool(src_paths or dst_paths or generic_paths or list_paths or nested_has_any)
    if nested_count > 0 and not nested_complete:
        return has_any, False

    if src_paths and dst_paths:
        return has_any, True
    if src_paths and generic_paths:
        return has_any, True
    if generic_paths and dst_paths:
        return has_any, True
    if list_paths and not src_paths and not dst_paths and not generic_paths:
        return has_any, _paths_have_distinct_endpoints(list_paths, worktree, active_bases)
    if nested_count > 0 and nested_complete and not src_paths and not dst_paths and not generic_paths:
        return has_any, True
    return has_any, False


def _move_endpoints_complete(tool_call: Dict[str, Any], worktree: str) -> bool:
    """Return True iff a ``move`` tool call specifies both source and destination endpoints."""
    raw_input = tool_call.get("rawInput")
    raw_bases: Tuple[str, ...] = ()
    if isinstance(raw_input, dict):
        raw_has_any, raw_complete = _dict_has_move_endpoints(raw_input, worktree)
        if raw_has_any:
            return raw_complete
        tmp_raw: List[Tuple[str, Tuple[str, ...]]] = []
        _, _, raw_bases = _extract_paths_from_dict(
            raw_input,
            tmp_raw,
            worktree=worktree,
            require_path_key=False,
        )

    # No target path fields in rawInput: require at least 2 distinct endpoints in locations/content diffs
    fallback_entries: List[Tuple[str, Tuple[str, ...]]] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                _extract_paths_from_dict(
                    loc,
                    fallback_entries,
                    worktree=worktree,
                    parent_bases=raw_bases,
                    require_path_key=False,
                )
    content = tool_call.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                raw_type = item.get("type")
                if isinstance(raw_type, str) and raw_type.strip().lower() == "diff":
                    _extract_paths_from_dict(
                        item,
                        fallback_entries,
                        worktree=worktree,
                        parent_bases=raw_bases,
                        require_path_key=False,
                    )
    return _paths_have_distinct_endpoints([p for p, _ in fallback_entries], worktree, raw_bases)


def _extract_tool_paths(
    tool_call: Dict[str, Any],
    worktree: str,
) -> Tuple[List[Tuple[str, Tuple[str, ...]]], bool, bool]:
    """Extract candidate target paths and working-directory context from ACP ``toolCall``.

    Returns ``(path_entries, malformed, outside_context)`` where ``path_entries``
    is a list of ``(raw_path, active_base_dirs)``, ``malformed`` is True if any
    recognized path or working-directory field has a non-string/unparseable
    structure, and ``outside_context`` is True if any working-directory key
    escapes *worktree*.
    """
    paths: List[Tuple[str, Tuple[str, ...]]] = []
    malformed = False
    outside_context = False
    raw_bases: Tuple[str, ...] = ()

    # Extract rawInput first so any working-directory context (cwd/workdir/baseDir/...)
    # also scopes relative paths appearing in locations and content diff blocks.
    if "rawInput" in tool_call and tool_call["rawInput"] is not None:
        raw_input = tool_call["rawInput"]
        if isinstance(raw_input, dict):
            r_mal, r_out, raw_bases = _extract_paths_from_dict(
                raw_input,
                paths,
                worktree=worktree,
                require_path_key=False,
            )
            if r_mal:
                malformed = True
            if r_out:
                outside_context = True
        else:
            malformed = True

    if "locations" in tool_call and tool_call["locations"] is not None:
        locations = tool_call["locations"]
        if not isinstance(locations, list):
            malformed = True
        else:
            for loc in locations:
                if not isinstance(loc, dict):
                    malformed = True
                else:
                    l_mal, l_out, _ = _extract_paths_from_dict(
                        loc,
                        paths,
                        worktree=worktree,
                        parent_bases=raw_bases,
                        require_path_key=True,
                    )
                    if l_mal:
                        malformed = True
                    if l_out:
                        outside_context = True

    if "content" in tool_call and tool_call["content"] is not None:
        content = tool_call["content"]
        if not isinstance(content, list):
            malformed = True
        else:
            for item in content:
                if not isinstance(item, dict):
                    malformed = True
                    continue
                raw_type = item.get("type")
                if not isinstance(raw_type, str) or not raw_type.strip():
                    malformed = True
                    continue
                if raw_type.strip().lower() == "diff":
                    if not isinstance(item.get("path"), str):
                        malformed = True
                    c_mal, c_out, _ = _extract_paths_from_dict(
                        item,
                        paths,
                        worktree=worktree,
                        parent_bases=raw_bases,
                        require_path_key=True,
                    )
                    if c_mal:
                        malformed = True
                    if c_out:
                        outside_context = True

    return paths, malformed, outside_context


def _merge_tool_call(
    existing: Optional[Dict[str, Any]],
    incoming: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge an ACP ``ToolCall`` / ``ToolCallUpdate`` onto prior tracked fields."""
    merged: Dict[str, Any] = dict(existing) if existing is not None else {}
    for field in _TRACKED_TOOL_CALL_FIELDS:
        if field in incoming and incoming[field] is not None:
            merged[field] = incoming[field]
    return merged


def _record_tool_call(
    tracked: Dict[str, Dict[str, Any]],
    update: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Track/merge ACP tool call metadata by ``toolCallId`` with bounded cache size."""
    tc_id = update.get("toolCallId")
    if not isinstance(tc_id, str) or not tc_id:
        return None
    merged = _merge_tool_call(tracked.get(tc_id), update)
    if tc_id in tracked:
        del tracked[tc_id]
    tracked[tc_id] = merged
    while len(tracked) > _MAX_TRACKED_TOOL_CALLS:
        tracked.pop(next(iter(tracked)))
    return merged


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


def decide_permission(
    profile: str,
    params: Any,
    worktree: str,
    *,
    tracked_tool_calls: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Decide an ACP ``session/request_permission`` call under a Mesh profile.

    Fail closed on missing/unknown tool kinds, unknown profiles, out-of-worktree
    edits, or missing allow options. Returns a dict with:
    ``allowed``, ``kind``, ``option_id``, ``outcome``, and ``reason``.
    """
    tool_call = params.get("toolCall") if isinstance(params, dict) else None
    options = params.get("options") if isinstance(params, dict) else None
    if isinstance(tool_call, dict) and tracked_tool_calls is not None:
        tc_id = tool_call.get("toolCallId")
        if isinstance(tc_id, str) and tc_id and tc_id in tracked_tool_calls:
            tool_call = _merge_tool_call(tracked_tool_calls[tc_id], tool_call)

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
            path_entries, malformed_paths, outside_context = _extract_tool_paths(tool_call, worktree)
            if malformed_paths:
                want_allow = False
                reason = "malformed edit target path (fail closed)"
            elif outside_context:
                want_allow = False
                reason = "edit working directory outside worktree"
            elif not path_entries:
                want_allow = False
                reason = f"edit '{kind}' missing target paths (fail closed)"
            else:
                outside = [
                    raw_p
                    for raw_p, bases in path_entries
                    if not _is_entry_within_worktree(raw_p, worktree, bases)
                ]
                if outside:
                    want_allow = False
                    reason = "edit target outside worktree"
                elif kind == "move" and not _move_endpoints_complete(tool_call, worktree):
                    want_allow = False
                    reason = "move missing source or destination endpoint (fail closed)"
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
        chosen = _pick_option_id(options, ("allow_once",))
        if chosen is not None:
            return {
                "allowed": True,
                "kind": kind or "unknown",
                "option_id": chosen,
                "outcome": {"outcome": "selected", "optionId": chosen},
                "reason": reason,
            }
        # Fail closed when agent offers no allow_once option (never fall back to allow_always)
        reject_id = _pick_option_id(options, ("reject_once", "reject_always"))
        outcome = {"outcome": "selected", "optionId": reject_id} if reject_id else {"outcome": "cancelled"}
        return {
            "allowed": False,
            "kind": kind or "unknown",
            "option_id": reject_id,
            "outcome": outcome,
            "reason": "no allow_once option offered (fail closed)",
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


def _inspect_model_config_options(
    session_result: Any,
    requested_model: str,
) -> Tuple[Optional[Tuple[str, str]], List[str]]:
    """Inspect ``session/new`` ``configOptions`` for model selection.

    Returns ``(match, advertised)`` where ``match`` is ``(config_id, value)`` if
    *requested_model* is advertised, else ``None``, and ``advertised`` lists all
    advertised model values (deduplicated, in order).
    """
    if not isinstance(session_result, dict) or not requested_model:
        return None, []
    config_options = session_result.get("configOptions")
    if not isinstance(config_options, list):
        return None, []
    advertised: List[str] = []
    seen = set()
    match: Optional[Tuple[str, str]] = None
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
            continue
        local_choices: List[str] = []
        for entry in raw_choices:
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("value"), str):
                local_choices.append(entry["value"])
            nested = entry.get("options")
            if isinstance(nested, list):
                for sub in nested:
                    if isinstance(sub, dict) and isinstance(sub.get("value"), str):
                        local_choices.append(sub["value"])
        for v in local_choices:
            if v not in seen:
                seen.add(v)
                advertised.append(v)
        if match is None and requested_model in local_choices:
            match = (opt_id, requested_model)
    return match, advertised


def _find_model_config_option(session_result: Any, requested_model: str) -> Optional[Tuple[str, str]]:
    """Return ``(config_id, value)`` if ``session/new`` advertises model selection via ``configOptions``."""
    match, _ = _inspect_model_config_options(session_result, requested_model)
    return match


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

    def __init__(
        self,
        path: str,
        max_bytes: int,
        emit_stdout: bool = False,
        exact_values: Optional[Sequence[Tuple[str, str]]] = None,
        heartbeat_interval_s: float = DEFAULT_STREAM_HEARTBEAT_INTERVAL_S,
    ) -> None:
        self.path = path
        self.max_bytes = max(0, int(max_bytes))
        self.emit_stdout = emit_stdout
        self.exact_values = list(exact_values) if exact_values is not None else collect_exact_values()
        self.heartbeat_interval_s = max(0.0, float(heartbeat_interval_s))
        self._last_stdout_t = time.monotonic()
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

    def emit_stdout_heartbeat(self) -> bool:
        """Emit a rate-limited, secret-free JSONL heartbeat to stdout for stream liveness."""
        if not self.emit_stdout:
            return False
        now = time.monotonic()
        if now - self._last_stdout_t < self.heartbeat_interval_s:
            return False
        try:
            sys.stdout.write('{"event":"stream_activity"}\n')
            sys.stdout.flush()
            self._last_stdout_t = now
            return True
        except OSError:
            return False

    def write_event(self, event: Dict[str, Any]) -> None:
        if self._fp is None:
            return
        safe_event = redact_value(event, exact_values=self.exact_values, jsonl=True)
        line = (_json_dumps_safe(safe_event, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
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
            self.emit_stdout_heartbeat()
            return
        try:
            self._fp.write(line)
            self._fp.flush()
            self.written += len(line)
        except OSError:
            pass
        if self.emit_stdout:
            text = line.decode("utf-8", errors="replace")
            try:
                sys.stdout.write(text)
                sys.stdout.flush()
                self._last_stdout_t = time.monotonic()
            except UnicodeEncodeError:
                try:
                    ascii_line = (
                        json.dumps(safe_event, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                        + "\n"
                    )
                    sys.stdout.write(ascii_line)
                    sys.stdout.flush()
                    self._last_stdout_t = time.monotonic()
                except (OSError, UnicodeEncodeError):
                    try:
                        enc = getattr(sys.stdout, "encoding", None) or "ascii"
                        safe_text = text.encode(enc, errors="backslashreplace").decode(enc, errors="replace")
                        sys.stdout.write(safe_text)
                        sys.stdout.flush()
                        self._last_stdout_t = time.monotonic()
                    except (OSError, UnicodeError, LookupError):
                        pass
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
            if len(chunk) > max_line_bytes:
                _put_with_stop(out_queue, ("oversized_line", max_line_bytes), stop_flag)
                return
            if not _put_with_stop(out_queue, ("line", chunk), stop_flag):
                return
    except Exception as exc:
        _put_with_stop(out_queue, ("read_error", f"{type(exc).__name__}: {exc}"), stop_flag)


def _stderr_drainer_thread(
    stream: Any,
    buf: bytearray,
    max_bytes: int,
    lock: threading.Lock,
) -> None:
    """Drain child stderr continuously so the child never blocks, keeping the trailing *max_bytes*."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                return
            if max_bytes <= 0:
                continue
            with lock:
                if len(chunk) >= max_bytes:
                    buf[:] = chunk[-max_bytes:]
                else:
                    overflow = len(buf) + len(chunk) - max_bytes
                    if overflow > 0:
                        del buf[:overflow]
                    buf.extend(chunk)
    except OSError:
        return


def _wait_proc_exited_unreaped(
    proc: subprocess.Popen[bytes],
    timeout_s: float,
) -> Optional[bool]:
    """Wait up to *timeout_s* for *proc* to exit on POSIX without reaping it.

    Returns ``True`` if *proc* has exited (still unreaped so ``proc.pid`` cannot be
    reused), ``False`` if still running after *timeout_s*, or ``None`` if
    ``os.waitid``/``WNOWAIT`` is unavailable or not applicable.
    """
    if (
        not hasattr(os, "waitid")
        or not hasattr(os, "P_PID")
        or not hasattr(os, "WEXITED")
        or not hasattr(os, "WNOWAIT")
        or not hasattr(os, "WNOHANG")
    ):
        return None
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    delay = 0.002
    while True:
        try:
            res = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except InterruptedError:
            continue
        except (ChildProcessError, OSError, NotImplementedError):
            return None
        if res is not None:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2.0, 0.05)


def _terminate_child(
    proc: subprocess.Popen[bytes],
    job: Any,
    grace_s: float = DEFAULT_KILL_GRACE_S,
    eof_grace_s: float = 0.0,
    close_stdin: bool = True,
) -> None:
    """Terminate the ACP child process tree cleanly on POSIX and Windows."""
    if close_stdin and proc.stdin is not None:
        try:
            proc.stdin.close()
        except OSError:
            pass

    if sys.platform == "win32":
        if proc.poll() is not None:
            return
        if eof_grace_s > 0:
            try:
                proc.wait(timeout=eof_grace_s)
                return
            except subprocess.TimeoutExpired:
                pass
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

    # POSIX: if proc was already reaped before _terminate_child ran, avoid PID-reuse races.
    if proc.returncode is not None:
        return

    exited_unreaped = _wait_proc_exited_unreaped(proc, eof_grace_s)
    if exited_unreaped is not None:
        if not exited_unreaped:
            # Child still running after eof_grace_s: send SIGTERM to its process group first.
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except OSError:
                    pass
            _wait_proc_exited_unreaped(proc, grace_s)
        # Always SIGKILL the process group while proc is still unreaped (proc.pid pinned,
        # no PID-reuse race) so surviving grandchildren cannot leak or hold pipes open.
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
        return

    # Fallback if os.waitid(WNOWAIT) is unavailable.
    if proc.poll() is not None:
        return
    if eof_grace_s > 0:
        try:
            proc.wait(timeout=eof_grace_s)
            return
        except subprocess.TimeoutExpired:
            pass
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
    cancel_grace_s: float = DEFAULT_CANCEL_GRACE_S,
    heartbeat_interval_s: float = DEFAULT_STREAM_HEARTBEAT_INTERVAL_S,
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
    cancel_grace_s = max(0.0, float(cancel_grace_s))
    heartbeat_interval_s = max(0.0, float(heartbeat_interval_s))
    max_line_bytes = max(256, int(max_line_bytes))
    max_events_bytes = max(256, int(max_events_bytes))
    max_text_bytes = max(64, int(max_text_bytes))
    max_stderr_bytes = max(64, int(max_stderr_bytes))

    exact_values = _collect_session_exact_values(env)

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
    tracked_tool_calls: Dict[str, Dict[str, Any]] = {}
    terminated_signal: List[int] = []
    stop_flag = threading.Event()
    stderr_buf = bytearray()
    stderr_lock = threading.Lock()
    cancel_ack = False
    events_writer: Optional[_EventsWriter] = None
    chunk_redactor = StreamRedactor(exact_values=exact_values, jsonl=True)
    pending_chunk_session_id: Optional[str] = None
    thought_redactor = StreamRedactor(exact_values=exact_values, jsonl=True)
    pending_thought_session_id: Optional[str] = None

    proc: Optional[subprocess.Popen[bytes]] = None
    job: Any = None
    stdout_thread: Optional[threading.Thread] = None
    stderr_thread: Optional[threading.Thread] = None
    stdin_writer_thread: Optional[threading.Thread] = None
    out_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=_QUEUE_MAX_ITEMS)

    prev_handlers: Dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _on_sig(signum: int, _frame: Any) -> None:
            # Lock-free flag only: never acquire Queue/Lock/Condition in a signal handler.
            terminated_signal.append(signum)

        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGBREAK", None)):
            if sig is None:
                continue
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_sig)
            except (ValueError, OSError):
                pass

    def _write_event(ev: Dict[str, Any]) -> None:
        if events_writer is not None:
            events_writer.write_event(ev)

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

    def _emit_redacted_chunk(text: str) -> None:
        if not text:
            return
        _append_text(text)
        _write_event({
            "event": "session_update",
            "params": {
                "sessionId": pending_chunk_session_id or result_doc["session_id"] or "",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        })

    def _emit_redacted_thought(text: str) -> None:
        if not text:
            return
        _write_event({
            "event": "session_update",
            "params": {
                "sessionId": pending_thought_session_id or result_doc["session_id"] or "",
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        })

    def _flush_stream_redactors() -> None:
        flushed_msg = chunk_redactor.flush()
        if flushed_msg:
            _emit_redacted_chunk(flushed_msg)
        flushed_thought = thought_redactor.flush()
        if flushed_thought:
            _emit_redacted_thought(flushed_thought)

    def _write_stdin_posix(
        fd: int,
        payload: bytes,
        deadline: float,
        phase: str,
        phase_timeout_s: float,
        *,
        respect_signals: bool,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Write *payload* to POSIX pipe *fd* without blocking past *deadline* or signals."""
        was_blocking: Optional[bool] = None
        if hasattr(os, "get_blocking") and hasattr(os, "set_blocking"):
            try:
                was_blocking = os.get_blocking(fd)
                if was_blocking:
                    os.set_blocking(fd, False)
            except OSError:
                was_blocking = None
        sel_cls = getattr(selectors, "PollSelector", selectors.DefaultSelector)
        sel = sel_cls()
        try:
            sel.register(fd, selectors.EVENT_WRITE)
            view = memoryview(payload)
            while view:
                if respect_signals and (stop_flag.is_set() or terminated_signal):
                    return "terminated", "terminated"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return f"timeout during {phase} after {phase_timeout_s:.1f}s", "timeout"
                try:
                    ready = sel.select(timeout=min(0.05, remaining))
                except InterruptedError:
                    continue
                if not ready:
                    continue
                if respect_signals and (stop_flag.is_set() or terminated_signal):
                    return "terminated", "terminated"
                try:
                    n = os.write(fd, view)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError as exc:
                    return f"broken pipe writing {phase}: {exc}", "agent_exit"
                if n <= 0:
                    return f"broken pipe writing {phase}", "agent_exit"
                view = view[n:]
            return None, None
        finally:
            try:
                sel.close()
            except Exception:
                pass
            if was_blocking is True and hasattr(os, "set_blocking"):
                try:
                    os.set_blocking(fd, True)
                except OSError:
                    pass

    def _write_stdin_win(
        fd: int,
        payload: bytes,
        deadline: float,
        phase: str,
        phase_timeout_s: float,
        *,
        respect_signals: bool,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Write *payload* to Windows pipe *fd* on a daemon thread bounded by *deadline*."""
        nonlocal stdin_writer_thread
        done = threading.Event()
        err_holder: List[OSError] = []

        def _writer() -> None:
            try:
                view = memoryview(payload)
                while view:
                    n = os.write(fd, view)
                    if n <= 0:
                        raise BrokenPipeError(f"broken pipe writing {phase}")
                    view = view[n:]
            except OSError as exc:
                err_holder.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=_writer, daemon=True)
        stdin_writer_thread = t
        t.start()
        while not done.is_set():
            if respect_signals and (stop_flag.is_set() or terminated_signal):
                return "terminated", "terminated"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return f"timeout during {phase} after {phase_timeout_s:.1f}s", "timeout"
            done.wait(timeout=min(0.05, remaining))
        t.join(timeout=1.0)
        if not t.is_alive():
            stdin_writer_thread = None
        if err_holder:
            return f"broken pipe writing {phase}: {err_holder[0]}", "agent_exit"
        return None, None

    def _send_json(
        msg: Dict[str, Any],
        *,
        deadline: Optional[float] = None,
        phase: str = "send",
        phase_timeout_s: float = timeout_s,
        respect_signals: bool = True,
    ) -> Tuple[Optional[str], Optional[str]]:
        if proc is None or proc.stdin is None:
            return f"broken pipe writing {phase}", "agent_exit"
        payload = (_json_dumps_safe(msg, separators=(",", ":")) + "\n").encode("utf-8", errors="backslashreplace")
        if deadline is not None:
            fd: Any = None
            try:
                fd = proc.stdin.fileno()
            except (AttributeError, ValueError, OSError, TypeError):
                fd = None
            if isinstance(fd, int) and not isinstance(fd, bool):
                if sys.platform == "win32":
                    return _write_stdin_win(
                        fd,
                        payload,
                        deadline,
                        phase,
                        phase_timeout_s,
                        respect_signals=respect_signals,
                    )
                return _write_stdin_posix(
                    fd,
                    payload,
                    deadline,
                    phase,
                    phase_timeout_s,
                    respect_signals=respect_signals,
                )
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
            return None, None
        except OSError as exc:
            return f"broken pipe writing {phase}: {exc}", "agent_exit"

    def _handle_incoming_message(
        msg: Dict[str, Any],
        *,
        deadline: Optional[float] = None,
        phase: str = "session/prompt",
        phase_timeout_s: float = timeout_s,
        respect_signals: bool = True,
    ) -> Tuple[Optional[str], Optional[str]]:
        nonlocal usage_info, pending_chunk_session_id, pending_thought_session_id
        method = msg.get("method")
        if method == "session/update":
            params = msg.get("params")
            if isinstance(params, dict):
                update = params.get("update")
                if isinstance(update, dict):
                    utype = update.get("sessionUpdate")
                    if utype in ("agent_message_chunk", "agent_thought_chunk"):
                        is_thought = utype == "agent_thought_chunk"
                        if isinstance(params.get("sessionId"), str):
                            if is_thought:
                                pending_thought_session_id = params["sessionId"]
                            else:
                                pending_chunk_session_id = params["sessionId"]
                        chunk_text = _extract_chunk_text(update)
                        if chunk_text:
                            redactor = thought_redactor if is_thought else chunk_redactor
                            redacted_piece = redactor.feed(chunk_text)
                            if redacted_piece:
                                if is_thought:
                                    _emit_redacted_thought(redacted_piece)
                                else:
                                    _emit_redacted_chunk(redacted_piece)
                            elif events_writer is not None:
                                events_writer.emit_stdout_heartbeat()
                        raw_content = update.get("content")
                        sid = (
                            (pending_thought_session_id if is_thought else pending_chunk_session_id)
                            or result_doc["session_id"]
                            or ""
                        )
                        if isinstance(raw_content, list):
                            non_text = [
                                item for item in raw_content
                                if not (isinstance(item, dict) and item.get("type") == "text")
                            ]
                            if non_text:
                                _write_event({
                                    "event": "session_update",
                                    "params": {
                                        "sessionId": sid,
                                        "update": {
                                            "sessionUpdate": utype,
                                            "content": non_text,
                                        },
                                    },
                                })
                        elif isinstance(raw_content, dict) and raw_content.get("type") != "text":
                            _write_event({
                                "event": "session_update",
                                "params": {
                                    "sessionId": sid,
                                    "update": {
                                        "sessionUpdate": utype,
                                        "content": raw_content,
                                    },
                                },
                            })
                    else:
                        _write_event({"event": "session_update", "params": params})
                        if utype in ("tool_call", "tool_call_update"):
                            _record_tool_call(tracked_tool_calls, update)
                    if isinstance(update.get("usage"), dict):
                        usage_info = dict(update["usage"])
                    elif utype == "usage_update":
                        u_dict = {k: v for k, v in update.items() if k != "sessionUpdate"}
                        if u_dict:
                            usage_info = u_dict
                else:
                    _write_event({"event": "session_update", "params": params})
            return None, None

        if method == "session/request_permission" and "id" in msg:
            req_id = msg["id"]
            params = msg.get("params")
            effective_params = params
            if isinstance(params, dict) and isinstance(params.get("toolCall"), dict):
                merged_tc = _record_tool_call(tracked_tool_calls, params["toolCall"])
                if merged_tc is not None:
                    effective_params = dict(params)
                    effective_params["toolCall"] = merged_tc
            decision = decide_permission(profile, effective_params, cwd)
            if decision["allowed"]:
                result_doc["permission_allowed"] += 1
            else:
                result_doc["permission_denied"] += 1
            _write_event({
                "event": "permission_decision",
                "kind": decision["kind"],
                "allowed": decision["allowed"],
                "option_id": decision["option_id"],
                "reason": decision["reason"],
            })
            return _send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": decision["outcome"]},
                },
                deadline=deadline,
                phase=phase,
                phase_timeout_s=phase_timeout_s,
                respect_signals=respect_signals,
            )

        if isinstance(method, str) and "id" in msg:
            # Fail closed on any unsupported client-side method (fs/terminal are disabled).
            _write_event({
                "event": "unsupported_request",
                "method": method,
            })
            return _send_json(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": f"Method '{method}' not supported by client"},
                },
                deadline=deadline,
                phase=phase,
                phase_timeout_s=phase_timeout_s,
                respect_signals=respect_signals,
            )
        return None, None

    def _is_matching_response(msg: Dict[str, Any], expected_id: int) -> bool:
        msg_id = msg.get("id")
        return (
            "method" not in msg
            and not isinstance(msg_id, bool)
            and msg_id == expected_id
            and ("result" in msg or "error" in msg)
        )

    def _wait_for_response(
        expected_id: int,
        deadline: float,
        phase: str,
        phase_timeout_s: float,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        while True:
            if stop_flag.is_set() or terminated_signal:
                return None, "terminated", "terminated"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, f"timeout during {phase} after {phase_timeout_s:.1f}s", "timeout"
            try:
                kind, payload = out_queue.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue

            if stop_flag.is_set() or terminated_signal:
                return None, "terminated", "terminated"
            if kind == "eof":
                return None, f"agent exited unexpectedly during {phase}", "agent_exit"
            if kind == "read_error":
                return None, f"stdout read error during {phase}: {payload}", "io_error"
            if kind == "oversized_line":
                result_doc["oversized_lines"] += 1
                _write_event({"event": "oversized_line", "max_line_bytes": payload, "phase": phase})
                return None, f"agent stdout line exceeded {payload} bytes during {phase}", "oversized_output"

            raw_bytes: bytes = payload
            line_str = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                msg = json.loads(line_str)
            except (ValueError, RecursionError):
                result_doc["malformed_lines"] += 1
                _write_event({"event": "malformed_json", "phase": phase, "sample": line_str[:200]})
                return None, f"malformed JSON from agent during {phase}", "malformed_json"
            if not isinstance(msg, dict):
                result_doc["malformed_lines"] += 1
                _write_event({"event": "malformed_json", "phase": phase, "sample": line_str[:200]})
                return None, f"non-object JSON frame from agent during {phase}", "malformed_json"

            # Response matching our outstanding request?
            if _is_matching_response(msg, expected_id):
                return msg, None, None

            # Notification or agent->client request
            send_err, send_err_kind = _handle_incoming_message(
                msg,
                deadline=deadline,
                phase=phase,
                phase_timeout_s=phase_timeout_s,
            )
            if send_err is not None:
                return None, send_err, send_err_kind or "agent_exit"

    def _cancel_active_prompt(session_id: str, prompt_req_id: int, reason: str) -> bool:
        """Best-effort send ACP ``session/cancel`` and wait up to ``cancel_grace_s`` for reply."""
        nonlocal usage_info
        grace_deadline = time.monotonic() + cancel_grace_s
        send_deadline = max(grace_deadline, time.monotonic() + 0.25)
        send_err, _ = _send_json(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": session_id},
            },
            deadline=send_deadline,
            phase="session/cancel",
            phase_timeout_s=cancel_grace_s,
            respect_signals=False,
        )
        if send_err is not None:
            return False
        _write_event({
            "event": "session_cancel_sent",
            "session_id": session_id,
            "reason": reason,
        })

        while True:
            remaining = grace_deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                kind, payload = out_queue.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            if kind in ("eof", "read_error"):
                return False
            if kind == "oversized_line":
                result_doc["oversized_lines"] += 1
                _write_event({"event": "oversized_line", "max_line_bytes": payload, "phase": "session/cancel"})
                return False

            raw_bytes: bytes = payload
            line_str = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                cmsg = json.loads(line_str)
            except (ValueError, RecursionError):
                return False
            if not isinstance(cmsg, dict):
                return False
            if _is_matching_response(cmsg, prompt_req_id):
                _flush_stream_redactors()
                if cmsg.get("error") is None and isinstance(cmsg.get("result"), dict):
                    sr = cmsg["result"].get("stopReason")
                    if isinstance(sr, str):
                        result_doc["stop_reason"] = sr
                    if isinstance(cmsg["result"].get("usage"), dict):
                        usage_info = dict(cmsg["result"]["usage"])
                    _write_event({
                        "event": "prompt_finished",
                        "stop_reason": result_doc["stop_reason"],
                    })
                return True

            cmethod = cmsg.get("method")
            if cmethod == "session/update":
                _handle_incoming_message(cmsg, respect_signals=False)
            elif cmethod == "session/request_permission" and "id" in cmsg:
                result_doc["permission_denied"] += 1
                _write_event({
                    "event": "permission_decision",
                    "kind": "unknown",
                    "allowed": False,
                    "option_id": None,
                    "reason": "session cancelling (fail closed)",
                })
                perm_err, _ = _send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": cmsg["id"],
                        "result": {"outcome": {"outcome": "cancelled"}},
                    },
                    deadline=grace_deadline,
                    phase="session/cancel",
                    phase_timeout_s=cancel_grace_s,
                    respect_signals=False,
                )
                if perm_err is not None:
                    return False
            elif isinstance(cmethod, str) and "id" in cmsg:
                unsup_err, _ = _send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": cmsg["id"],
                        "error": {"code": -32601, "message": f"Method '{cmethod}' not supported by client"},
                    },
                    deadline=grace_deadline,
                    phase="session/cancel",
                    phase_timeout_s=cancel_grace_s,
                    respect_signals=False,
                )
                if unsup_err is not None:
                    return False

    exit_code = 1
    try:
        events_writer = _EventsWriter(
            events_path,
            max_bytes=max_events_bytes,
            emit_stdout=emit_stdout,
            exact_values=exact_values,
            heartbeat_interval_s=heartbeat_interval_s,
        )
        spawn_env = _build_agent_env(env)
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
            argv_list[0] = _resolve_win_agent_binary(argv_list[0], spawn_env)
            plat_pipe_pump._verify_win_cmd_target_exists(argv_list[0])
            cmd_arg = plat_pipe_pump.prepare_win_cmd_args(argv_list, env=spawn_env)
            if _can_use_win_jobs():
                job = plat_proc.create_ephemeral_job()
                proc = plat_proc.spawn_in_job(cmd_arg, job, **popen_kwargs)
            else:
                proc = subprocess.Popen(cmd_arg, **popen_kwargs)
        else:
            # Stay in runwrap's session so Mesh's POSIX orphan reaper finds the child tree,
            # while giving the child its own process group for os.killpg teardown.
            popen_kwargs["process_group"] = 0
            proc = subprocess.Popen(cmd_arg, **popen_kwargs)

        assert proc.stdout is not None and proc.stderr is not None
        stdout_thread = threading.Thread(
            target=_stdout_reader_thread,
            args=(proc.stdout, out_queue, max_line_bytes, stop_flag),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_stderr_drainer_thread,
            args=(proc.stderr, stderr_buf, max_stderr_bytes, stderr_lock),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        start_t = time.monotonic()
        overall_deadline = start_t + timeout_s
        handshake_deadline = min(overall_deadline, start_t + handshake_timeout_s)

        req_id = 1
        # 1. initialize
        send_err, send_ek = _send_json(
            {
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
            },
            deadline=handshake_deadline,
            phase="initialize",
            phase_timeout_s=handshake_timeout_s,
        )
        if send_err is not None:
            resp, err, err_kind = None, send_err, send_ek
        else:
            resp, err, err_kind = _wait_for_response(req_id, handshake_deadline, "initialize", handshake_timeout_s)
        if err is not None or resp is None:
            result_doc["error"] = err or "initialize failed"
            result_doc["error_kind"] = err_kind or "run_error"
            exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
        elif resp.get("error") is not None:
            rpc_err = resp["error"]
            msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
            result_doc["error"] = f"initialize RPC error: {msg_txt}"
            result_doc["error_kind"] = "rpc_error"
            exit_code = 1
        else:
            init_res = resp.get("result")
            proto_ver = init_res.get("protocolVersion") if isinstance(init_res, dict) else None
            if (
                not isinstance(init_res, dict)
                or isinstance(proto_ver, bool)
                or proto_ver != ACP_PROTOCOL_VERSION
            ):
                result_doc["error"] = (
                    f"initialize returned unsupported protocolVersion: {proto_ver!r} "
                    f"(expected {ACP_PROTOCOL_VERSION})"
                )
                result_doc["error_kind"] = "protocol_error"
                exit_code = 1
            else:
                # 2. session/new
                req_id += 1
                send_err, send_ek = _send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "session/new",
                        "params": {
                            "cwd": os.path.abspath(cwd),
                            "mcpServers": [],
                        },
                    },
                    deadline=handshake_deadline,
                    phase="session/new",
                    phase_timeout_s=handshake_timeout_s,
                )
                if send_err is not None:
                    resp, err, err_kind = None, send_err, send_ek
                else:
                    resp, err, err_kind = _wait_for_response(
                        req_id, handshake_deadline, "session/new", handshake_timeout_s
                    )
                if err is not None or resp is None:
                    result_doc["error"] = err or "session/new failed"
                    result_doc["error_kind"] = err_kind or "run_error"
                    exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
                elif resp.get("error") is not None:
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
                        _write_event({"event": "session_created", "session_id": session_id})

                        # Model selection: fail closed with model_unsupported if requested
                        # model is not advertised or not accepted before prompting.
                        config_err = False
                        if model:
                            found_cfg, advertised_models = _inspect_model_config_options(sess_res, model)
                            if found_cfg is None:
                                if advertised_models:
                                    sample = ", ".join(advertised_models[:10])
                                    if len(advertised_models) > 10:
                                        sample += ", ..."
                                    err_msg = (
                                        f"requested model {model!r} is not supported by agent "
                                        f"(advertised: {sample})"
                                    )
                                else:
                                    err_msg = (
                                        f"requested model {model!r} is not supported: "
                                        "agent did not advertise model selection"
                                    )
                                result_doc["error"] = err_msg
                                result_doc["error_kind"] = "model_unsupported"
                                _write_event({
                                    "event": "model_unsupported",
                                    "model": model,
                                    "reason": err_msg,
                                })
                                exit_code = 1
                                config_err = True
                            else:
                                cfg_id, cfg_val = found_cfg
                                req_id += 1
                                send_err, send_ek = _send_json(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req_id,
                                        "method": "session/set_config_option",
                                        "params": {
                                            "sessionId": session_id,
                                            "configId": cfg_id,
                                            "value": cfg_val,
                                        },
                                    },
                                    deadline=handshake_deadline,
                                    phase="session/set_config_option",
                                    phase_timeout_s=handshake_timeout_s,
                                )
                                if send_err is not None:
                                    cfg_resp, cfg_e, cfg_ek = None, send_err, send_ek
                                else:
                                    cfg_resp, cfg_e, cfg_ek = _wait_for_response(
                                        req_id,
                                        handshake_deadline,
                                        "session/set_config_option",
                                        handshake_timeout_s,
                                    )
                                if cfg_e is not None or cfg_resp is None:
                                    result_doc["error"] = cfg_e or "session/set_config_option failed"
                                    result_doc["error_kind"] = cfg_ek or "run_error"
                                    exit_code = 124 if cfg_ek == "timeout" else (143 if cfg_ek == "terminated" else 1)
                                    config_err = True
                                elif cfg_resp.get("error") is not None:
                                    rpc_err = cfg_resp["error"]
                                    msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
                                    err_msg = f"requested model {model!r} rejected by agent: {msg_txt}"
                                    result_doc["error"] = err_msg
                                    result_doc["error_kind"] = "model_unsupported"
                                    _write_event({
                                        "event": "model_unsupported",
                                        "model": model,
                                        "reason": err_msg,
                                    })
                                    exit_code = 1
                                    config_err = True
                                else:
                                    cfg_res = (
                                        cfg_resp.get("result")
                                        if isinstance(cfg_resp.get("result"), dict)
                                        else {}
                                    )
                                    returned_opts = cfg_res.get("configOptions")
                                    mismatched_cur: Optional[str] = None
                                    if isinstance(returned_opts, list):
                                        for ropt in returned_opts:
                                            if isinstance(ropt, dict) and ropt.get("id") == cfg_id:
                                                cur_val = ropt.get("currentValue")
                                                if isinstance(cur_val, str) and cur_val != cfg_val:
                                                    mismatched_cur = cur_val
                                                break
                                    if mismatched_cur is not None:
                                        err_msg = (
                                            f"requested model {model!r} was not accepted by agent "
                                            f"(active model remains {mismatched_cur!r})"
                                        )
                                        result_doc["error"] = err_msg
                                        result_doc["error_kind"] = "model_unsupported"
                                        _write_event({
                                            "event": "model_unsupported",
                                            "model": model,
                                            "reason": err_msg,
                                        })
                                        exit_code = 1
                                        config_err = True
                                    else:
                                        result_doc["model_applied"] = True
                                        _write_event({
                                            "event": "model_configured",
                                            "config_id": cfg_id,
                                            "model": cfg_val,
                                        })

                        if not config_err:
                            # 3. session/prompt
                            req_id += 1
                            send_err, send_ek = _send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "method": "session/prompt",
                                    "params": {
                                        "sessionId": session_id,
                                        "prompt": [{"type": "text", "text": prompt_text}],
                                    },
                                },
                                deadline=overall_deadline,
                                phase="session/prompt",
                                phase_timeout_s=timeout_s,
                            )
                            if send_err is not None:
                                # Prompt write itself stalled/terminated/broke: do not attempt
                                # session/cancel on a blocked or partially written stdin pipe.
                                result_doc["error"] = send_err
                                result_doc["error_kind"] = send_ek or "run_error"
                                exit_code = 124 if send_ek == "timeout" else (143 if send_ek == "terminated" else 1)
                            else:
                                resp, err, err_kind = _wait_for_response(
                                    req_id, overall_deadline, "session/prompt", timeout_s
                                )
                                if err is not None or resp is None:
                                    result_doc["error"] = err or "session/prompt failed"
                                    result_doc["error_kind"] = err_kind or "run_error"
                                    exit_code = 124 if err_kind == "timeout" else (143 if err_kind == "terminated" else 1)
                                    if err_kind in ("timeout", "terminated"):
                                        cancel_ack = _cancel_active_prompt(session_id, req_id, err_kind)
                                elif resp.get("error") is not None:
                                    rpc_err = resp["error"]
                                    msg_txt = rpc_err.get("message") if isinstance(rpc_err, dict) else str(rpc_err)
                                    result_doc["error"] = f"session/prompt RPC error: {msg_txt}"
                                    result_doc["error_kind"] = "rpc_error"
                                    exit_code = 1
                                else:
                                    _flush_stream_redactors()
                                    prompt_res = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                                    stop_reason = prompt_res.get("stopReason")
                                    result_doc["stop_reason"] = stop_reason if isinstance(stop_reason, str) else None
                                    if isinstance(prompt_res.get("usage"), dict):
                                        usage_info = dict(prompt_res["usage"])
                                    _write_event({
                                        "event": "prompt_finished",
                                        "stop_reason": result_doc["stop_reason"],
                                    })
                                    exit_code = 0 if result_doc["stop_reason"] == "end_turn" else 1
    except OSError as exc:
        if events_writer is None:
            result_doc["error"] = f"events log error: {type(exc).__name__}: {exc}"
            result_doc["error_kind"] = "io_error"
            exit_code = 1
        else:
            result_doc["error"] = f"spawn/io error: {type(exc).__name__}: {exc}"
            result_doc["error_kind"] = "spawn_error"
            exit_code = 127 if isinstance(exc, FileNotFoundError) else 1
    except Exception as exc:
        result_doc["error"] = f"client error: {type(exc).__name__}: {exc}"
        result_doc["error_kind"] = "client_error"
        exit_code = 1
    finally:
        try:
            stop_flag.set()
            stdin_busy = stdin_writer_thread is not None and stdin_writer_thread.is_alive()
            if proc is not None:
                eof_grace = 0.0
                if result_doc["error"] is None and result_doc["stop_reason"] == "end_turn":
                    eof_grace = 1.0
                elif cancel_ack:
                    eof_grace = 0.5
                _terminate_child(
                    proc,
                    job,
                    eof_grace_s=eof_grace,
                    close_stdin=not stdin_busy,
                )
                result_doc["agent_exit_code"] = proc.returncode
            if job is not None:
                try:
                    job.close()
                except Exception:
                    pass
            if stdin_writer_thread is not None:
                stdin_writer_thread.join(timeout=1.0)
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.0)
            if stdout_thread is not None:
                stdout_thread.join(timeout=1.0)
            if proc is not None:
                for pipe, thread in (
                    (proc.stdin, stdin_writer_thread),
                    (proc.stdout, stdout_thread),
                    (proc.stderr, stderr_thread),
                ):
                    if pipe is not None and (thread is None or not thread.is_alive()):
                        try:
                            pipe.close()
                        except OSError:
                            pass

            _flush_stream_redactors()
            result_doc["final_text"] = redact(
                "".join(collected_text_parts),
                exact_values=exact_values,
                jsonl=True,
            )
            result_doc["usage"] = (
                redact_value(usage_info, exact_values=exact_values, jsonl=True)
                if usage_info is not None
                else None
            )
            result_doc["events_truncated"] = events_writer.truncated if events_writer is not None else False
            result_doc["text_truncated"] = text_truncated
            if result_doc["error"] is not None:
                result_doc["error"] = redact(
                    str(result_doc["error"]),
                    exact_values=exact_values,
                    jsonl=True,
                )
            with stderr_lock:
                stderr_snapshot = bytes(stderr_buf)
            if stderr_snapshot:
                result_doc["stderr_tail"] = redact(
                    stderr_snapshot.decode("utf-8", errors="replace"),
                    exact_values=exact_values,
                    jsonl=True,
                )
            safe_result_doc = redact_value(result_doc, exact_values=exact_values, jsonl=True)
            result_doc.clear()
            result_doc.update(safe_result_doc)
            if events_writer is not None:
                events_writer.close()
            _atomic_write_json(result_path, result_doc)
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass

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
