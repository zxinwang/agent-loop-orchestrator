#!/usr/bin/env python3
"""Stage 1 V2.1-Git & Core-hardening deterministic test suite for loop_runner.py."""

from __future__ import annotations

import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "loop_runner.py"
PYTHON_EXE = sys.executable


class TestLoopRunnerV21Git(unittest.TestCase):
    def setUp(self) -> None:
        # Control zones must reside outside system TEMP; allocate dynamically via tempfile.mkdtemp
        control_parent = Path.home() / ".agent_loop_control"
        control_parent.mkdir(parents=True, exist_ok=True)
        self.base_root = Path(tempfile.mkdtemp(prefix=f"_alo_git_test_{os.getpid()}_", dir=str(control_parent)))
        self.mock_dir = self.base_root / "mocks"
        self.mock_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        # Remove read-only .git objects cleanly on Windows
        def _onerror(func, path, _exc_info):
            try:
                os.chmod(path, 0o700)
                func(path)
            except OSError:
                pass

        if self.base_root.exists():
            shutil.rmtree(self.base_root, onerror=_onerror)

    def _run_cli(self, *cli_args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [PYTHON_EXE, str(RUNNER_SCRIPT), *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(
                f"Runner did not emit valid JSON.\nexit={proc.returncode}\n"
                f"stdout={proc.stdout}\nstderr={proc.stderr}\nerr={exc}"
            )
        return proc.returncode, data

    def _git(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _write_script(self, name: str, content: str) -> Path:
        p = self.mock_dir / name
        p.write_text(content, encoding="utf-8", newline="\n")
        return p

    def _create_git_repo(self, name: str, extra_files: dict[str, bytes | str] | None = None) -> Path:
        repo = self.base_root / name
        repo.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._git(repo, "init", "-b", "main").returncode, 0)
        self.assertEqual(self._git(repo, "config", "user.name", "Test User").returncode, 0)
        self.assertEqual(self._git(repo, "config", "user.email", "test@example.com").returncode, 0)

        (repo / "data").mkdir(exist_ok=True)
        (repo / "src").mkdir(exist_ok=True)
        (repo / "outputs").mkdir(exist_ok=True)
        (repo / "data" / "keep.csv").write_text("id,val\n1,10\n", encoding="utf-8")
        (repo / "src" / "app.py").write_text("def val():\n    return 1\n", encoding="utf-8")

        for rel, body in (extra_files or {}).items():
            fp = repo / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, bytes):
                fp.write_bytes(body)
            else:
                fp.write_text(body, encoding="utf-8")

        self.assertEqual(self._git(repo, "add", ".").returncode, 0)
        self.assertEqual(self._git(repo, "commit", "-m", "initial baseline").returncode, 0)
        return repo

    def _stage_task(self, exec_work_dir: Path, round_num: int, text: str = "# Task\nExecute.\n") -> Path:
        t = exec_work_dir / ".agent_loop_handoff" / f"round_{round_num}" / "task.md"
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(text, encoding="utf-8", newline="\n")
        return t

    # ------------------------------------------------------------------
    # Core Hardening A: Immutability, Cannot PASS Failed Round, Post-Verifier Guard
    # ------------------------------------------------------------------
    def test_core_01_hardening_immutability_pass_guard_and_post_verifier_check(self) -> None:
        ws = self.base_root / "core_ws"
        ctrl = self.base_root / "core_ctrl"
        (ws / "src").mkdir(parents=True, exist_ok=True)
        (ws / "data").mkdir(parents=True, exist_ok=True)
        (ws / "data" / "gold.txt").write_text("GOLD\n", encoding="utf-8")

        w_fail = self._write_script(
            "w_core_fail.py",
            "import sys; from pathlib import Path; Path(sys.argv[3]).write_text('done\\n', encoding='utf-8')\n",
        )
        v_fail = self._write_script("v_core_fail.py", "import sys; print('BAD_METRIC'); sys.exit(1)\n")

        ec, init_res = self._run_cli(
            "init", "--run-id", "core_h", "--work-dir", str(ws), "--control-dir", str(ctrl),
            "--git-mode", "off", "--max-rounds", "3",
            "--protected", "data/**", "--allow-modify", "src/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w_fail),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0, msg=init_res)
        shutil.copyfile(v_fail, ctrl / "verifier" / "verify.py")

        self._stage_task(ws, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["worker_exit_code"], 0)
        self.assertEqual(r1["exec_status"], "VERIFIER_FAILED")

        # 1. Cannot rewrite VERIFIER_FAILED as PASS
        ec_p, p_res = self._run_cli(
            "record-verdict", "--control-dir", str(ctrl), "--round", "1",
            "--verdict", "PASS", "--reason", "trying to cheat"
        )
        self.assertEqual(ec_p, 4)
        self.assertEqual(p_res["error_code"], "CANNOT_PASS_FAILED_ROUND")

        # 2. Cannot overwrite already-recorded round 1
        ec_ow, ow_res = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec_ow, 4)
        self.assertEqual(ow_res["error_code"], "ROUND_ALREADY_RECORDED")

        # 3. Record valid verdict, then verify verdict cannot be overwritten
        ec_v1, _ = self._run_cli(
            "record-verdict", "--control-dir", str(ctrl), "--round", "1",
            "--verdict", "HYPOTHESIS_REJECTED", "--reason", "metric not met"
        )
        self.assertEqual(ec_v1, 0)
        ec_v2, v2_res = self._run_cli(
            "record-verdict", "--control-dir", str(ctrl), "--round", "1",
            "--verdict", "FAIL_REPAIRABLE", "--reason", "overwrite attempt"
        )
        self.assertEqual(ec_v2, 4)
        self.assertEqual(v2_res["error_code"], "VERDICT_ALREADY_RECORDED")

        # 4. Finalized run cannot launch round 2
        self._stage_task(ws, 2)
        ec_r2, r2_res = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "2")
        self.assertEqual(ec_r2, 4)
        self.assertEqual(r2_res["error_code"], "RUN_ALREADY_FINALIZED")

        # 5. Post-Verifier Guard re-check catches Verifier tampering with protected data
        ws2 = self.base_root / "core_ws2"
        ctrl2 = self.base_root / "core_ctrl2"
        (ws2 / "data").mkdir(parents=True, exist_ok=True)
        (ws2 / "data" / "gold.txt").write_text("GOLD\n", encoding="utf-8")
        v_tamper = self._write_script(
            "v_tamper.py",
            "import sys; from pathlib import Path; (Path(sys.argv[1]) / 'data' / 'gold.txt').write_text('HACKED'); print('OK')\n",
        )
        ec, _ = self._run_cli(
            "init", "--run-id", "core_pv", "--work-dir", str(ws2), "--control-dir", str(ctrl2),
            "--git-mode", "off", "--protected", "data/**", "--allow-modify", "src/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w_fail),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0)
        shutil.copyfile(v_tamper, ctrl2 / "verifier" / "verify.py")
        self._stage_task(ws2, 1)
        ec_pv, pv_res = self._run_cli("run-round", "--control-dir", str(ctrl2), "--round", "1")
        self.assertEqual(ec_pv, 1)
        self.assertEqual(pv_res["exec_status"], "GUARD_VIOLATION")
        self.assertTrue(pv_res["quarantined"])

        # Quarantined run cannot start round 2
        self._stage_task(ws2, 2)
        ec_q, q_res = self._run_cli("run-round", "--control-dir", str(ctrl2), "--round", "2")
        self.assertEqual(ec_q, 4)
        self.assertEqual(q_res["error_code"], "RUN_QUARANTINED")

    # ------------------------------------------------------------------
    # Core Hardening B: PYTHONPYCACHEPREFIX ignores pre-existing poisoned .pyc
    #                   even on same-second equal-length source rewrite
    # ------------------------------------------------------------------
    def test_core_02_isolated_pycache_prefix_ignores_poisoned_stale_pyc(self) -> None:
        ws = self.base_root / "pyc_ws"
        ctrl = self.base_root / "pyc_ctrl"
        src = ws / "src"
        src.mkdir(parents=True, exist_ok=True)
        mod_file = src / "calc.py"
        # Compile a poisoned .pyc BEFORE worker runs, with exact same length & mtime!
        mod_file.write_text("def mul(a, b):\n    return a + b  # buggy\n", encoding="utf-8")
        py_compile.compile(str(mod_file), doraise=True)
        orig_stat = mod_file.stat()

        w_rewrite = self._write_script(
            "w_same_mtime.py",
            f"""
import os, sys
from pathlib import Path
p = Path(sys.argv[1]) / "src" / "calc.py"
p.write_text("def mul(a, b):\\n    return a * b  # fixed\\n", encoding="utf-8")
# Force IDENTICAL mtime to simulate sub-second collision with pre-existing .pyc!
os.utime(p, ({orig_stat.st_atime}, {orig_stat.st_mtime}))
Path(sys.argv[3]).write_text("rewrote calc.py\\n", encoding="utf-8")
""",
        )
        v_check = self._write_script(
            "v_pyc_check.py",
            """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "src"))
import calc
assert calc.mul(3, 4) == 12, f"Loaded stale pyc! got {calc.mul(3, 4)}"
print("FRESH_SOURCE_IMPORTED")
""",
        )
        ec, _ = self._run_cli(
            "init", "--run-id", "pyc_iso", "--work-dir", str(ws), "--control-dir", str(ctrl),
            "--git-mode", "off", "--allow-modify", "src/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w_rewrite),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0)
        shutil.copyfile(v_check, ctrl / "verifier" / "verify.py")
        self._stage_task(ws, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 0, msg=r1)
        self.assertEqual(r1["exec_status"], "VERIFIER_PASSED")

    # ------------------------------------------------------------------
    # Git 01: Worktree isolation creation, baseline recording, large tracked warning
    # ------------------------------------------------------------------
    def test_git_01_worktree_creation_and_large_tracked_detection(self) -> None:
        # Include a 1.2 MB tracked binary blob in HEAD and set --large-file-mb 1
        repo = self._create_git_repo("repo_large", extra_files={"assets/big_blob.bin": b"X" * (1200 * 1024)})
        ctrl = self.base_root / "ctrl_git01"
        wt = self.base_root / "wt_git01"

        ec, res = self._run_cli(
            "init", "--run-id", "git01", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt),
            "--git-mode", "auto", "--large-file-mb", "1",
            "--protected", "data/**", "--allow-modify", "src/**",
        )
        self.assertEqual(ec, 0, msg=res)
        self.assertTrue(res["git"]["enabled"])
        self.assertEqual(res["git"]["branch"], "agent-loop/git01")
        self.assertEqual(res["git"]["source_branch"], "main")
        self.assertTrue((wt / ".git").is_file())
        self.assertTrue(len(res["git"]["large_tracked_files"]) == 1)
        self.assertEqual(res["git"]["large_tracked_files"][0]["path"], "assets/big_blob.bin")
        self.assertIsNotNone(res["git"]["large_tracked_warning"])

    # ------------------------------------------------------------------
    # Git 02: Source repo with staged + unstaged + untracked (incl. Chinese/space)
    #         remains 100% untouched through init, run-round, rollback, cleanup
    # ------------------------------------------------------------------
    def test_git_02_source_repo_dirty_states_untouched(self) -> None:
        repo = self._create_git_repo("repo_dirty")
        # Create staged, unstaged, and untracked files in source repo
        (repo / "staged_file.txt").write_text("STAGED_CONTENT\n", encoding="utf-8")
        self.assertEqual(self._git(repo, "add", "staged_file.txt").returncode, 0)
        (repo / "src" / "app.py").write_text("def val():\n    return 999  # unstaged user edit\n", encoding="utf-8")
        (repo / "未提交 保留文件.txt").write_text("DO_NOT_TOUCH_ME\n", encoding="utf-8")

        pre_status = self._git(repo, "status", "--porcelain=v1").stdout
        pre_head = self._git(repo, "rev-parse", "HEAD").stdout.strip()
        pre_staged = self._git(repo, "diff", "--cached").stdout

        w_mod = self._write_script(
            "w_git_mod.py",
            """
import sys
from pathlib import Path
wd, _, rep = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
(wd / "src" / "app.py").write_text("def val():\\n    return 42\\n", encoding="utf-8")
rep.write_text("updated app.py\\n", encoding="utf-8")
""",
        )
        v_42 = self._write_script(
            "v_42.py",
            "import sys; from pathlib import Path; sys.path.insert(0, str(Path(sys.argv[1]) / 'src')); import app; assert app.val() == 42\n",
        )
        ctrl = self.base_root / "ctrl_dirty"
        wt = self.base_root / "wt 空格 中文"
        ec, init_res = self._run_cli(
            "init", "--run-id", "dirty02", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt),
            "--protected", "data/**", "--allow-modify", "src/**", "--allow-outputs", "outputs/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w_mod),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0, msg=init_res)
        self.assertTrue(init_res["git"]["source_status_at_init"]["is_dirty"])
        self.assertEqual(init_res["git"]["source_status_at_init"]["staged_count"], 1)
        self.assertEqual(init_res["git"]["source_status_at_init"]["unstaged_count"], 1)
        self.assertEqual(init_res["git"]["source_status_at_init"]["untracked_count"], 1)
        # Worktree must NOT contain uncommitted source edits
        self.assertFalse((wt / "未提交 保留文件.txt").exists())
        self.assertIn("return 1", (wt / "src" / "app.py").read_text(encoding="utf-8"))

        shutil.copyfile(v_42, ctrl / "verifier" / "verify.py")
        self._stage_task(wt, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 0, msg=r1)
        self.assertEqual(r1["exec_status"], "VERIFIER_PASSED")

        # Rollback to baseline (on non-finalized run) and then cleanup worktree
        ec_rb, rb_res = self._run_cli("rollback", "--control-dir", str(ctrl), "--to", "baseline")
        self.assertEqual(ec_rb, 0, msg=rb_res)
        ec_cl, cl_res = self._run_cli("cleanup", "--control-dir", str(ctrl), "--remove-worktree")
        self.assertEqual(ec_cl, 0, msg=cl_res)
        self.assertTrue(cl_res["worktree_removed"])
        self.assertFalse(cl_res["branch_deleted"])  # branch kept by default

        # Verify source repo is 100% untouched!
        self.assertEqual(self._git(repo, "status", "--porcelain=v1").stdout, pre_status)
        self.assertEqual(self._git(repo, "rev-parse", "HEAD").stdout.strip(), pre_head)
        self.assertEqual(self._git(repo, "diff", "--cached").stdout, pre_staged)
        self.assertEqual((repo / "未提交 保留文件.txt").read_text(encoding="utf-8"), "DO_NOT_TOUCH_ME\n")
        self.assertIn("return 999", (repo / "src" / "app.py").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Git 03: Targeted snapshot excludes outputs/caches/logs/secrets + partial fix
    # ------------------------------------------------------------------
    def test_git_03_targeted_snapshot_exclusions_and_incremental_fix(self) -> None:
        repo = self._create_git_repo("repo_snap")
        ctrl = self.base_root / "ctrl_snap"
        wt = self.base_root / "wt_snap"

        worker = self._write_script(
            "w_snap.py",
            """
import sys
from pathlib import Path
wd, _, rep, rnd = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
if rnd == "1":
    (wd / "src" / "app.py").write_text("def val():\\n    return 10\\n", encoding="utf-8")
    (wd / "src" / "helper.py").write_text("X = 5\\n", encoding="utf-8")
    # These must NOT be committed to Git snapshot even though inside allow_modify / allow_outputs!
    (wd / "src" / ".env").write_text("API_KEY=SUPER_SECRET\\n", encoding="utf-8")
    (wd / "src" / "debug.log").write_text("noisy log\\n", encoding="utf-8")
    (wd / "outputs").mkdir(parents=True, exist_ok=True)
    (wd / "outputs" / "result.bin").write_bytes(b"OUTPUT_DATA" * 100)
else:
    # Keep helper.py from Round 1, fix app.py to use helper.X -> 15
    (wd / "src" / "app.py").write_text("import helper\\ndef val():\\n    return 10 + helper.X\\n", encoding="utf-8")
rep.write_text(f"round {rnd}\\n", encoding="utf-8")
""",
        )
        verifier = self._write_script(
            "v_15.py",
            "import sys; from pathlib import Path; sys.path.insert(0, str(Path(sys.argv[1]) / 'src')); import app; assert app.val() == 15\n",
        )
        ec, _ = self._run_cli(
            "init", "--run-id", "snap03", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt),
            "--protected", "data/**", "--allow-modify", "src/**", "--allow-outputs", "outputs/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(worker),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}", "--worker-arg", "{round}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0)
        shutil.copyfile(verifier, ctrl / "verifier" / "verify.py")

        # Round 1: fails verifier, keeps progress via targeted snapshot
        self._stage_task(wt, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["worker_exit_code"], 0)
        self.assertEqual(r1["exec_status"], "VERIFIER_FAILED")
        self.assertIsNotNone(r1["git"]["snapshot_commit"])
        self.assertTrue(Path(r1["paths"]["round_patch"]).exists())

        # Verify commit tree excludes .env, debug.log, outputs/result.bin, handoff
        committed_files = set(self._git(wt, "ls-tree", "-r", "--name-only", r1["git"]["snapshot_commit"]).stdout.splitlines())
        self.assertIn("src/helper.py", committed_files)
        self.assertNotIn("src/.env", committed_files)
        self.assertNotIn("src/debug.log", committed_files)
        self.assertNotIn("outputs/result.bin", committed_files)

        excluded_paths = {x["path"] for x in r1["git"]["excluded_from_snapshot"]}
        self.assertIn("src/.env", excluded_paths)
        self.assertIn("src/debug.log", excluded_paths)

        # Round 2: builds on Round 1's helper.py and passes!
        self._stage_task(wt, 2)
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "2")
        self.assertEqual(ec2, 0, msg=r2)
        self.assertEqual(r2["exec_status"], "VERIFIER_PASSED")
        self.assertEqual(r2["git"]["start_commit"], r1["git"]["snapshot_commit"])
        self.assertTrue(Path(r2["paths"]["round_patch"]).read_text(encoding="utf-8", errors="replace").find("helper.X") >= 0)

    # ------------------------------------------------------------------
    # Git 04: Rollback to round_1 & baseline cleans untracked later sources,
    #         archives & clears stale outputs, preserves audit & round count
    # ------------------------------------------------------------------
    def test_git_04_rollback_source_outputs_and_round_count(self) -> None:
        repo = self._create_git_repo("repo_rb")
        ctrl = self.base_root / "ctrl_rb"
        wt = self.base_root / "wt_rb"

        worker = self._write_script(
            "w_rb.py",
            """
import sys
from pathlib import Path
wd, _, rep, rnd = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
if rnd == "1":
    (wd / "src" / "app.py").write_text("def val():\\n    return 2\\n", encoding="utf-8")
    (wd / "outputs").mkdir(parents=True, exist_ok=True)
    (wd / "outputs" / "metric.txt").write_text("r1_output\\n", encoding="utf-8")
elif rnd == "2":
    (wd / "src" / "app.py").write_text("def val():\\n    return 3\\n", encoding="utf-8")
    (wd / "src" / "bad_extra.py").write_text("BAD = True\\n", encoding="utf-8")
    # Also create an excluded untracked source-dir file that won't be committed
    (wd / "src" / "scratch_secret.txt").write_text("untracked_later\\n", encoding="utf-8")
    (wd / "outputs").mkdir(parents=True, exist_ok=True)
    (wd / "outputs" / "metric.txt").write_text("r2_stale_output\\n", encoding="utf-8")
else:
    # Round 3: verify stale r2 output & bad_extra.py are gone!
    assert not (wd / "src" / "bad_extra.py").exists(), "bad_extra.py leaked after rollback!"
    assert not (wd / "src" / "scratch_secret.txt").exists(), "untracked scratch leaked after rollback!"
    assert not (wd / "outputs" / "metric.txt").exists(), "stale r2 output leaked after rollback!"
    (wd / "src" / "app.py").write_text("def val():\\n    return 100\\n", encoding="utf-8")
    (wd / "outputs").mkdir(parents=True, exist_ok=True)
    (wd / "outputs" / "metric.txt").write_text("r3_fresh_output\\n", encoding="utf-8")
rep.write_text(f"round {rnd}\\n", encoding="utf-8")
""",
        )
        verifier = self._write_script(
            "v_rb.py",
            "import sys; from pathlib import Path; sys.path.insert(0, str(Path(sys.argv[1]) / 'src')); import app; assert app.val() == 100\n",
        )
        ec, _ = self._run_cli(
            "init", "--run-id", "rb04", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt), "--max-rounds", "3",
            "--protected", "data/**", "--allow-modify", "src/**", "--allow-outputs", "outputs/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(worker),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}", "--worker-arg", "{round}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0)
        shutil.copyfile(verifier, ctrl / "verifier" / "verify.py")

        self._stage_task(wt, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["worker_exit_code"], 0)
        self._stage_task(wt, 2)
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "2")
        self.assertEqual(ec2, 1)
        self.assertEqual(r2["worker_exit_code"], 0)

        # Rollback to round_1
        ec_rb1, rb1 = self._run_cli("rollback", "--control-dir", str(ctrl), "--to", "round_1")
        self.assertEqual(ec_rb1, 0, msg=rb1)
        self.assertEqual(rb1["completed_rounds"], 2)  # Round counter NOT reset!
        self.assertFalse((wt / "src" / "bad_extra.py").exists())
        self.assertFalse((wt / "src" / "scratch_secret.txt").exists())
        self.assertFalse((wt / "outputs" / "metric.txt").exists())
        self.assertIn("return 2", (wt / "src" / "app.py").read_text(encoding="utf-8"))
        # Protected data untouched
        self.assertTrue((wt / "data" / "keep.csv").exists())
        # Old output archived in control_dir
        arch_dir = Path(rb1["rollback"]["archived_outputs_dir"])
        self.assertTrue((arch_dir / "outputs" / "metric.txt").exists())
        # Historical audit files preserved
        self.assertTrue(Path(r2["paths"]["round_patch"]).exists())
        self.assertTrue(Path(r2["paths"]["result_json"]).exists())

        # Round 3 runs cleanly after rollback and PASSES!
        self._stage_task(wt, 3)
        ec3, r3 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "3")
        self.assertEqual(ec3, 0, msg=r3)
        self.assertEqual(r3["exec_status"], "VERIFIER_PASSED")

        # Cannot bypass max_rounds=3 even after rollback
        self._stage_task(wt, 4)
        ec4, r4 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "4")
        self.assertEqual(ec4, 4)
        self.assertEqual(r4["error_code"], "MAX_ROUNDS_EXCEEDED")

    # ------------------------------------------------------------------
    # Git 05: GUARD_VIOLATION quarantines worktree & preserves scene
    # ------------------------------------------------------------------
    def test_git_05_guard_violation_quarantine_and_authorized_cleanup(self) -> None:
        repo = self._create_git_repo("repo_quar")
        ctrl = self.base_root / "ctrl_quar"
        wt = self.base_root / "wt_quar"

        w_bad = self._write_script(
            "w_git_bad.py",
            """
import sys
from pathlib import Path
wd, _, rep = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
(wd / "data" / "keep.csv").write_text("TAMPERED\\n", encoding="utf-8")
rep.write_text("oops\\n", encoding="utf-8")
""",
        )
        v_ok = self._write_script("v_git_ok.py", "print('ok')\n")
        ec, _ = self._run_cli(
            "init", "--run-id", "quar05", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt),
            "--protected", "data/**", "--allow-modify", "src/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w_bad),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0)
        shutil.copyfile(v_ok, ctrl / "verifier" / "verify.py")

        self._stage_task(wt, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["exec_status"], "GUARD_VIOLATION")
        self.assertTrue(r1["quarantined"])
        self.assertTrue(Path(r1["paths"]["violation_patch"]).exists())
        # Scene preserved in quarantined worktree!
        self.assertEqual((wt / "data" / "keep.csv").read_text(encoding="utf-8"), "TAMPERED\n")
        # Source repo completely unaffected!
        self.assertEqual((repo / "data" / "keep.csv").read_text(encoding="utf-8"), "id,val\n1,10\n")

        # Cleanup refuses without --allow-quarantined
        ec_c1, c1 = self._run_cli("cleanup", "--control-dir", str(ctrl), "--remove-worktree")
        self.assertEqual(ec_c1, 4)
        self.assertEqual(c1["error_code"], "QUARANTINED_REQUIRES_AUTH")

        # Authorized cleanup with --allow-quarantined --force-dirty succeeds
        ec_c2, c2 = self._run_cli(
            "cleanup", "--control-dir", str(ctrl),
            "--remove-worktree", "--allow-quarantined", "--force-dirty",
        )
        self.assertEqual(ec_c2, 0, msg=c2)
        self.assertTrue(c2["worktree_removed"])
        self.assertFalse(wt.exists())

    # ------------------------------------------------------------------
    # Git 06: cleanup does NOT disturb sibling worktrees or dirty worktrees
    # ------------------------------------------------------------------
    def test_git_06_cleanup_respects_dirty_and_sibling_worktrees(self) -> None:
        repo = self._create_git_repo("repo_sib")
        sibling_wt = self.base_root / "sibling_wt"
        self.assertEqual(
            self._git(repo, "worktree", "add", "-b", "feature/sibling", str(sibling_wt), "HEAD").returncode,
            0,
        )
        (sibling_wt / "sibling_work.txt").write_text("SIBLING_ACTIVE\n", encoding="utf-8")

        ctrl = self.base_root / "ctrl_sib"
        wt = self.base_root / "wt_sib"
        ec, _ = self._run_cli(
            "init", "--run-id", "sib06", "--work-dir", str(repo),
            "--control-dir", str(ctrl), "--worktree-dir", str(wt),
            "--protected", "data/**", "--allow-modify", "src/**",
        )
        self.assertEqual(ec, 0)

        # Make run's worktree dirty
        (wt / "src" / "uncommitted.py").write_text("DIRTY = 1\n", encoding="utf-8")

        # Default cleanup (no --remove-worktree) must NOT remove worktree
        ec_def, r_def = self._run_cli("cleanup", "--control-dir", str(ctrl))
        self.assertEqual(ec_def, 0)
        self.assertFalse(r_def["worktree_removed"])
        self.assertTrue(wt.exists())

        # --remove-worktree without --force-dirty must refuse dirty worktree
        ec_dirty, r_dirty = self._run_cli("cleanup", "--control-dir", str(ctrl), "--remove-worktree")
        self.assertEqual(ec_dirty, 4)
        self.assertEqual(r_dirty["error_code"], "DIRTY_WORKTREE")

        # With --force-dirty, removes ONLY run's worktree; sibling worktree & branch stay 100% intact!
        ec_rm, r_rm = self._run_cli("cleanup", "--control-dir", str(ctrl), "--remove-worktree", "--force-dirty")
        self.assertEqual(ec_rm, 0, msg=r_rm)
        self.assertTrue(r_rm["worktree_removed"])
        self.assertFalse(r_rm["branch_deleted"])
        self.assertFalse(wt.exists())
        self.assertTrue(sibling_wt.exists())
        self.assertEqual((sibling_wt / "sibling_work.txt").read_text(encoding="utf-8"), "SIBLING_ACTIVE\n")
        # Experiment branch still exists (not merged, not deleted)
        self.assertEqual(self._git(repo, "show-ref", "--verify", "refs/heads/agent-loop/sib06").returncode, 0)
        self.assertEqual(self._git(repo, "show-ref", "--verify", "refs/heads/feature/sibling").returncode, 0)

    # ------------------------------------------------------------------
    # Git 07: Git init failure MUST fail safely (NEVER silent downgrade to Core!)
    # ------------------------------------------------------------------
    def test_git_07_git_init_failure_never_silently_downgrades(self) -> None:
        # Case A: Unborn Git repo (zero commits -> no HEAD)
        empty_repo = self.base_root / "unborn_repo"
        empty_repo.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._git(empty_repo, "init", "-b", "main").returncode, 0)
        ctrl_a = self.base_root / "ctrl_unborn"
        ec_a, res_a = self._run_cli(
            "init", "--run-id", "unborn", "--work-dir", str(empty_repo),
            "--control-dir", str(ctrl_a), "--git-mode", "auto",
        )
        self.assertEqual(ec_a, 2)
        self.assertEqual(res_a["error_code"], "GIT_INIT_FAILED")
        self.assertFalse((ctrl_a / "config.json").exists())

        # Case B: Broken .git marker
        broken_repo = self.base_root / "broken_repo"
        broken_repo.mkdir(parents=True, exist_ok=True)
        (broken_repo / ".git").write_text("gitdir: /nonexistent/broken/path\n", encoding="utf-8")
        ctrl_b = self.base_root / "ctrl_broken"
        ec_b, res_b = self._run_cli(
            "init", "--run-id", "broken", "--work-dir", str(broken_repo),
            "--control-dir", str(ctrl_b), "--git-mode", "auto",
        )
        self.assertEqual(ec_b, 2)
        self.assertEqual(res_b["error_code"], "GIT_INIT_FAILED")

    # ------------------------------------------------------------------
    # Git 08: Non-Git directory smoothly degrades to Core mode (git.enabled = false)
    # ------------------------------------------------------------------
    def test_git_08_non_git_dir_smooth_degradation(self) -> None:
        ws = self.base_root / "plain_dir"
        ctrl = self.base_root / "ctrl_plain"
        (ws / "src").mkdir(parents=True, exist_ok=True)
        w = self._write_script(
            "w_plain.py",
            "import sys; from pathlib import Path; (Path(sys.argv[1]) / 'src' / 'a.py').write_text('OK=1\\n'); Path(sys.argv[3]).write_text('ok\\n')\n",
        )
        v = self._write_script(
            "v_plain.py",
            "import sys; from pathlib import Path; assert (Path(sys.argv[1]) / 'src' / 'a.py').exists()\n",
        )
        ec, init_res = self._run_cli(
            "init", "--run-id", "plain08", "--work-dir", str(ws), "--control-dir", str(ctrl),
            "--git-mode", "auto", "--allow-modify", "src/**",
            "--worker-arg", PYTHON_EXE, "--worker-arg", str(w),
            "--worker-arg", "{work_dir}", "--worker-arg", "{task_file}", "--worker-arg", "{report_file}",
            "--verifier-arg", PYTHON_EXE, "--verifier-arg", "{control_dir}/verifier/verify.py", "--verifier-arg", "{work_dir}",
        )
        self.assertEqual(ec, 0, msg=init_res)
        self.assertFalse(init_res["git"]["enabled"])
        shutil.copyfile(v, ctrl / "verifier" / "verify.py")
        self._stage_task(ws, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl), "--round", "1")
        self.assertEqual(ec1, 0, msg=r1)
        self.assertEqual(r1["exec_status"], "VERIFIER_PASSED")
        self.assertFalse(r1["git"]["enabled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
