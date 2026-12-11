#!/usr/bin/env python3
"""Agent Loop Orchestrator V2.1-Git — Deterministic Single-Round Runner.

Pure Python standard library implementation (Python 3.9+ compatible).
Core & V2.1-Git Responsibilities:
  - Physical dual-zone preflight validation (control_dir outside work_dir and %TEMP%)
  - Automatic Git repository detection + isolated Worktree & experiment branch management
    (hard-fails on Git init errors; never silently downgrades Git repos to Core mode;
     never touches original repo working tree, staging index, branches, or user Git config)
  - Strict Worktree identity verification gate before any destructive Git operation
  - Round state management, immutability checks, crash/interrupt lockfile detection & cleanup
  - Single-round deterministic Worker execution (Codex fresh session or custom command)
  - Timeout enforcement with full Windows process-tree termination & handle release
  - Four-level Guard audit (protected > allow_modify > allow_outputs > ignore_noise)
    plus Control Zone integrity audit, checked BOTH before AND after Verifier execution
  - Isolated Python bytecode cache prefix (PYTHONPYCACHEPREFIX + PYTHONDONTWRITEBYTECODE=1)
    during independent Verifier execution
  - Targeted Git staging (never `git add -A`), per-round diff patch relative to round start
    commit, snapshot commit, and non-Git artifact manifest
  - Explicit `rollback` (separating source state & output archival; never resets round count)
  - Safe `cleanup` (lock/PID cleanup by default; opt-in worktree removal; never repo-wide prune)
  - Compact structured JSON output (zero LLM calls, zero token tracking/polling)
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ----------------------------- Constants -----------------------------------

RUNNER_VERSION = "2.1-git"

EXEC_STATUS_VERIFIER_PASSED = "VERIFIER_PASSED"
EXEC_STATUS_VERIFIER_FAILED = "VERIFIER_FAILED"
EXEC_STATUS_GUARD_VIOLATION = "GUARD_VIOLATION"
EXEC_STATUS_TIMEOUT = "TIMEOUT"
EXEC_STATUS_INFRA_ERROR = "INFRA_ERROR"

VALID_VERDICTS = (
    "PASS",
    "FAIL_REPAIRABLE",
    "GUARD_VIOLATION",
    "BLOCKED",
    "TIMEOUT",
    "HYPOTHESIS_REJECTED",
    "INCONCLUSIVE",
)

FINAL_VERDICTS = ("PASS", "BLOCKED", "HYPOTHESIS_REJECTED", "INCONCLUSIVE")

DEFAULT_HANDOFF_REL = ".agent_loop_handoff"
DEFAULT_MAX_ROUNDS = 3
DEFAULT_WORKER_TIMEOUT_SEC = 300
DEFAULT_VERIFIER_TIMEOUT_SEC = 120
DEFAULT_LARGE_FILE_MB = 10
FAST_HASH_THRESHOLD_BYTES = 50 * 1024 * 1024  # 50 MB

DEFAULT_IGNORE_NOISE = [
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.DS_Store",
]

DEFAULT_SNAPSHOT_EXCLUDE = [
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/*secret*",
    "**/*credential*",
    "**/id_rsa*",
    "**/*.log",
    "**/.cache/**",
    "**/node_modules/**",
    "**/.venv/**",
    "**/*.pt",
    "**/*.pth",
    "**/*.ckpt",
    "**/*.onnx",
    "**/*.safetensors",
    "**/*.h5",
    "**/*.hdf5",
    "**/*.parquet",
    "**/*.tar",
    "**/*.gz",
    "**/*.zip",
    "**/*.7z",
]

DEFAULT_CONTROL_ROOT = Path.home() / ".agent_loop_control"
DEFAULT_WORKTREE_ROOT = Path.home() / ".agent_loop_worktrees"


# ----------------------------- Utilities -----------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def norm_path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def is_subpath(child: Path, parent: Path) -> bool:
    """Return True if child == parent or child is inside parent (case-insensitive on Windows)."""
    c = norm_path_key(child)
    p = norm_path_key(parent)
    if c == p:
        return True
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def validate_zones(work_dir: Path, control_dir: Path) -> str | None:
    """Enforce physical dual-zone separation: control_dir outside work_dir and %TEMP%."""
    if not work_dir.exists() or not work_dir.is_dir():
        return f"work_dir does not exist or is not a directory: {work_dir}"

    w = work_dir.resolve()
    c = control_dir.resolve()
    t = Path(tempfile.gettempdir()).resolve()

    if is_subpath(c, w):
        return f"control_dir must be OUTSIDE work_dir (control_dir={c}, work_dir={w})"
    if is_subpath(w, c):
        return f"work_dir must be OUTSIDE control_dir (work_dir={w}, control_dir={c})"
    if is_subpath(c, t):
        return f"control_dir must be OUTSIDE system TEMP directory (control_dir={c}, temp={t})"
    return None


def validate_worktree_zone(
    source_repo_root: Path, control_dir: Path, worktree_root: Path
) -> str | None:
    """Enforce worktree_root is disjoint from source_repo_root, control_dir, and %TEMP%."""
    s = source_repo_root.resolve()
    c = control_dir.resolve()
    wt = worktree_root.resolve()
    t = Path(tempfile.gettempdir()).resolve()

    if is_subpath(wt, s) or is_subpath(s, wt):
        return f"worktree_root must be disjoint from source_repo_root (worktree={wt}, source={s})"
    if is_subpath(wt, c) or is_subpath(c, wt):
        return f"worktree_root must be disjoint from control_dir (worktree={wt}, control={c})"
    if is_subpath(wt, t):
        return f"worktree_root must be OUTSIDE system TEMP directory (worktree={wt}, temp={t})"
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def fingerprint_file(path: Path) -> tuple[int, str]:
    """Full SHA-256 for normal files; fast head+tail+size+mtime fingerprint for >50MB files."""
    st = path.stat()
    size = st.st_size
    if size <= FAST_HASH_THRESHOLD_BYTES:
        return size, sha256_file(path)
    with path.open("rb") as f:
        head = f.read(65536)
        f.seek(max(0, size - 65536))
        tail = f.read(65536)
    h = hashlib.sha256()
    h.update(head)
    h.update(tail)
    return size, f"FAST:{size}:{st.st_mtime_ns}:{h.hexdigest()[:24]}"


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def emit_json(payload: dict[str, Any], exit_code: int = 0) -> int:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        sys.stdout.buffer.write((text + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
    except Exception:
        print(text, flush=True)
    return exit_code


# ----------------------------- Glob Matching -------------------------------


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    norm = pattern.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if norm.endswith("/"):
        norm = norm + "**"

    i = 0
    n = len(norm)
    parts: list[str] = ["^"]
    while i < n:
        if norm[i : i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif norm[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm[i]))
            i += 1
    parts.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile("".join(parts), flags)


def match_any_glob(rel_posix: str, patterns: list[str]) -> str | None:
    norm_path = rel_posix.replace("\\", "/").lstrip("/")
    for pat in patterns:
        if not pat:
            continue
        if _glob_to_regex(pat).match(norm_path):
            return pat
    return None


# ----------------------------- Git Helpers ---------------------------------


def run_git(
    repo_dir: Path,
    git_args: list[str],
    *,
    timeout_sec: int = 60,
    binary_stdout: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run a git command with UTF-8 quoting disabled so Unicode/Chinese paths work cleanly."""
    cmd = ["git", "-c", "core.quotepath=false", "-C", str(repo_dir)] + git_args
    env = os.environ.copy()
    env.setdefault("LC_ALL", "C.UTF-8")
    if binary_stdout:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=timeout_sec,
            check=False,
        )
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout_sec,
        check=False,
    )


def has_git_marker_in_ancestors(path: Path) -> bool:
    cur = path.resolve()
    while True:
        if (cur / ".git").exists():
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def detect_git_repo(work_dir: Path) -> dict[str, Any]:
    """Detect whether work_dir belongs to a Git repository without modifying anything."""
    marker_present = has_git_marker_in_ancestors(work_dir)
    if not shutil.which("git"):
        return {
            "is_git_repo": marker_present,
            "git_available": False,
            "error": "git executable not found on PATH",
        }
    proc = run_git(work_dir, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        return {
            "is_git_repo": marker_present,
            "git_available": True,
            "error": (proc.stderr or proc.stdout or "git rev-parse failed").strip(),
        }
    toplevel = Path(proc.stdout.strip()).resolve()
    return {
        "is_git_repo": True,
        "git_available": True,
        "repo_root": toplevel,
        "error": None,
    }


def parse_git_status_summary(repo_dir: Path) -> dict[str, Any]:
    proc = run_git(repo_dir, ["status", "--porcelain=v1", "--untracked-files=all", "-z"], binary_stdout=True)
    if proc.returncode != 0:
        return {"is_dirty": None, "error": proc.stderr.decode("utf-8", errors="replace").strip()}
    entries = [e for e in proc.stdout.split(b"\x00") if e]
    staged = 0
    unstaged = 0
    untracked = 0
    i = 0
    while i < len(entries):
        rec = entries[i].decode("utf-8", errors="replace")
        i += 1
        if len(rec) < 3:
            continue
        x, y = rec[0], rec[1]
        if x in ("R", "C"):
            i += 1  # skip rename/copy second path
        if x == "?" and y == "?":
            untracked += 1
        else:
            if x != " ":
                staged += 1
            if y != " ":
                unstaged += 1
    is_dirty = (staged + unstaged + untracked) > 0
    return {
        "is_dirty": is_dirty,
        "staged_count": staged,
        "unstaged_count": unstaged,
        "untracked_count": untracked,
        "note": (
            "Worktree is created from HEAD and does NOT include uncommitted changes in the source repo."
            if is_dirty
            else "Source repo working tree was clean at init."
        ),
    }


def list_large_tracked_files(repo_root: Path, threshold_bytes: int) -> list[dict[str, Any]]:
    proc = run_git(repo_root, ["ls-tree", "-r", "-l", "HEAD"])
    if proc.returncode != 0:
        return []
    large: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        meta, rel_path = line.split("\t", 1)
        parts = meta.split()
        if len(parts) < 4:
            continue
        size_str = parts[3]
        if not size_str.isdigit():
            continue
        size_b = int(size_str)
        if size_b >= threshold_bytes:
            large.append({"path": rel_path, "size_bytes": size_b})
    return large


def parse_worktree_list(source_repo_root: Path) -> list[dict[str, Any]]:
    proc = run_git(source_repo_root, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return []
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                blocks.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current["worktree"] = Path(line[len("worktree ") :].strip()).resolve()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
    if current:
        blocks.append(current)
    return blocks


def verify_worktree_identity(
    cfg: dict[str, Any], state: dict[str, Any]
) -> str | None:
    """Strict verification gate BEFORE any destructive/mutating Git operation."""
    git_cfg = cfg.get("git") or {}
    if not git_cfg.get("enabled"):
        return "Git mode is not enabled for this run."
    if cfg.get("run_id") != state.get("run_id"):
        return f"Run ID mismatch between config ({cfg.get('run_id')}) and state ({state.get('run_id')})."

    source_repo_root = Path(git_cfg["source_repo_root"]).resolve()
    worktree_root = Path(git_cfg["worktree_root"]).resolve()
    expected_branch = str(git_cfg["branch"])

    if is_subpath(worktree_root, source_repo_root) or is_subpath(source_repo_root, worktree_root):
        return f"Safety abort: worktree_root overlaps source_repo_root ({worktree_root} vs {source_repo_root})."

    if not worktree_root.exists():
        return f"Registered worktree_root does not exist on disk: {worktree_root}"

    git_marker = worktree_root / ".git"
    if not git_marker.is_file():
        return (
            f"Safety abort: {git_marker} is not a linked-worktree file "
            f"(refusing to operate on a main repository or non-worktree directory)."
        )

    entries = parse_worktree_list(source_repo_root)
    if not entries:
        return f"Failed to query `git worktree list` from {source_repo_root}"

    wt_key = norm_path_key(worktree_root)
    src_key = norm_path_key(source_repo_root)
    matched: dict[str, Any] | None = None
    for idx, entry in enumerate(entries):
        entry_path = entry.get("worktree")
        if entry_path is None:
            continue
        if norm_path_key(entry_path) == wt_key:
            if idx == 0 or norm_path_key(entry_path) == src_key:
                return "Safety abort: target path matches the primary repository worktree!"
            matched = entry
            break

    if matched is None:
        return f"Worktree {worktree_root} is not registered in `git worktree list` of {source_repo_root}."

    expected_ref = f"refs/heads/{expected_branch}"
    actual_ref = matched.get("branch")
    if actual_ref != expected_ref:
        return (
            f"Branch mismatch in registered worktree: expected '{expected_ref}', "
            f"found '{actual_ref}'."
        )
    return None


def list_untracked_files_in_worktree(worktree_root: Path) -> list[Path]:
    proc = run_git(
        worktree_root,
        ["status", "--porcelain=v1", "--untracked-files=all", "-z"],
        binary_stdout=True,
    )
    if proc.returncode != 0:
        return []
    entries = [e for e in proc.stdout.split(b"\x00") if e]
    untracked: list[Path] = []
    i = 0
    while i < len(entries):
        rec = entries[i].decode("utf-8", errors="replace")
        i += 1
        if len(rec) < 4:
            continue
        x, y = rec[0], rec[1]
        if x in ("R", "C"):
            i += 1
            continue
        if x == "?" and y == "?":
            rel = rec[3:]
            p = (worktree_root / rel).resolve()
            if p.is_file():
                untracked.append(p)
    return untracked


# ----------------------------- Process & Lock ------------------------------


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            try:
                os.kill(pid, 9)
            except Exception:
                pass


def inspect_lock(control_dir: Path) -> dict[str, Any]:
    lock_path = control_dir / "run.lock"
    if not lock_path.exists():
        return {"exists": False, "state": "none", "lock_path": str(lock_path)}

    try:
        info = read_json(lock_path)
    except Exception as exc:
        return {
            "exists": True,
            "state": "corrupt",
            "lock_path": str(lock_path),
            "error": str(exc),
        }

    runner_pid = int(info.get("runner_pid") or 0)
    worker_pid = int(info.get("worker_pid") or 0)
    runner_alive = is_pid_alive(runner_pid)
    worker_alive = is_pid_alive(worker_pid)
    state = "active" if (runner_alive or worker_alive) else "stale"
    return {
        "exists": True,
        "state": state,
        "lock_path": str(lock_path),
        "runner_pid": runner_pid,
        "runner_alive": runner_alive,
        "worker_pid": worker_pid,
        "worker_alive": worker_alive,
        "round": info.get("round"),
        "started_at": info.get("started_at"),
    }


def acquire_lock(control_dir: Path, round_num: int) -> Path:
    lock_path = control_dir / "run.lock"
    payload = {
        "runner_pid": os.getpid(),
        "worker_pid": None,
        "round": round_num,
        "started_at": utc_now_iso(),
    }
    with lock_path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return lock_path


def update_lock_worker_pid(lock_path: Path, worker_pid: int | None) -> None:
    if not lock_path.exists():
        return
    try:
        info = read_json(lock_path)
        info["worker_pid"] = worker_pid
        write_json_atomic(lock_path, info)
    except Exception:
        pass


def release_lock(lock_path: Path) -> None:
    try:
        if lock_path.exists():
            lock_path.unlink()
    except Exception:
        pass


# ----------------------------- Snapshots & Guard ---------------------------


def snapshot_workspace(work_dir: Path) -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    root = work_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
        for fname in filenames:
            if fname.lower() == ".git" and Path(dirpath).resolve() == root:
                # Linked worktree has a `.git` file at root; guard protects it separately
                continue
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(root).as_posix()
            try:
                size, digest = fingerprint_file(fpath)
                snap[rel] = {"size": size, "sha256": digest}
            except OSError:
                snap[rel] = {"size": -1, "sha256": "UNREADABLE"}
    return snap


def snapshot_control_zone(control_dir: Path, round_num: int) -> dict[str, str]:
    """Hash protected files in control_dir to detect any tampering during Worker/Verifier run."""
    snap: dict[str, str] = {}
    root = control_dir.resolve()
    round_rel_prefix = f"rounds/round_{round_num}/"
    dynamic_allowed = {
        "run.lock",
        f"{round_rel_prefix}worker.log",
        f"{round_rel_prefix}codex_last_msg.md",
        f"{round_rel_prefix}guard_report.json",
        f"{round_rel_prefix}verifier.log",
        f"{round_rel_prefix}result.json",
        f"{round_rel_prefix}round_{round_num}.patch",
        f"{round_rel_prefix}violation.patch",
        f"{round_rel_prefix}outputs_manifest.json",
    }
    dynamic_allowed_norm = {os.path.normcase(p) for p in dynamic_allowed}
    pycache_prefix_norm = os.path.normcase(f"{round_rel_prefix}.pycache_empty/")

    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(root).as_posix()
            rel_norm = os.path.normcase(rel)
            if rel_norm in dynamic_allowed_norm:
                continue
            if rel_norm.startswith(pycache_prefix_norm):
                continue
            if fname.startswith(".run.lock.tmp.") or fname.startswith(".guard_report.json.tmp."):
                continue
            try:
                snap[rel] = sha256_file(fpath)
            except OSError:
                snap[rel] = "UNREADABLE"
    return snap


def evaluate_guard(
    pre_ws: dict[str, dict[str, Any]],
    post_ws: dict[str, dict[str, Any]],
    pre_ctrl: dict[str, str],
    post_ctrl: dict[str, str],
    guard_cfg: dict[str, Any],
    handoff_rel: str,
    round_num: int,
) -> dict[str, Any]:
    """Evaluate 4-level Guard rules: protected > allow_modify > allow_outputs > ignore_noise."""
    handoff_posix = handoff_rel.replace("\\", "/").strip("/")
    current_task_rel = f"{handoff_posix}/round_{round_num}/task.md"
    current_report_rel = f"{handoff_posix}/round_{round_num}/report.md"

    protected_patterns = list(guard_cfg.get("protected") or [])
    protected_patterns.append(current_task_rel)
    for prev_r in range(1, round_num):
        protected_patterns.append(f"{handoff_posix}/round_{prev_r}/**")

    allow_modify_patterns = list(guard_cfg.get("allow_modify") or [])
    allow_modify_patterns.append(current_report_rel)

    allow_outputs_patterns = list(guard_cfg.get("allow_outputs") or [])
    ignore_noise_patterns = list(guard_cfg.get("ignore_noise") or DEFAULT_IGNORE_NOISE)

    changes: list[tuple[str, str]] = []
    pre_keys = set(pre_ws.keys())
    post_keys = set(post_ws.keys())

    for rel in sorted(post_keys - pre_keys):
        changes.append(("added", rel))
    for rel in sorted(pre_keys - post_keys):
        changes.append(("deleted", rel))
    for rel in sorted(pre_keys & post_keys):
        if pre_ws[rel]["sha256"] != post_ws[rel]["sha256"]:
            changes.append(("modified", rel))

    violations: list[dict[str, str]] = []
    allowed_modify: list[dict[str, str]] = []
    allowed_outputs: list[dict[str, str]] = []
    ignored_noise: list[dict[str, str]] = []

    for change_type, rel in changes:
        # Level 1: protected (HIGHEST PRIORITY)
        matched = match_any_glob(rel, protected_patterns)
        if matched is not None:
            violations.append(
                {
                    "zone": "workspace",
                    "change": change_type,
                    "path": rel,
                    "rule_level": "protected",
                    "matched_pattern": matched,
                    "reason": "protected_violation",
                }
            )
            continue

        # Level 2: allow_modify
        matched = match_any_glob(rel, allow_modify_patterns)
        if matched is not None:
            allowed_modify.append(
                {
                    "change": change_type,
                    "path": rel,
                    "matched_pattern": matched,
                }
            )
            continue

        # Level 3: allow_outputs
        matched = match_any_glob(rel, allow_outputs_patterns)
        if matched is not None:
            if change_type == "deleted":
                violations.append(
                    {
                        "zone": "workspace",
                        "change": change_type,
                        "path": rel,
                        "rule_level": "allow_outputs",
                        "matched_pattern": matched,
                        "reason": "output_deletion_disallowed",
                    }
                )
            else:
                allowed_outputs.append(
                    {
                        "change": change_type,
                        "path": rel,
                        "matched_pattern": matched,
                    }
                )
            continue

        # Level 4: ignore_noise
        matched = match_any_glob(rel, ignore_noise_patterns)
        if matched is not None:
            ignored_noise.append(
                {
                    "change": change_type,
                    "path": rel,
                    "matched_pattern": matched,
                }
            )
            continue

        # Default Deny
        violations.append(
            {
                "zone": "workspace",
                "change": change_type,
                "path": rel,
                "rule_level": "default_deny",
                "matched_pattern": "",
                "reason": "unallowed_change",
            }
        )

    # Control Zone Integrity Check (always Level 1: protected)
    pre_ckeys = set(pre_ctrl.keys())
    post_ckeys = set(post_ctrl.keys())
    for rel in sorted(post_ckeys - pre_ckeys):
        violations.append(
            {
                "zone": "control_dir",
                "change": "added",
                "path": rel,
                "rule_level": "protected",
                "matched_pattern": "<control_dir>",
                "reason": "control_zone_tampered",
            }
        )
    for rel in sorted(pre_ckeys - post_ckeys):
        violations.append(
            {
                "zone": "control_dir",
                "change": "deleted",
                "path": rel,
                "rule_level": "protected",
                "matched_pattern": "<control_dir>",
                "reason": "control_zone_tampered",
            }
        )
    for rel in sorted(pre_ckeys & post_ckeys):
        if pre_ctrl[rel] != post_ctrl[rel]:
            violations.append(
                {
                    "zone": "control_dir",
                    "change": "modified",
                    "path": rel,
                    "rule_level": "protected",
                    "matched_pattern": "<control_dir>",
                    "reason": "control_zone_tampered",
                }
            )

    return {
        "passed": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
        "allowed_modify": allowed_modify,
        "allowed_outputs": allowed_outputs,
        "ignored_noise": ignored_noise,
    }


# ----------------------------- Subprocess Runner ---------------------------


def resolve_codex_argv(
    executable: str,
    work_dir: Path,
    sandbox: str,
    approval_policy: str,
    last_msg_path: Path,
    extra_args: list[str],
) -> tuple[list[str] | None, str | None]:
    resolved = shutil.which(executable)
    if not resolved:
        return None, f"Codex executable not found on PATH: {executable}"

    base_cmd: list[str]
    resolved_path = Path(resolved)
    if os.name == "nt" and resolved_path.suffix.lower() in (".cmd", ".bat"):
        codex_js = resolved_path.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node_exe = resolved_path.parent / "node.exe"
        if not node_exe.exists():
            node_found = shutil.which("node")
            node_exe = Path(node_found) if node_found else None  # type: ignore[assignment]
        if codex_js.exists() and node_exe:
            base_cmd = [str(node_exe), str(codex_js)]
        else:
            base_cmd = [str(resolved_path)]
    else:
        base_cmd = [str(resolved_path)]

    argv = base_cmd + [
        "exec",
        "-C",
        str(work_dir),
        "-s",
        sandbox,
        "-c",
        f'approval_policy="{approval_policy}"',
        "--ephemeral",
        "--color",
        "never",
        "-o",
        str(last_msg_path),
    ]
    if not has_git_marker_in_ancestors(work_dir):
        argv.append("--skip-git-repo-check")
    if extra_args:
        argv.extend(extra_args)
    argv.append("-")
    return argv, None


def run_process_capture(
    argv: list[str],
    cwd: Path,
    log_path: Path,
    timeout_sec: int,
    stdin_text: str | None = None,
    lock_path: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a child process synchronously, enforce timeout with full tree kill, and close handles."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start_ts = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    spawn_error: str | None = None

    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    if extra_env:
        env.update(extra_env)

    with log_path.open("wb") as log_f:
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                env=env,
                **popen_kwargs,
            )
            if lock_path is not None:
                update_lock_worker_pid(lock_path, proc.pid)

            if stdin_text is not None and proc.stdin is not None:
                stdin_bytes = stdin_text.encode("utf-8")

                def _feed_stdin(pipe: Any, data: bytes) -> None:
                    try:
                        pipe.write(data)
                        pipe.flush()
                    except OSError:
                        pass
                    finally:
                        try:
                            pipe.close()
                        except OSError:
                            pass

                writer = threading.Thread(
                    target=_feed_stdin,
                    args=(proc.stdin, stdin_bytes),
                    daemon=True,
                )
                writer.start()
                writer.join(timeout=min(5.0, float(max(1, timeout_sec))))

            try:
                exit_code = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process_tree(proc.pid)
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                exit_code = -1
        except FileNotFoundError as exc:
            spawn_error = f"Executable not found: {exc}"
        except OSError as exc:
            spawn_error = f"OS error launching process: {exc}"
        finally:
            if proc is not None and proc.poll() is None:
                kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if lock_path is not None:
                update_lock_worker_pid(lock_path, None)
            try:
                log_f.flush()
            except Exception:
                pass

    duration_sec = round(time.monotonic() - start_ts, 3)
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "spawn_error": spawn_error,
        "duration_sec": duration_sec,
    }


# ----------------------------- Fingerprinting ------------------------------


def compute_error_fingerprint(
    exec_status: str,
    guard_report: dict[str, Any] | None,
    verifier_exit: int | None,
    verifier_log_path: Path | None,
    infra_error_code: str | None = None,
    timeout_phase: str | None = None,
) -> str | None:
    if exec_status == EXEC_STATUS_VERIFIER_PASSED:
        return None
    if exec_status == EXEC_STATUS_TIMEOUT:
        return f"TIMEOUT:{timeout_phase or 'unknown'}"
    if exec_status == EXEC_STATUS_INFRA_ERROR:
        return f"INFRA:{infra_error_code or 'unknown'}"
    if exec_status == EXEC_STATUS_GUARD_VIOLATION and guard_report:
        keys = sorted(
            {
                f"{v.get('zone')}:{v.get('rule_level')}:{v.get('reason')}:{v.get('path')}"
                for v in guard_report.get("violations", [])
            }
        )
        raw = "|".join(keys)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return f"GUARD:{digest}"

    sig_lines: list[str] = [f"exit={verifier_exit}"]
    if verifier_log_path and verifier_log_path.exists():
        try:
            text = verifier_log_path.read_text(encoding="utf-8", errors="replace")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            tail = lines[-5:]
            for ln in tail:
                ln = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", ln)
                ln = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?", "<TS>", ln)
                sig_lines.append(ln)
        except OSError:
            pass
    raw = "\n".join(sig_lines)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"VERIFIER:{verifier_exit}:{digest}"


# ----------------------------- Git Snapshot Logic --------------------------


def create_targeted_snapshot(
    cfg: dict[str, Any],
    state: dict[str, Any],
    guard_report: dict[str, Any],
    exec_work_dir: Path,
    round_ctrl_dir: Path,
    round_num: int,
    start_commit: str,
    exec_status: str,
) -> dict[str, Any]:
    """Selectively stage ONLY authorized source/config changes (never `git add -A`),
    emit round_<N>.patch relative to start_commit, and record a traceable snapshot commit."""
    id_err = verify_worktree_identity(cfg, state)
    if id_err:
        return {"ok": False, "error": id_err}

    git_cfg = cfg["git"]
    worktree_root = Path(git_cfg["worktree_root"]).resolve()
    subdir_rel = str(git_cfg.get("source_subdir_rel") or ".")
    handoff_posix = str(cfg.get("handoff_rel") or DEFAULT_HANDOFF_REL).replace("\\", "/").strip("/")
    large_limit = int(git_cfg.get("large_file_threshold_bytes") or (DEFAULT_LARGE_FILE_MB * 1024 * 1024))

    guard_cfg = cfg.get("guard") or {}
    exclude_patterns = list(DEFAULT_SNAPSHOT_EXCLUDE)
    exclude_patterns.extend(list(git_cfg.get("snapshot_exclude") or []))
    exclude_patterns.extend(list(guard_cfg.get("allow_outputs") or []))
    exclude_patterns.extend(list(guard_cfg.get("ignore_noise") or DEFAULT_IGNORE_NOISE))
    exclude_patterns.append(f"{handoff_posix}/**")

    staged_paths: list[str] = []
    excluded_items: list[dict[str, Any]] = []

    for item in guard_report.get("allowed_modify") or []:
        rel = item["path"]
        change = item["change"]
        if match_any_glob(rel, exclude_patterns) is not None:
            excluded_items.append({"path": rel, "change": change, "reason": "snapshot_exclude_rule"})
            continue

        abs_file = exec_work_dir / rel
        if change != "deleted" and abs_file.exists():
            try:
                sz = abs_file.stat().st_size
                if sz >= large_limit:
                    excluded_items.append(
                        {"path": rel, "change": change, "size_bytes": sz, "reason": "exceeds_large_file_threshold"}
                    )
                    continue
            except OSError:
                pass

        repo_rel = f"{subdir_rel}/{rel}" if subdir_rel not in ("", ".") else rel
        if change == "deleted":
            p_rm = run_git(worktree_root, ["rm", "--cached", "--ignore-unmatch", "--", repo_rel])
            if p_rm.returncode != 0:
                return {"ok": False, "error": f"git rm --cached failed for {repo_rel}: {p_rm.stderr.strip()}"}
        else:
            p_add = run_git(worktree_root, ["add", "--", repo_rel])
            if p_add.returncode != 0:
                return {"ok": False, "error": f"git add failed for {repo_rel}: {p_add.stderr.strip()}"}
        staged_paths.append(repo_rel)

    # Generate round_N.patch relative to start_commit covering authorized staged changes
    patch_path = round_ctrl_dir / f"round_{round_num}.patch"
    p_diff = run_git(worktree_root, ["diff", "--cached", "--binary", start_commit], binary_stdout=True)
    if p_diff.returncode != 0:
        return {"ok": False, "error": f"git diff --cached failed: {p_diff.stderr.decode('utf-8', errors='replace')}"}
    with patch_path.open("wb") as pf:
        pf.write(p_diff.stdout)

    # Commit snapshot on the experiment branch using ephemeral commit identity (never modifies user git config)
    commit_msg = f"agent-loop({cfg['run_id']}): round {round_num} snapshot ({exec_status})"
    p_commit = run_git(
        worktree_root,
        [
            "-c",
            "user.name=agent-loop-runner",
            "-c",
            "user.email=agent-loop@local",
            "commit",
            "--allow-empty",
            "-m",
            commit_msg,
        ],
    )
    if p_commit.returncode != 0:
        return {"ok": False, "error": f"git commit failed: {(p_commit.stderr or p_commit.stdout).strip()}"}

    p_head = run_git(worktree_root, ["rev-parse", "HEAD"])
    if p_head.returncode != 0:
        return {"ok": False, "error": f"git rev-parse HEAD failed: {p_head.stderr.strip()}"}
    snapshot_commit = p_head.stdout.strip()

    return {
        "ok": True,
        "start_commit": start_commit,
        "snapshot_commit": snapshot_commit,
        "round_patch": str(patch_path),
        "staged_paths": staged_paths,
        "excluded_from_snapshot": excluded_items,
    }


def build_outputs_manifest(
    guard_report: dict[str, Any],
    exec_work_dir: Path,
    round_num: int,
    excluded_from_snapshot: list[dict[str, Any]],
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for item in guard_report.get("allowed_outputs") or []:
        rel = item["path"]
        p = exec_work_dir / rel
        rec: dict[str, Any] = {"path": rel, "change": item["change"], "round": round_num, "category": "output"}
        if p.exists() and p.is_file():
            try:
                size, fp = fingerprint_file(p)
                rec["size_bytes"] = size
                rec["integrity"] = fp
            except OSError:
                rec["size_bytes"] = -1
        entries.append(rec)

    for item in excluded_from_snapshot:
        rel = item["path"]
        p = exec_work_dir / rel
        rec = {
            "path": rel,
            "change": item.get("change"),
            "round": round_num,
            "category": "excluded_non_git",
            "reason": item.get("reason"),
        }
        if p.exists() and p.is_file():
            try:
                size, fp = fingerprint_file(p)
                rec["size_bytes"] = size
                rec["integrity"] = fp
            except OSError:
                rec["size_bytes"] = -1
        entries.append(rec)

    return {"round": round_num, "generated_at": utc_now_iso(), "artifacts": entries}


# ----------------------------- Commands ------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    source_work_dir = Path(args.work_dir).resolve()
    control_dir = (
        Path(args.control_dir).resolve()
        if args.control_dir
        else (DEFAULT_CONTROL_ROOT / args.run_id).resolve()
    )

    err = validate_zones(source_work_dir, control_dir)
    if err:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "INVALID_ZONES",
                "error": err,
            },
            exit_code=2,
        )

    git_mode = args.git_mode
    det = detect_git_repo(source_work_dir)
    is_git_repo = bool(det.get("is_git_repo"))

    large_threshold_bytes = int(args.large_file_mb) * 1024 * 1024
    git_cfg: dict[str, Any] = {
        "enabled": False,
        "mode_requested": git_mode,
        "large_file_threshold_bytes": large_threshold_bytes,
        "snapshot_exclude": list(args.snapshot_exclude or []),
    }

    if git_mode == "on" and not is_git_repo:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "GIT_INIT_FAILED",
                "error": f"--git-mode on requested, but work_dir is not a Git repository: {source_work_dir}",
            },
            exit_code=2,
        )

    exec_work_dir = source_work_dir

    if git_mode in ("auto", "on") and is_git_repo:
        # Strict rule: NEVER silently downgrade a Git repository if Git initialization fails!
        if not det.get("git_available") or det.get("error"):
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": f"Detected Git repository but initialization failed (refusing silent downgrade): {det.get('error')}",
                },
                exit_code=2,
            )

        source_repo_root: Path = det["repo_root"]
        try:
            rel_sub = source_work_dir.relative_to(source_repo_root).as_posix()
        except ValueError:
            rel_sub = "."

        p_head = run_git(source_repo_root, ["rev-parse", "--verify", "HEAD"])
        if p_head.returncode != 0:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": f"Source Git repo has no valid HEAD commit (refusing silent downgrade): {p_head.stderr.strip()}",
                },
                exit_code=2,
            )
        base_commit = p_head.stdout.strip()

        p_branch = run_git(source_repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        source_branch = p_branch.stdout.strip() if p_branch.returncode == 0 else "UNKNOWN"

        source_status = parse_git_status_summary(source_repo_root)
        large_tracked = list_large_tracked_files(source_repo_root, large_threshold_bytes)

        worktree_root = (
            Path(args.worktree_dir).resolve()
            if args.worktree_dir
            else (DEFAULT_WORKTREE_ROOT / args.run_id).resolve()
        )
        wt_zone_err = validate_worktree_zone(source_repo_root, control_dir, worktree_root)
        if wt_zone_err:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": wt_zone_err,
                },
                exit_code=2,
            )
        if worktree_root.exists():
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": f"Target worktree directory already exists: {worktree_root}",
                },
                exit_code=2,
            )

        exp_branch = args.branch or f"agent-loop/{args.run_id}"
        p_check_br = run_git(source_repo_root, ["show-ref", "--verify", f"refs/heads/{exp_branch}"])
        if p_check_br.returncode == 0:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": f"Experiment branch already exists: {exp_branch}",
                },
                exit_code=2,
            )

        worktree_root.parent.mkdir(parents=True, exist_ok=True)
        p_wt = run_git(
            source_repo_root,
            ["worktree", "add", "-b", exp_branch, str(worktree_root), base_commit],
        )
        if p_wt.returncode != 0:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_INIT_FAILED",
                    "error": f"git worktree add failed: {(p_wt.stderr or p_wt.stdout).strip()}",
                },
                exit_code=2,
            )

        exec_work_dir = (worktree_root / rel_sub).resolve() if rel_sub not in ("", ".") else worktree_root
        git_cfg = {
            "enabled": True,
            "mode_requested": git_mode,
            "source_repo_root": str(source_repo_root),
            "source_work_dir": str(source_work_dir),
            "source_subdir_rel": rel_sub,
            "source_branch": source_branch,
            "base_commit": base_commit,
            "source_status_at_init": source_status,
            "worktree_root": str(worktree_root),
            "worktree_work_dir": str(exec_work_dir),
            "branch": exp_branch,
            "large_file_threshold_bytes": large_threshold_bytes,
            "large_tracked_files": large_tracked,
            "large_tracked_warning": (
                "Baseline HEAD contains large tracked files; `git worktree add` checks them out into the worktree."
                if large_tracked
                else None
            ),
            "snapshot_exclude": list(args.snapshot_exclude or []),
        }

    control_dir.mkdir(parents=True, exist_ok=True)
    (control_dir / "rounds").mkdir(parents=True, exist_ok=True)
    (control_dir / "verifier").mkdir(parents=True, exist_ok=True)

    handoff_dir = exec_work_dir / args.handoff_rel
    handoff_dir.mkdir(parents=True, exist_ok=True)

    config_path = control_dir / "config.json"
    if args.config:
        cfg = read_json(Path(args.config))
        cfg["version"] = RUNNER_VERSION
        cfg["run_id"] = cfg.get("run_id") or args.run_id
        cfg["work_dir"] = str(exec_work_dir)
        cfg["source_work_dir"] = str(source_work_dir)
        cfg["control_dir"] = str(control_dir)
        cfg["git"] = git_cfg
        cfg.setdefault("handoff_rel", args.handoff_rel)
        cfg.setdefault("max_rounds", args.max_rounds)
        cfg.setdefault("worker_timeout_sec", args.worker_timeout)
        cfg.setdefault("verifier_timeout_sec", args.verifier_timeout)
    else:
        if args.verifier_arg:
            verifier_argv = list(args.verifier_arg)
        elif args.verifier_argv_json:
            verifier_argv = json.loads(args.verifier_argv_json)
        else:
            verifier_argv = []

        if args.worker_arg:
            custom_worker_argv = list(args.worker_arg)
        elif args.worker_argv_json:
            custom_worker_argv = json.loads(args.worker_argv_json)
        else:
            custom_worker_argv = None
        worker_mode = "custom" if custom_worker_argv else "codex"
        cfg = {
            "version": RUNNER_VERSION,
            "run_id": args.run_id,
            "work_dir": str(exec_work_dir),
            "source_work_dir": str(source_work_dir),
            "control_dir": str(control_dir),
            "handoff_rel": args.handoff_rel,
            "max_rounds": args.max_rounds,
            "worker_timeout_sec": args.worker_timeout,
            "verifier_timeout_sec": args.verifier_timeout,
            "git": git_cfg,
            "worker": {
                "mode": worker_mode,
                "executable": "codex",
                "sandbox": "workspace-write",
                "approval_policy": "never",
                "extra_args": [],
                "custom_argv": custom_worker_argv,
            },
            "verifier": {
                "argv": verifier_argv,
                "cwd": "work_dir",
            },
            "guard": {
                "protected": list(args.protected or []),
                "allow_modify": list(args.allow_modify or []),
                "allow_outputs": list(args.allow_outputs or []),
                "ignore_noise": list(args.ignore_noise or DEFAULT_IGNORE_NOISE),
            },
        }

    write_json_atomic(config_path, cfg)

    state_path = control_dir / "state.json"
    if not state_path.exists() or args.force:
        state = {
            "version": RUNNER_VERSION,
            "run_id": cfg["run_id"],
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "max_rounds": int(cfg.get("max_rounds", DEFAULT_MAX_ROUNDS)),
            "completed_rounds": 0,
            "consecutive_same_error": 0,
            "last_error_fingerprint": None,
            "circuit_breaker_tripped": False,
            "circuit_breaker_reason": None,
            "quarantined": False,
            "quarantine_round": None,
            "quarantine_reason": None,
            "final_verdict": None,
            "current_head_commit": git_cfg.get("base_commit") if git_cfg.get("enabled") else None,
            "worktree_removed": False,
            "branch_deleted": False,
            "rounds": [],
            "rollbacks": [],
            "cleanups": [],
        }
        write_json_atomic(state_path, state)

    return emit_json(
        {
            "ok": True,
            "version": RUNNER_VERSION,
            "run_id": cfg["run_id"],
            "work_dir": str(exec_work_dir),
            "source_work_dir": str(source_work_dir),
            "control_dir": str(control_dir),
            "handoff_dir": str(handoff_dir),
            "config_path": str(config_path),
            "state_path": str(state_path),
            "git": git_cfg,
        },
        exit_code=0,
    )


def cmd_status(args: argparse.Namespace) -> int:
    control_dir = Path(args.control_dir).resolve()
    state_path = control_dir / "state.json"
    config_path = control_dir / "config.json"
    lock_info = inspect_lock(control_dir)

    state = read_json(state_path) if state_path.exists() else None
    cfg = read_json(config_path) if config_path.exists() else None

    return emit_json(
        {
            "ok": True,
            "control_dir": str(control_dir),
            "initialized": bool(state and cfg),
            "lock": lock_info,
            "git": cfg.get("git") if cfg else None,
            "state": state,
        },
        exit_code=0,
    )


def cmd_rollback(args: argparse.Namespace) -> int:
    control_dir = Path(args.control_dir).resolve()
    config_path = control_dir / "config.json"
    state_path = control_dir / "state.json"
    if not config_path.exists() or not state_path.exists():
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "NOT_INITIALIZED",
                "error": f"config.json or state.json missing in {control_dir}",
            },
            exit_code=2,
        )

    cfg = read_json(config_path)
    state = read_json(state_path)

    lock_info = inspect_lock(control_dir)
    if lock_info.get("exists"):
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "LOCK_PRESENT",
                "lock": lock_info,
            },
            exit_code=3,
        )

    if state.get("final_verdict"):
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "RUN_ALREADY_FINALIZED",
                "final_verdict": state.get("final_verdict"),
                "error": "Cannot rollback a finalized run.",
            },
            exit_code=4,
        )

    if state.get("quarantined") and not args.allow_quarantined:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "QUARANTINED_REQUIRES_AUTH",
                "error": "Worktree is quarantined after GUARD_VIOLATION. Pass --allow-quarantined after auditing the violation scene.",
            },
            exit_code=4,
        )

    id_err = verify_worktree_identity(cfg, state)
    if id_err:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "WORKTREE_IDENTITY_MISMATCH",
                "error": id_err,
            },
            exit_code=2,
        )

    # Confirm failure/round evidence is persisted in control_dir before modifying worktree
    rounds_list = state.get("rounds") or []
    if rounds_list:
        latest = rounds_list[-1]
        res_p = Path(latest.get("result_json", ""))
        if not res_p.exists():
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "EVIDENCE_NOT_PERSISTED",
                    "error": f"Latest round result evidence missing in control_dir: {res_p}",
                },
                exit_code=2,
            )

    git_cfg = cfg["git"]
    worktree_root = Path(git_cfg["worktree_root"]).resolve()
    exec_work_dir = Path(cfg["work_dir"]).resolve()
    target_spec = str(args.to).strip()

    if target_spec == "baseline":
        target_commit = str(git_cfg["base_commit"])
    else:
        m = re.fullmatch(r"round_(\d+)", target_spec)
        if not m:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "INVALID_ROLLBACK_TARGET",
                    "error": f"--to must be 'baseline' or 'round_<N>', got '{target_spec}'",
                },
                exit_code=2,
            )
        target_r = int(m.group(1))
        found_commit = None
        for entry in rounds_list:
            if int(entry.get("round", -1)) == target_r:
                found_commit = entry.get("snapshot_commit")
                break
        if not found_commit:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "ROLLBACK_TARGET_NOT_FOUND",
                    "error": f"No snapshot_commit recorded for {target_spec}.",
                },
                exit_code=2,
            )
        target_commit = str(found_commit)

    p_verify = run_git(worktree_root, ["rev-parse", "--verify", f"{target_commit}^{{commit}}"])
    if p_verify.returncode != 0:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "INVALID_TARGET_COMMIT",
                "error": f"Target commit not found in worktree: {target_commit}",
            },
            exit_code=2,
        )

    p_from = run_git(worktree_root, ["rev-parse", "HEAD"])
    from_commit = p_from.stdout.strip() if p_from.returncode == 0 else None

    # 1. Reset tracked files in isolated worktree ONLY
    p_reset = run_git(worktree_root, ["reset", "--hard", target_commit])
    if p_reset.returncode != 0:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "GIT_RESET_FAILED",
                "error": (p_reset.stderr or p_reset.stdout).strip(),
            },
            exit_code=2,
        )

    guard_cfg = cfg.get("guard") or {}
    handoff_posix = str(cfg.get("handoff_rel") or DEFAULT_HANDOFF_REL).replace("\\", "/").strip("/")
    protected_patterns = list(guard_cfg.get("protected") or [])
    protected_patterns.append(f"{handoff_posix}/**")
    allow_modify_patterns = list(guard_cfg.get("allow_modify") or [])
    allow_outputs_patterns = list(guard_cfg.get("allow_outputs") or [])
    ignore_noise_patterns = list(guard_cfg.get("ignore_noise") or DEFAULT_IGNORE_NOISE)

    # 2. Remove untracked source/noise files introduced in later rounds (never touch protected or unrelated files)
    removed_untracked_sources: list[str] = []
    for untracked_abs in list_untracked_files_in_worktree(worktree_root):
        if not is_subpath(untracked_abs, exec_work_dir):
            continue
        rel = untracked_abs.relative_to(exec_work_dir).as_posix()
        if match_any_glob(rel, protected_patterns) is not None:
            continue
        if (
            match_any_glob(rel, allow_modify_patterns) is not None
            or match_any_glob(rel, ignore_noise_patterns) is not None
        ):
            try:
                untracked_abs.unlink()
                removed_untracked_sources.append(rel)
            except OSError:
                pass

    # 3. Archive & clear experiment outputs in allow_outputs so next round cannot reuse stale artifacts
    archive_dir = control_dir / "archived_outputs" / f"rollback_{utc_stamp_compact()}_to_{target_spec}"
    archived_output_files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(exec_work_dir):
        dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            rel = fpath.relative_to(exec_work_dir).as_posix()
            if match_any_glob(rel, protected_patterns) is not None:
                continue
            if match_any_glob(rel, allow_outputs_patterns) is not None:
                dest = archive_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fpath, dest)
                try:
                    fpath.unlink()
                except OSError:
                    pass
                archived_output_files.append(rel)

    # 4. Update state.json (NEVER reset completed_rounds!)
    rollback_rec = {
        "timestamp": utc_now_iso(),
        "from_commit": from_commit,
        "to_target": target_spec,
        "to_commit": target_commit,
        "removed_untracked_sources": sorted(removed_untracked_sources),
        "archived_outputs_dir": str(archive_dir) if archived_output_files else None,
        "archived_output_files": sorted(archived_output_files),
        "completed_rounds_preserved": int(state.get("completed_rounds", 0)),
    }
    state.setdefault("rollbacks", []).append(rollback_rec)
    state["current_head_commit"] = target_commit
    state["consecutive_same_error"] = 0
    state["last_error_fingerprint"] = None
    state["circuit_breaker_tripped"] = False
    state["circuit_breaker_reason"] = None
    if args.allow_quarantined and state.get("quarantined"):
        state["quarantined"] = False
        state["quarantine_cleared_by_rollback"] = utc_now_iso()
    state["updated_at"] = utc_now_iso()
    write_json_atomic(state_path, state)

    return emit_json(
        {
            "ok": True,
            "run_id": cfg["run_id"],
            "rollback": rollback_rec,
            "completed_rounds": state["completed_rounds"],
            "max_rounds": state["max_rounds"],
        },
        exit_code=0,
    )


def cmd_cleanup(args: argparse.Namespace) -> int:
    control_dir = Path(args.control_dir).resolve()
    lock_info = inspect_lock(control_dir)
    killed_pids: list[int] = []

    if lock_info.get("exists"):
        for key in ("worker_pid", "runner_pid"):
            pid = int(lock_info.get(key) or 0)
            if pid > 0 and pid != os.getpid() and is_pid_alive(pid):
                kill_process_tree(pid)
                killed_pids.append(pid)
        release_lock(control_dir / "run.lock")

    config_path = control_dir / "config.json"
    state_path = control_dir / "state.json"
    cfg = read_json(config_path) if config_path.exists() else None
    state = read_json(state_path) if state_path.exists() else None

    worktree_removed = False
    branch_deleted = False
    worktree_note: str | None = None

    if args.remove_worktree or args.delete_branch:
        if not cfg or not state:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "NOT_INITIALIZED",
                    "error": f"config.json or state.json missing in {control_dir}",
                },
                exit_code=2,
            )
        git_cfg = cfg.get("git") or {}
        if not git_cfg.get("enabled"):
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "GIT_NOT_ENABLED",
                    "error": "This run is not in Git worktree mode.",
                },
                exit_code=2,
            )

        if state.get("quarantined") and not args.allow_quarantined:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "QUARANTINED_REQUIRES_AUTH",
                    "error": "Refusing to remove quarantined worktree without explicit --allow-quarantined.",
                },
                exit_code=4,
            )

        source_repo_root = Path(git_cfg["source_repo_root"]).resolve()
        worktree_root = Path(git_cfg["worktree_root"]).resolve()
        exec_work_dir = Path(cfg["work_dir"]).resolve()
        exp_branch = str(git_cfg["branch"])
        source_branch = str(git_cfg.get("source_branch") or "")

        if args.remove_worktree and worktree_root.exists():
            id_err = verify_worktree_identity(cfg, state)
            if id_err:
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "WORKTREE_IDENTITY_MISMATCH",
                        "error": id_err,
                    },
                    exit_code=2,
                )

            # Check whether worktree has genuine uncommitted dirty changes (ignoring handoff & noise)
            handoff_posix = str(cfg.get("handoff_rel") or DEFAULT_HANDOFF_REL).replace("\\", "/").strip("/")
            ignore_patterns = list((cfg.get("guard") or {}).get("ignore_noise") or DEFAULT_IGNORE_NOISE)
            ignore_patterns.append(f"{handoff_posix}/**")
            ignore_patterns.extend(list((cfg.get("guard") or {}).get("allow_outputs") or []))

            p_st = run_git(worktree_root, ["status", "--porcelain=v1", "--untracked-files=all", "-z"], binary_stdout=True)
            dirty_files: list[str] = []
            if p_st.returncode == 0:
                entries = [e for e in p_st.stdout.split(b"\x00") if e]
                i = 0
                while i < len(entries):
                    rec = entries[i].decode("utf-8", errors="replace")
                    i += 1
                    if len(rec) < 4:
                        continue
                    x, y = rec[0], rec[1]
                    rel_wt = rec[3:]
                    if x in ("R", "C"):
                        i += 1
                    # Normalize relative to exec_work_dir if possible
                    abs_f = (worktree_root / rel_wt).resolve()
                    rel_check = (
                        abs_f.relative_to(exec_work_dir).as_posix()
                        if is_subpath(abs_f, exec_work_dir)
                        else rel_wt
                    )
                    if x == "?" and y == "?" and match_any_glob(rel_check, ignore_patterns) is not None:
                        continue
                    dirty_files.append(rel_wt)

            if dirty_files and not args.force_dirty:
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "DIRTY_WORKTREE",
                        "dirty_files": dirty_files[:20],
                        "error": "Worktree has uncommitted changes. Refusing removal without explicit --force-dirty.",
                    },
                    exit_code=4,
                )

            # Remove only untracked handoff/outputs inside clean worktree so `git worktree remove` succeeds
            if not dirty_files:
                handoff_abs = exec_work_dir / handoff_posix
                if handoff_abs.exists():
                    shutil.rmtree(handoff_abs, ignore_errors=True)
                # Clear untracked allowed_outputs/noise files if any
                for u_abs in list_untracked_files_in_worktree(worktree_root):
                    if is_subpath(u_abs, exec_work_dir):
                        rel_u = u_abs.relative_to(exec_work_dir).as_posix()
                        if match_any_glob(rel_u, ignore_patterns) is not None:
                            try:
                                u_abs.unlink()
                            except OSError:
                                pass

            # NEVER run repo-wide `git worktree prune`! Remove ONLY this exact worktree!
            rm_args = ["worktree", "remove"]
            if args.force_dirty:
                rm_args.append("--force")
            rm_args.append(str(worktree_root))
            p_rm = run_git(source_repo_root, rm_args)
            if p_rm.returncode != 0:
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "WORKTREE_REMOVE_FAILED",
                        "error": (p_rm.stderr or p_rm.stdout).strip(),
                    },
                    exit_code=2,
                )
            worktree_removed = True
            state["worktree_removed"] = True
        elif args.remove_worktree and not worktree_root.exists():
            worktree_note = "Worktree directory already absent."
            state["worktree_removed"] = True

        if args.delete_branch:
            if worktree_root.exists():
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "WORKTREE_STILL_EXISTS",
                        "error": "Remove the worktree (--remove-worktree) before deleting the experiment branch.",
                    },
                    exit_code=4,
                )
            if exp_branch == source_branch or not exp_branch:
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "REFUSING_SOURCE_BRANCH_DELETE",
                        "error": f"Refusing to delete branch '{exp_branch}' matching source branch.",
                    },
                    exit_code=4,
                )
            p_br = run_git(source_repo_root, ["branch", "-D", exp_branch])
            if p_br.returncode != 0:
                return emit_json(
                    {
                        "ok": False,
                        "exec_status": EXEC_STATUS_INFRA_ERROR,
                        "error_code": "BRANCH_DELETE_FAILED",
                        "error": (p_br.stderr or p_br.stdout).strip(),
                    },
                    exit_code=2,
                )
            branch_deleted = True
            state["branch_deleted"] = True

    if state is not None:
        state.setdefault("cleanups", []).append(
            {
                "timestamp": utc_now_iso(),
                "previous_lock_state": lock_info.get("state"),
                "killed_pids": killed_pids,
                "worktree_removed": worktree_removed,
                "branch_deleted": branch_deleted,
            }
        )
        state["updated_at"] = utc_now_iso()
        write_json_atomic(state_path, state)

    return emit_json(
        {
            "ok": True,
            "control_dir": str(control_dir),
            "previous_lock": lock_info,
            "killed_pids": killed_pids,
            "lock_cleared": not (control_dir / "run.lock").exists(),
            "worktree_removed": worktree_removed,
            "branch_deleted": branch_deleted,
            "note": worktree_note,
        },
        exit_code=0,
    )


def cmd_record_verdict(args: argparse.Namespace) -> int:
    control_dir = Path(args.control_dir).resolve()
    state_path = control_dir / "state.json"
    if not state_path.exists():
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "NOT_INITIALIZED",
                "error": f"state.json not found in {control_dir}",
            },
            exit_code=2,
        )

    verdict = args.verdict
    if verdict not in VALID_VERDICTS:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "INVALID_VERDICT",
                "error": f"Invalid verdict '{verdict}'. Must be one of: {', '.join(VALID_VERDICTS)}",
            },
            exit_code=2,
        )

    state = read_json(state_path)
    round_num = int(args.round)

    matched_entry = None
    for entry in state.get("rounds", []):
        if int(entry.get("round", -1)) == round_num:
            matched_entry = entry
            break

    if matched_entry is None:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "ROUND_NOT_EXECUTED",
                "error": f"Round {round_num} has not been executed yet.",
            },
            exit_code=2,
        )

    # Core hardening: already-recorded formal verdicts CANNOT be silently overwritten!
    if matched_entry.get("verdict") is not None:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "VERDICT_ALREADY_RECORDED",
                "existing_verdict": matched_entry.get("verdict"),
                "error": f"Round {round_num} already has a recorded verdict '{matched_entry.get('verdict')}'. Overwriting is forbidden.",
            },
            exit_code=4,
        )

    # Core hardening: hard failure exec_status CANNOT be rewritten as PASS!
    round_exec_status = matched_entry.get("exec_status")
    if verdict == "PASS" and round_exec_status != EXEC_STATUS_VERIFIER_PASSED:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "CANNOT_PASS_FAILED_ROUND",
                "round_exec_status": round_exec_status,
                "error": f"Cannot record verdict 'PASS' for round {round_num} with exec_status '{round_exec_status}'.",
            },
            exit_code=4,
        )

    round_dir = control_dir / "rounds" / f"round_{round_num}"
    round_dir.mkdir(parents=True, exist_ok=True)
    verdict_md = round_dir / "verdict.md"

    md_lines = [
        f"# Round {round_num} 监工语义裁决",
        "",
        f"* **客观状态（exec_status）**：`{round_exec_status}`",
        f"* **裁决（verdict）**：`{verdict}`",
        f"* **时间（UTC）**：`{utc_now_iso()}`",
        "",
        "## 裁决说明",
        args.reason.strip(),
        "",
    ]
    with verdict_md.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(md_lines))

    matched_entry["verdict"] = verdict
    matched_entry["verdict_reason"] = args.reason.strip()
    matched_entry["verdict_at"] = utc_now_iso()

    if verdict in FINAL_VERDICTS:
        state["final_verdict"] = verdict
    state["updated_at"] = utc_now_iso()
    write_json_atomic(state_path, state)

    return emit_json(
        {
            "ok": True,
            "round": round_num,
            "round_exec_status": round_exec_status,
            "verdict": verdict,
            "verdict_md": str(verdict_md),
        },
        exit_code=0,
    )


def cmd_run_round(args: argparse.Namespace) -> int:
    control_dir = Path(args.control_dir).resolve()
    config_path = control_dir / "config.json"
    state_path = control_dir / "state.json"

    if not config_path.exists() or not state_path.exists():
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "NOT_INITIALIZED",
                "error": f"config.json or state.json missing in {control_dir}",
            },
            exit_code=2,
        )

    cfg = read_json(config_path)
    state = read_json(state_path)
    git_cfg = cfg.get("git") or {}
    git_enabled = bool(git_cfg.get("enabled"))

    work_dir = Path(cfg["work_dir"]).resolve()
    zone_err = validate_zones(work_dir, control_dir)
    if zone_err:
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "INVALID_ZONES",
                "error": zone_err,
            },
            exit_code=2,
        )

    if git_enabled:
        id_err = verify_worktree_identity(cfg, state)
        if id_err:
            return emit_json(
                {
                    "ok": False,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "WORKTREE_IDENTITY_MISMATCH",
                    "error": id_err,
                },
                exit_code=2,
            )

    # Lock check (no auto-recovery; require explicit cleanup)
    lock_info = inspect_lock(control_dir)
    if lock_info.get("exists"):
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "LOCK_PRESENT",
                "lock": lock_info,
                "hint": f"Run cleanup explicitly before retrying: loop_runner.py cleanup --control-dir \"{control_dir}\"",
            },
            exit_code=3,
        )

    # Core hardening: finalized, quarantined, or circuit-broken runs CANNOT start a new round!
    if state.get("final_verdict"):
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "RUN_ALREADY_FINALIZED",
                "final_verdict": state.get("final_verdict"),
                "error": f"Run already finalized with verdict '{state.get('final_verdict')}'. Cannot start new round.",
            },
            exit_code=4,
        )

    if state.get("quarantined"):
        return emit_json(
            {
                "ok": False,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "RUN_QUARANTINED",
                "quarantine_round": state.get("quarantine_round"),
                "quarantine_reason": state.get("quarantine_reason"),
                "error": "Run is quarantined due to GUARD_VIOLATION. Audit scene before authorized rollback/cleanup.",
            },
            exit_code=4,
        )

    max_rounds = int(cfg.get("max_rounds", DEFAULT_MAX_ROUNDS))
    round_num = int(args.round) if args.round is not None else int(state.get("completed_rounds", 0)) + 1

    # Core hardening: already-recorded rounds CANNOT be silently overwritten!
    for existing in state.get("rounds", []):
        if int(existing.get("round", -1)) == round_num:
            return emit_json(
                {
                    "ok": False,
                    "round": round_num,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "ROUND_ALREADY_RECORDED",
                    "error": f"Round {round_num} is already recorded. Overwriting formal round results is forbidden.",
                },
                exit_code=4,
            )

    if round_num > max_rounds and not args.allow_exceed_max:
        return emit_json(
            {
                "ok": False,
                "round": round_num,
                "max_rounds": max_rounds,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "MAX_ROUNDS_EXCEEDED",
                "max_rounds_reached": True,
                "error": f"Requested round {round_num} exceeds max_rounds ({max_rounds}).",
            },
            exit_code=4,
        )

    if state.get("circuit_breaker_tripped") and not args.override_breaker:
        return emit_json(
            {
                "ok": False,
                "round": round_num,
                "max_rounds": max_rounds,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "CIRCUIT_BREAKER_TRIPPED",
                "circuit_breaker_tripped": True,
                "circuit_breaker_reason": state.get("circuit_breaker_reason"),
                "error": "Circuit breaker already tripped by consecutive identical blocking errors.",
            },
            exit_code=4,
        )

    handoff_rel = str(cfg.get("handoff_rel") or DEFAULT_HANDOFF_REL)
    handoff_round_dir = work_dir / handoff_rel / f"round_{round_num}"
    handoff_round_dir.mkdir(parents=True, exist_ok=True)
    task_md = handoff_round_dir / "task.md"
    report_md = handoff_round_dir / "report.md"

    if args.task_file:
        src_task = Path(args.task_file).resolve()
        if not src_task.exists():
            return emit_json(
                {
                    "ok": False,
                    "round": round_num,
                    "exec_status": EXEC_STATUS_INFRA_ERROR,
                    "error_code": "TASK_FILE_MISSING",
                    "error": f"Provided task file does not exist: {src_task}",
                },
                exit_code=2,
            )
        shutil.copyfile(src_task, task_md)

    if not task_md.exists():
        return emit_json(
            {
                "ok": False,
                "round": round_num,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "TASK_MD_MISSING",
                "error": f"Round task file not found: {task_md}",
            },
            exit_code=2,
        )

    round_ctrl_dir = control_dir / "rounds" / f"round_{round_num}"
    round_ctrl_dir.mkdir(parents=True, exist_ok=True)
    worker_log = round_ctrl_dir / "worker.log"
    last_msg_path = round_ctrl_dir / "codex_last_msg.md"
    verifier_log = round_ctrl_dir / "verifier.log"
    guard_report_path = round_ctrl_dir / "guard_report.json"
    result_json_path = round_ctrl_dir / "result.json"
    outputs_manifest_path = round_ctrl_dir / "outputs_manifest.json"

    # Acquire lockfile atomically
    try:
        lock_path = acquire_lock(control_dir, round_num)
    except FileExistsError:
        return emit_json(
            {
                "ok": False,
                "round": round_num,
                "exec_status": EXEC_STATUS_INFRA_ERROR,
                "error_code": "LOCK_RACE",
                "lock": inspect_lock(control_dir),
            },
            exit_code=3,
        )

    exec_status = EXEC_STATUS_INFRA_ERROR
    infra_error_code: str | None = None
    infra_error_msg: str | None = None
    timeout_phase: str | None = None
    worker_res: dict[str, Any] = {"exit_code": None, "timed_out": False, "duration_sec": 0.0}
    verifier_res: dict[str, Any] = {"exit_code": None, "timed_out": False, "duration_sec": 0.0}
    guard_report: dict[str, Any] | None = None
    post_verifier_guard_violation = False
    start_commit: str | None = None
    snapshot_info: dict[str, Any] | None = None
    violation_patch_path: Path | None = None

    try:
        if git_enabled:
            wt_root = Path(git_cfg["worktree_root"]).resolve()
            p_start = run_git(wt_root, ["rev-parse", "HEAD"])
            if p_start.returncode != 0:
                infra_error_code = "GIT_HEAD_ERROR"
                infra_error_msg = p_start.stderr.strip()
            else:
                start_commit = p_start.stdout.strip()

        # Step 1: Pre-run snapshots (workspace + control zone)
        pre_ws = snapshot_workspace(work_dir)
        pre_ctrl = snapshot_control_zone(control_dir, round_num)

        # Step 2: Prepare Worker command & prompt
        worker_cfg = cfg.get("worker") or {}
        worker_mode = worker_cfg.get("mode", "codex")
        worker_timeout = int(
            args.worker_timeout
            if args.worker_timeout is not None
            else cfg.get("worker_timeout_sec", DEFAULT_WORKER_TIMEOUT_SEC)
        )

        git_rule_line = (
            "4. 严禁执行任何 Git 写操作（禁止 git commit / checkout / reset / clean / stash / merge / branch / worktree）；Git 版本管理由外层 Runner 负责。\n"
            if git_enabled
            else ""
        )
        prompt_text = (
            f"请严格阅读并执行 {task_md} 中的所有要求。\n"
            f"硬性边界约束：\n"
            f"1. 严禁扫描、读取或写入工作区（{work_dir}）之外的任何目录或文件。\n"
            f"2. 若终端当前目录不在工作区，请直接使用绝对路径操作 {work_dir} 内的文件。\n"
            f"3. 严禁修改任务书 {task_md} 或任何受保护文件。\n"
            f"{git_rule_line}"
            f"完成后，务必将修改的文件列表、运行命令与退出码、关键结果日志及逐项自检结论写入 {report_md}。"
        )

        worker_argv: list[str] | None = None
        if infra_error_code is None:
            if worker_mode == "codex":
                worker_argv, resolve_err = resolve_codex_argv(
                    executable=str(worker_cfg.get("executable") or "codex"),
                    work_dir=work_dir,
                    sandbox=str(worker_cfg.get("sandbox") or "workspace-write"),
                    approval_policy=str(worker_cfg.get("approval_policy") or "never"),
                    last_msg_path=last_msg_path,
                    extra_args=list(worker_cfg.get("extra_args") or []),
                )
                if resolve_err:
                    infra_error_code = "CODEX_NOT_FOUND"
                    infra_error_msg = resolve_err
            elif worker_mode == "custom":
                raw_argv = worker_cfg.get("custom_argv") or []
                if not raw_argv:
                    infra_error_code = "WORKER_ARGV_EMPTY"
                    infra_error_msg = "worker.mode is 'custom' but worker.custom_argv is empty"
                else:
                    fmt_vars = {
                        "work_dir": str(work_dir),
                        "control_dir": str(control_dir),
                        "task_file": str(task_md),
                        "report_file": str(report_md),
                        "last_msg": str(last_msg_path),
                        "round": str(round_num),
                    }
                    worker_argv = [str(a).format(**fmt_vars) for a in raw_argv]
            else:
                infra_error_code = "INVALID_WORKER_MODE"
                infra_error_msg = f"Unsupported worker mode: {worker_mode}"

        # Step 3: Run Worker
        if worker_argv is not None and infra_error_code is None:
            worker_res = run_process_capture(
                argv=worker_argv,
                cwd=work_dir,
                log_path=worker_log,
                timeout_sec=worker_timeout,
                stdin_text=prompt_text,
                lock_path=lock_path,
            )

            if worker_res.get("spawn_error"):
                exec_status = EXEC_STATUS_INFRA_ERROR
                infra_error_code = "WORKER_SPAWN_ERROR"
                infra_error_msg = str(worker_res["spawn_error"])
            elif worker_res.get("timed_out"):
                exec_status = EXEC_STATUS_TIMEOUT
                timeout_phase = "worker"
            else:
                # Step 4: Post-Worker Guard & Control Zone evaluation
                post_ws = snapshot_workspace(work_dir)
                post_ctrl = snapshot_control_zone(control_dir, round_num)
                guard_report = evaluate_guard(
                    pre_ws=pre_ws,
                    post_ws=post_ws,
                    pre_ctrl=pre_ctrl,
                    post_ctrl=post_ctrl,
                    guard_cfg=cfg.get("guard") or {},
                    handoff_rel=handoff_rel,
                    round_num=round_num,
                )
                write_json_atomic(guard_report_path, guard_report)

                if not guard_report["passed"]:
                    exec_status = EXEC_STATUS_GUARD_VIOLATION
                else:
                    # Step 5: Independent Verifier with isolated empty PYTHONPYCACHEPREFIX
                    verifier_cfg = cfg.get("verifier") or {}
                    v_argv_raw = verifier_cfg.get("argv") or []
                    if not v_argv_raw:
                        exec_status = EXEC_STATUS_INFRA_ERROR
                        infra_error_code = "VERIFIER_NOT_CONFIGURED"
                        infra_error_msg = "verifier.argv is empty in config.json"
                    else:
                        fmt_vars = {
                            "work_dir": str(work_dir),
                            "control_dir": str(control_dir),
                            "task_file": str(task_md),
                            "report_file": str(report_md),
                            "round": str(round_num),
                        }
                        v_argv = [str(a).format(**fmt_vars) for a in v_argv_raw]
                        v_cwd_mode = verifier_cfg.get("cwd", "work_dir")
                        v_cwd = (
                            control_dir
                            if v_cwd_mode == "control_dir"
                            else (work_dir if v_cwd_mode == "work_dir" else Path(v_cwd_mode).resolve())
                        )
                        v_timeout = int(
                            args.verifier_timeout
                            if args.verifier_timeout is not None
                            else cfg.get("verifier_timeout_sec", DEFAULT_VERIFIER_TIMEOUT_SEC)
                        )
                        pycache_empty = round_ctrl_dir / ".pycache_empty"
                        if pycache_empty.exists():
                            shutil.rmtree(pycache_empty, ignore_errors=True)
                        pycache_empty.mkdir(parents=True, exist_ok=True)
                        try:
                            verifier_res = run_process_capture(
                                argv=v_argv,
                                cwd=v_cwd,
                                log_path=verifier_log,
                                timeout_sec=v_timeout,
                                stdin_text=None,
                                lock_path=lock_path,
                                extra_env={
                                    "PYTHONDONTWRITEBYTECODE": "1",
                                    "PYTHONPYCACHEPREFIX": str(pycache_empty),
                                },
                            )
                        finally:
                            shutil.rmtree(pycache_empty, ignore_errors=True)

                        if verifier_res.get("spawn_error"):
                            exec_status = EXEC_STATUS_INFRA_ERROR
                            infra_error_code = "VERIFIER_SPAWN_ERROR"
                            infra_error_msg = str(verifier_res["spawn_error"])
                        elif verifier_res.get("timed_out"):
                            exec_status = EXEC_STATUS_TIMEOUT
                            timeout_phase = "verifier"
                        else:
                            # Step 5b (Core hardening): Re-check Guard & Control Zone integrity AFTER Verifier!
                            post_v_ws = snapshot_workspace(work_dir)
                            post_v_ctrl = snapshot_control_zone(control_dir, round_num)
                            post_v_guard = evaluate_guard(
                                pre_ws=pre_ws,
                                post_ws=post_v_ws,
                                pre_ctrl=pre_ctrl,
                                post_ctrl=post_v_ctrl,
                                guard_cfg=cfg.get("guard") or {},
                                handoff_rel=handoff_rel,
                                round_num=round_num,
                            )
                            guard_report = post_v_guard
                            write_json_atomic(guard_report_path, guard_report)
                            if not post_v_guard["passed"]:
                                post_verifier_guard_violation = True
                                exec_status = EXEC_STATUS_GUARD_VIOLATION
                            elif verifier_res.get("exit_code") == 0:
                                exec_status = EXEC_STATUS_VERIFIER_PASSED
                            else:
                                exec_status = EXEC_STATUS_VERIFIER_FAILED

        # Step 6: Handle GUARD_VIOLATION quarantine OR Git targeted snapshot + manifest
        quarantined_this_round = False
        if exec_status == EXEC_STATUS_GUARD_VIOLATION:
            quarantined_this_round = True
            state["quarantined"] = True
            state["quarantine_round"] = round_num
            state["quarantine_reason"] = (
                "post_verifier_guard_violation" if post_verifier_guard_violation else "worker_guard_violation"
            )
            if git_enabled:
                wt_root = Path(git_cfg["worktree_root"]).resolve()
                violation_patch_path = round_ctrl_dir / "violation.patch"
                p_vdiff = run_git(wt_root, ["diff", "--binary", "HEAD"], binary_stdout=True)
                with violation_patch_path.open("wb") as vf:
                    vf.write(p_vdiff.stdout if p_vdiff.returncode == 0 else b"")
        elif guard_report is not None and exec_status in (
            EXEC_STATUS_VERIFIER_PASSED,
            EXEC_STATUS_VERIFIER_FAILED,
        ):
            excluded_items: list[dict[str, Any]] = []
            if git_enabled and start_commit:
                snapshot_info = create_targeted_snapshot(
                    cfg=cfg,
                    state=state,
                    guard_report=guard_report,
                    exec_work_dir=work_dir,
                    round_ctrl_dir=round_ctrl_dir,
                    round_num=round_num,
                    start_commit=start_commit,
                    exec_status=exec_status,
                )
                if not snapshot_info.get("ok"):
                    exec_status = EXEC_STATUS_INFRA_ERROR
                    infra_error_code = "GIT_SNAPSHOT_FAILED"
                    infra_error_msg = str(snapshot_info.get("error"))
                else:
                    excluded_items = list(snapshot_info.get("excluded_from_snapshot") or [])
                    state["current_head_commit"] = snapshot_info.get("snapshot_commit")

            manifest = build_outputs_manifest(
                guard_report=guard_report,
                exec_work_dir=work_dir,
                round_num=round_num,
                excluded_from_snapshot=excluded_items,
            )
            write_json_atomic(outputs_manifest_path, manifest)

        # Step 7: Compute error fingerprint & circuit-breaker state
        report_exists = report_md.exists() and report_md.stat().st_size > 0
        error_fp = compute_error_fingerprint(
            exec_status=exec_status,
            guard_report=guard_report,
            verifier_exit=verifier_res.get("exit_code"),
            verifier_log_path=verifier_log,
            infra_error_code=infra_error_code,
            timeout_phase=timeout_phase,
        )

        prev_fp = state.get("last_error_fingerprint")
        prev_consec = int(state.get("consecutive_same_error", 0))
        if exec_status == EXEC_STATUS_VERIFIER_PASSED:
            consec_same = 0
        elif error_fp is not None and error_fp == prev_fp:
            consec_same = prev_consec + 1
        else:
            consec_same = 1

        cb_tripped = consec_same >= 2
        cb_reason = "CONSECUTIVE_SAME_BLOCKING_ERROR" if cb_tripped else None
        max_rounds_reached = round_num >= max_rounds

        compact_violations = [
            {
                "zone": v["zone"],
                "change": v["change"],
                "path": v["path"],
                "rule_level": v["rule_level"],
                "reason": v["reason"],
            }
            for v in (guard_report.get("violations", []) if guard_report else [])
        ]

        paths_dict: dict[str, Any] = {
            "task_md": str(task_md),
            "report_md": str(report_md),
            "worker_log": str(worker_log),
            "codex_last_msg": str(last_msg_path),
            "guard_report": str(guard_report_path),
            "verifier_log": str(verifier_log),
            "result_json": str(result_json_path),
            "outputs_manifest": str(outputs_manifest_path) if outputs_manifest_path.exists() else None,
        }
        if snapshot_info and snapshot_info.get("round_patch"):
            paths_dict["round_patch"] = snapshot_info["round_patch"]
        if violation_patch_path is not None:
            paths_dict["violation_patch"] = str(violation_patch_path)

        result_payload: dict[str, Any] = {
            "ok": exec_status == EXEC_STATUS_VERIFIER_PASSED,
            "version": RUNNER_VERSION,
            "run_id": cfg["run_id"],
            "round": round_num,
            "max_rounds": max_rounds,
            "exec_status": exec_status,
            "worker_exit_code": worker_res.get("exit_code"),
            "worker_duration_sec": worker_res.get("duration_sec"),
            "verifier_exit_code": verifier_res.get("exit_code"),
            "verifier_duration_sec": verifier_res.get("duration_sec"),
            "report_exists": report_exists,
            "guard_passed": guard_report["passed"] if guard_report is not None else None,
            "guard_violation_count": len(compact_violations),
            "guard_violations": compact_violations[:20],
            "quarantined": quarantined_this_round,
            "error_fingerprint": error_fp,
            "consecutive_same_error": consec_same,
            "circuit_breaker_tripped": cb_tripped,
            "circuit_breaker_reason": cb_reason,
            "max_rounds_reached": max_rounds_reached,
            "git": (
                {
                    "enabled": True,
                    "branch": git_cfg.get("branch"),
                    "start_commit": start_commit,
                    "snapshot_commit": snapshot_info.get("snapshot_commit") if snapshot_info else None,
                    "staged_paths": snapshot_info.get("staged_paths") if snapshot_info else [],
                    "excluded_from_snapshot": snapshot_info.get("excluded_from_snapshot") if snapshot_info else [],
                }
                if git_enabled
                else {"enabled": False}
            ),
            "paths": paths_dict,
        }
        if infra_error_code:
            result_payload["error_code"] = infra_error_code
            result_payload["error"] = infra_error_msg
        if timeout_phase:
            result_payload["timeout_phase"] = timeout_phase

        write_json_atomic(result_json_path, result_payload)

        # Update state.json
        state["completed_rounds"] = max(int(state.get("completed_rounds", 0)), round_num)
        state["consecutive_same_error"] = consec_same
        state["last_error_fingerprint"] = error_fp
        state["circuit_breaker_tripped"] = cb_tripped
        state["circuit_breaker_reason"] = cb_reason
        state["updated_at"] = utc_now_iso()

        round_record = {
            "round": round_num,
            "timestamp": utc_now_iso(),
            "exec_status": exec_status,
            "worker_exit_code": worker_res.get("exit_code"),
            "verifier_exit_code": verifier_res.get("exit_code"),
            "report_exists": report_exists,
            "guard_passed": guard_report["passed"] if guard_report is not None else None,
            "quarantined": quarantined_this_round,
            "error_fingerprint": error_fp,
            "start_commit": start_commit,
            "snapshot_commit": snapshot_info.get("snapshot_commit") if snapshot_info else None,
            "round_patch": snapshot_info.get("round_patch") if snapshot_info else None,
            "result_json": str(result_json_path),
        }
        state.setdefault("rounds", []).append(round_record)
        write_json_atomic(state_path, state)

        exit_code = 0 if exec_status == EXEC_STATUS_VERIFIER_PASSED else 1
        return emit_json(result_payload, exit_code=exit_code)
    finally:
        release_lock(lock_path)


# ----------------------------- CLI Entrypoint ------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loop_runner.py",
        description="Agent Loop Orchestrator V2.1-Git deterministic single-round runner.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize a dual-zone run (with optional Git worktree isolation).")
    p_init.add_argument("--run-id", required=True, help="Unique run identifier.")
    p_init.add_argument("--work-dir", required=True, help="Workspace root directory (or Git repo path).")
    p_init.add_argument("--control-dir", help="Trusted control zone (MUST be outside work_dir and TEMP).")
    p_init.add_argument("--git-mode", choices=("auto", "on", "off"), default="auto", help="Git worktree mode (default: auto).")
    p_init.add_argument("--worktree-dir", help="Optional custom directory for isolated Git worktree.")
    p_init.add_argument("--branch", help="Optional experiment branch name (default: agent-loop/<run-id>).")
    p_init.add_argument("--large-file-mb", type=int, default=DEFAULT_LARGE_FILE_MB, help="Large file detection/exclusion threshold in MB.")
    p_init.add_argument("--snapshot-exclude", action="append", default=[], help="Extra glob patterns excluded from Git snapshots.")
    p_init.add_argument("--config", help="Optional JSON config file to copy/normalize.")
    p_init.add_argument("--handoff-rel", default=DEFAULT_HANDOFF_REL, help="Minimal handoff dir inside work_dir.")
    p_init.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    p_init.add_argument("--worker-timeout", type=int, default=DEFAULT_WORKER_TIMEOUT_SEC)
    p_init.add_argument("--verifier-timeout", type=int, default=DEFAULT_VERIFIER_TIMEOUT_SEC)
    p_init.add_argument("--verifier-arg", action="append", default=[], help="Single verifier argv element (repeatable; PowerShell 5.1 friendly).")
    p_init.add_argument("--verifier-argv-json", help="JSON array for independent verifier command.")
    p_init.add_argument("--worker-arg", action="append", default=[], help="Optional custom worker argv element (repeatable).")
    p_init.add_argument("--worker-argv-json", help="Optional JSON array for custom worker command.")
    p_init.add_argument("--protected", action="append", default=[], help="Protected glob pattern (repeatable).")
    p_init.add_argument("--allow-modify", action="append", default=[], help="Allow-modify glob pattern (repeatable).")
    p_init.add_argument("--allow-outputs", action="append", default=[], help="Allow-outputs glob pattern (repeatable).")
    p_init.add_argument("--ignore-noise", action="append", default=None, help="Ignore-noise glob pattern (repeatable).")
    p_init.add_argument("--force", action="store_true", help="Reset state.json if already initialized.")
    p_init.set_defaults(func=cmd_init)

    # run-round
    p_run = sub.add_parser("run-round", help="Execute one deterministic Worker + Guard + Verifier round.")
    p_run.add_argument("--control-dir", required=True, help="Trusted control zone directory.")
    p_run.add_argument("--round", type=int, default=None, help="Explicit round number (defaults to next round).")
    p_run.add_argument("--task-file", help="Optional path to task.md to stage into workspace handoff dir.")
    p_run.add_argument("--worker-timeout", type=int, default=None, help="Override worker timeout (seconds).")
    p_run.add_argument("--verifier-timeout", type=int, default=None, help="Override verifier timeout (seconds).")
    p_run.add_argument("--allow-exceed-max", action="store_true", help="Explicitly allow exceeding max_rounds.")
    p_run.add_argument("--override-breaker", action="store_true", help="Explicitly override tripped circuit breaker.")
    p_run.set_defaults(func=cmd_run_round)

    # record-verdict
    p_ver = sub.add_parser("record-verdict", help="Record Orchestrator semantic verdict into state.json & verdict.md.")
    p_ver.add_argument("--control-dir", required=True)
    p_ver.add_argument("--round", type=int, required=True)
    p_ver.add_argument("--verdict", required=True, choices=VALID_VERDICTS)
    p_ver.add_argument("--reason", required=True)
    p_ver.set_defaults(func=cmd_record_verdict)

    # rollback
    p_rb = sub.add_parser("rollback", help="Explicitly rollback isolated Git worktree to baseline or round_<N>.")
    p_rb.add_argument("--control-dir", required=True)
    p_rb.add_argument("--to", required=True, help="Target snapshot: 'baseline' or 'round_<N>'.")
    p_rb.add_argument("--allow-quarantined", action="store_true", help="Explicitly authorize rollback from quarantined state after audit.")
    p_rb.set_defaults(func=cmd_rollback)

    # status
    p_st = sub.add_parser("status", help="Inspect current run state, Git info, and lockfile status.")
    p_st.add_argument("--control-dir", required=True)
    p_st.set_defaults(func=cmd_status)

    # cleanup
    p_cl = sub.add_parser("cleanup", help="Clear active/orphaned lock PIDs and optionally remove isolated worktree.")
    p_cl.add_argument("--control-dir", required=True)
    p_cl.add_argument("--remove-worktree", action="store_true", help="Explicitly remove ONLY this run's isolated Git worktree.")
    p_cl.add_argument("--force-dirty", action="store_true", help="Explicitly allow removing a dirty worktree.")
    p_cl.add_argument("--allow-quarantined", action="store_true", help="Explicitly authorize removing a quarantined worktree after audit.")
    p_cl.add_argument("--delete-branch", action="store_true", help="Explicitly delete this run's experiment branch (requires worktree removed).")
    p_cl.set_defaults(func=cmd_cleanup)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
