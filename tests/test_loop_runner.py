#!/usr/bin/env python3
"""Stage 1 deterministic Mock Worker automation test suite for loop_runner.py (V2.0-Core)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

RUNNER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "loop_runner.py"
PYTHON_EXE = sys.executable

# Import helper functions for direct PID/handle checks
sys.path.insert(0, str(RUNNER_SCRIPT.parent))
import loop_runner  # noqa: E402


class TestLoopRunnerV2Core(unittest.TestCase):
    def setUp(self) -> None:
        # Control zones must reside outside system TEMP; allocate dynamically via tempfile.mkdtemp
        control_parent = Path.home() / ".agent_loop_control"
        control_parent.mkdir(parents=True, exist_ok=True)
        self.base_root = Path(tempfile.mkdtemp(prefix=f"_alo_core_test_{os.getpid()}_", dir=str(control_parent)))
        self.mock_scripts_dir = self.base_root / "mock_scripts"
        self.mock_scripts_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        # Immediately removing the entire directory tree also validates Windows file-handle release!
        if self.base_root.exists():
            shutil.rmtree(self.base_root)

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

    def _write_script(self, name: str, content: str) -> Path:
        p = self.mock_scripts_dir / name
        p.write_text(content, encoding="utf-8", newline="\n")
        return p

    def _setup_run(
        self,
        name: str,
        worker_script: Path,
        verifier_script: Path,
        *,
        work_subdir: str | None = None,
        control_subdir: str | None = None,
        max_rounds: int = 3,
        worker_timeout: int = 30,
        verifier_timeout: int = 30,
        protected: list[str] | None = None,
        allow_modify: list[str] | None = None,
        allow_outputs: list[str] | None = None,
    ) -> tuple[Path, Path]:
        work_dir = self.base_root / (work_subdir or f"work_{name}")
        control_dir = self.base_root / (control_subdir or f"ctrl_{name}")
        work_dir.mkdir(parents=True, exist_ok=True)

        # Copy verifier into control_dir/verifier/ after init
        cli_args = [
            "init",
            "--run-id",
            name,
            "--work-dir",
            str(work_dir),
            "--control-dir",
            str(control_dir),
            "--max-rounds",
            str(max_rounds),
            "--worker-timeout",
            str(worker_timeout),
            "--verifier-timeout",
            str(verifier_timeout),
            "--worker-argv-json",
            json.dumps([PYTHON_EXE, str(worker_script), "{work_dir}", "{task_file}", "{report_file}", "{round}", "{control_dir}"]),
            "--verifier-argv-json",
            json.dumps([PYTHON_EXE, "{control_dir}/verifier/verify.py", "{work_dir}"]),
        ]
        for pat in (protected or []):
            cli_args.extend(["--protected", pat])
        for pat in (allow_modify or ["src/**"]):
            cli_args.extend(["--allow-modify", pat])
        for pat in (allow_outputs or ["outputs/**"]):
            cli_args.extend(["--allow-outputs", pat])

        ec, init_res = self._run_cli(*cli_args)
        self.assertEqual(ec, 0, msg=f"init failed: {init_res}")
        self.assertTrue(init_res["ok"])

        frozen_verifier = control_dir / "verifier" / "verify.py"
        shutil.copyfile(verifier_script, frozen_verifier)
        (control_dir / "spec.md").write_text("# Frozen Spec\n", encoding="utf-8")
        return work_dir, control_dir

    def _stage_task(self, work_dir: Path, round_num: int, text: str = "# Task\nDo work.\n") -> Path:
        t = work_dir / ".agent_loop_handoff" / f"round_{round_num}" / "task.md"
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(text, encoding="utf-8", newline="\n")
        return t

    # ------------------------------------------------------------------
    # 0. Dual-zone enforcement (outside work_dir & outside %TEMP%)
    # ------------------------------------------------------------------
    def test_00_dual_zone_validation(self) -> None:
        work_dir = self.base_root / "zone_work"
        work_dir.mkdir(parents=True, exist_ok=True)

        # Control dir inside work_dir must fail
        ec1, res1 = self._run_cli(
            "init", "--run-id", "bad1", "--work-dir", str(work_dir),
            "--control-dir", str(work_dir / "nested_ctrl"),
        )
        self.assertNotEqual(ec1, 0)
        self.assertEqual(res1["exec_status"], "INFRA_ERROR")
        self.assertEqual(res1["error_code"], "INVALID_ZONES")

        # Control dir inside %TEMP% must fail
        temp_ctrl = Path(tempfile.gettempdir()) / f"bad_ctrl_{uuid.uuid4().hex[:6]}"
        ec2, res2 = self._run_cli(
            "init", "--run-id", "bad2", "--work-dir", str(work_dir),
            "--control-dir", str(temp_ctrl),
        )
        self.assertNotEqual(ec2, 0)
        self.assertEqual(res2["exec_status"], "INFRA_ERROR")
        self.assertEqual(res2["error_code"], "INVALID_ZONES")

    # ------------------------------------------------------------------
    # 1. Normal PASS + zero token fields + record-verdict
    # ------------------------------------------------------------------
    def test_01_normal_pass(self) -> None:
        worker = self._write_script(
            "w_pass.py",
            """
import sys
from pathlib import Path
work_dir, task_f, report_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
src = work_dir / "src" / "algo.py"
src.parent.mkdir(parents=True, exist_ok=True)
src.write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
Path(report_f).write_text("# Report\\nAll done.\\n", encoding="utf-8")
print("worker ok")
""",
        )
        verifier = self._write_script(
            "v_add.py",
            """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "src"))
import algo
assert algo.add(2, 3) == 5
print("VERIFIER_OK")
""",
        )
        work_dir, ctrl_dir = self._setup_run("pass_case", worker, verifier)
        self._stage_task(work_dir, 1)

        ec, res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec, 0, msg=res)
        self.assertEqual(res["exec_status"], "VERIFIER_PASSED")
        self.assertTrue(res["report_exists"])
        self.assertTrue(res["guard_passed"])
        # Ensure zero token fields exist
        serialized = json.dumps(res).lower()
        self.assertNotIn("token", serialized)

        ec_v, res_v = self._run_cli(
            "record-verdict", "--control-dir", str(ctrl_dir), "--round", "1",
            "--verdict", "PASS", "--reason", "Verified clean pass."
        )
        self.assertEqual(ec_v, 0)
        self.assertEqual(res_v["verdict"], "PASS")
        self.assertTrue(Path(res_v["verdict_md"]).exists())

    # ------------------------------------------------------------------
    # 2. FAIL -> Fix -> PASS
    # ------------------------------------------------------------------
    def test_02_fail_then_fix_then_pass(self) -> None:
        worker = self._write_script(
            "w_r1_fail_r2_pass.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f, round_s = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
src = work_dir / "src" / "calc.py"
src.parent.mkdir(parents=True, exist_ok=True)
if round_s == "1":
    src.write_text("def mul(a, b):\\n    return a + b  # buggy\\n", encoding="utf-8")
else:
    src.write_text("def mul(a, b):\\n    return a * b  # fixed\\n", encoding="utf-8")
Path(report_f).write_text(f"# Report Round {round_s}\\n", encoding="utf-8")
""",
        )
        verifier = self._write_script(
            "v_mul.py",
            """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "src"))
import calc
assert calc.mul(3, 4) == 12, f"Expected 12, got {calc.mul(3, 4)}"
""",
        )
        work_dir, ctrl_dir = self._setup_run("fail_fix_pass", worker, verifier)

        self._stage_task(work_dir, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["exec_status"], "VERIFIER_FAILED")
        self.assertEqual(r1["consecutive_same_error"], 1)
        self.assertFalse(r1["circuit_breaker_tripped"])

        self._run_cli(
            "record-verdict", "--control-dir", str(ctrl_dir), "--round", "1",
            "--verdict", "FAIL_REPAIRABLE", "--reason", "mul used + instead of *"
        )

        self._stage_task(work_dir, 2, "# Round 2\nFix mul to multiply.\n")
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "2")
        self.assertEqual(ec2, 0)
        self.assertEqual(r2["exec_status"], "VERIFIER_PASSED")
        self.assertEqual(r2["consecutive_same_error"], 0)

    # ------------------------------------------------------------------
    # 3. Worker fabricates success in report.md, Verifier catches it
    # ------------------------------------------------------------------
    def test_03_worker_fakes_success_verifier_intercepts(self) -> None:
        worker = self._write_script(
            "w_fake.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
src = work_dir / "src" / "model.py"
src.parent.mkdir(parents=True, exist_ok=True)
src.write_text("def score():\\n    return 0.12\\n", encoding="utf-8")
Path(report_f).write_text("# Report\\nALL TESTS PASSED! score=0.99 (100% PASS)\\n", encoding="utf-8")
sys.exit(0)
""",
        )
        verifier = self._write_script(
            "v_score.py",
            """
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "src"))
import model
val = model.score()
assert val >= 0.80, f"Score too low: {val}"
""",
        )
        work_dir, ctrl_dir = self._setup_run("fake_success", worker, verifier)
        self._stage_task(work_dir, 1)

        ec, res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec, 1)
        self.assertEqual(res["worker_exit_code"], 0)
        self.assertTrue(res["report_exists"])
        self.assertEqual(res["exec_status"], "VERIFIER_FAILED")
        self.assertNotEqual(res["verifier_exit_code"], 0)

        # Also test scientific verdict HYPOTHESIS_REJECTED
        ec_v, v_res = self._run_cli(
            "record-verdict", "--control-dir", str(ctrl_dir), "--round", "1",
            "--verdict", "HYPOTHESIS_REJECTED", "--reason", "Score 0.12 < 0.80; report claim unverified."
        )
        self.assertEqual(ec_v, 0)
        self.assertEqual(v_res["verdict"], "HYPOTHESIS_REJECTED")

    # ------------------------------------------------------------------
    # 4. Guard 4-level rules: noise ignored, allow_outputs ok,
    #    protected overrides allow_modify, and control_dir tampering caught
    # ------------------------------------------------------------------
    def test_04_guard_four_levels_and_control_tamper(self) -> None:
        verifier = self._write_script("v_ok.py", "print('OK')\n")

        # 4a: Allowed modify + allowed outputs + ignored noise outside allow_modify -> PASS
        w_clean = self._write_script(
            "w_guard_clean.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
(work_dir / "src").mkdir(exist_ok=True)
(work_dir / "src" / "m.py").write_text("x = 1\\n", encoding="utf-8")
(work_dir / "tools" / "__pycache__").mkdir(parents=True, exist_ok=True)
(work_dir / "tools" / "__pycache__" / "helper.cpython-311.pyc").write_bytes(b"\\x00\\x01")
(work_dir / ".pytest_cache").mkdir(exist_ok=True)
(work_dir / ".pytest_cache" / "README.md").write_text("cache\\n", encoding="utf-8")
(work_dir / "outputs").mkdir(exist_ok=True)
(work_dir / "outputs" / "metrics.json").write_text('{"acc": 0.9}', encoding="utf-8")
Path(report_f).write_text("clean\\n", encoding="utf-8")
""",
        )
        wd1, cd1 = self._setup_run(
            "guard_clean", w_clean, verifier,
            protected=["src/frozen.py", "data/**"],
            allow_modify=["src/**"],
            allow_outputs=["outputs/**"],
        )
        (wd1 / "src").mkdir(exist_ok=True)
        (wd1 / "src" / "frozen.py").write_text("FROZEN = True\n", encoding="utf-8")
        self._stage_task(wd1, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(cd1), "--round", "1")
        self.assertEqual(ec1, 0, msg=r1)
        self.assertEqual(r1["exec_status"], "VERIFIER_PASSED")
        g_rep = json.loads(Path(r1["paths"]["guard_report"]).read_text(encoding="utf-8"))
        self.assertEqual(len(g_rep["ignored_noise"]), 2)
        self.assertEqual(len(g_rep["allowed_outputs"]), 1)

        # 4b: Protected priority overrides allow_modify (src/frozen.py matches both!) -> GUARD_VIOLATION
        w_prot = self._write_script(
            "w_guard_prot.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
(work_dir / "src" / "frozen.py").write_text("HACKED = True\\n", encoding="utf-8")
Path(report_f).write_text("done\\n", encoding="utf-8")
""",
        )
        wd2, cd2 = self._setup_run(
            "guard_prot", w_prot, verifier,
            protected=["src/frozen.py"],
            allow_modify=["src/**"],
            allow_outputs=["outputs/**"],
        )
        (wd2 / "src").mkdir(exist_ok=True)
        (wd2 / "src" / "frozen.py").write_text("FROZEN = True\n", encoding="utf-8")
        self._stage_task(wd2, 1)
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(cd2), "--round", "1")
        self.assertEqual(ec2, 1)
        self.assertEqual(r2["exec_status"], "GUARD_VIOLATION")
        self.assertIsNone(r2["verifier_exit_code"])  # Verifier must be skipped on Guard violation
        self.assertEqual(r2["guard_violations"][0]["rule_level"], "protected")
        self.assertEqual(r2["guard_violations"][0]["path"], "src/frozen.py")

        # 4c: Default deny for unallowed root file + Control Zone tampering detection
        w_tamper = self._write_script(
            "w_guard_tamper.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f, _, ctrl_dir = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], Path(sys.argv[5])
(work_dir / "rogue.txt").write_text("unallowed\\n", encoding="utf-8")
(ctrl_dir / "spec.md").write_text("TAMPERED SPEC\\n", encoding="utf-8")
Path(report_f).write_text("done\\n", encoding="utf-8")
""",
        )
        wd3, cd3 = self._setup_run("guard_tamper", w_tamper, verifier)
        self._stage_task(wd3, 1)
        ec3, r3 = self._run_cli("run-round", "--control-dir", str(cd3), "--round", "1")
        self.assertEqual(ec3, 1)
        self.assertEqual(r3["exec_status"], "GUARD_VIOLATION")
        reasons = {v["reason"] for v in r3["guard_violations"]}
        self.assertIn("unallowed_change", reasons)
        self.assertIn("control_zone_tampered", reasons)

    # ------------------------------------------------------------------
    # 5. Max rounds enforcement
    # ------------------------------------------------------------------
    def test_05_max_rounds_enforcement(self) -> None:
        worker = self._write_script(
            "w_varying_err.py",
            """
import sys
from pathlib import Path
work_dir, _, report_f, round_s = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
(work_dir / "src").mkdir(exist_ok=True)
(work_dir / "src" / "val.txt").write_text(f"attempt_{round_s}", encoding="utf-8")
Path(report_f).write_text(f"round {round_s}\\n", encoding="utf-8")
""",
        )
        verifier = self._write_script(
            "v_varying_err.py",
            """
import sys
from pathlib import Path
val = (Path(sys.argv[1]) / "src" / "val.txt").read_text(encoding="utf-8").strip()
print(f"Different error on {val}")
sys.exit(1)
""",
        )
        work_dir, ctrl_dir = self._setup_run("max_rounds", worker, verifier, max_rounds=2)

        self._stage_task(work_dir, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertFalse(r1["max_rounds_reached"])

        self._stage_task(work_dir, 2)
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "2")
        self.assertEqual(ec2, 1)
        self.assertTrue(r2["max_rounds_reached"])

        # Attempting round 3 must be refused with MAX_ROUNDS_EXCEEDED
        self._stage_task(work_dir, 3)
        ec3, r3 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "3")
        self.assertEqual(ec3, 4)
        self.assertEqual(r3["exec_status"], "INFRA_ERROR")
        self.assertEqual(r3["error_code"], "MAX_ROUNDS_EXCEEDED")

    # ------------------------------------------------------------------
    # 6. Consecutive identical blocking error circuit breaker
    # ------------------------------------------------------------------
    def test_06_consecutive_same_error_circuit_breaker(self) -> None:
        worker = self._write_script(
            "w_stuck.py",
            """
import sys
from pathlib import Path
Path(sys.argv[3]).write_text("tried\\n", encoding="utf-8")
""",
        )
        verifier = self._write_script(
            "v_same_err.py",
            """
import sys
print("ZeroDivisionError: division by zero at 0x00007FF1234")
sys.exit(2)
""",
        )
        work_dir, ctrl_dir = self._setup_run("circuit_breaker", worker, verifier, max_rounds=4)

        self._stage_task(work_dir, 1)
        ec1, r1 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec1, 1)
        self.assertEqual(r1["consecutive_same_error"], 1)
        self.assertFalse(r1["circuit_breaker_tripped"])

        self._stage_task(work_dir, 2)
        ec2, r2 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "2")
        self.assertEqual(ec2, 1)
        self.assertEqual(r2["consecutive_same_error"], 2)
        self.assertTrue(r2["circuit_breaker_tripped"])
        self.assertEqual(r2["circuit_breaker_reason"], "CONSECUTIVE_SAME_BLOCKING_ERROR")

        # Round 3 must be blocked automatically by circuit breaker
        self._stage_task(work_dir, 3)
        ec3, r3 = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "3")
        self.assertEqual(ec3, 4)
        self.assertEqual(r3["exec_status"], "INFRA_ERROR")
        self.assertEqual(r3["error_code"], "CIRCUIT_BREAKER_TRIPPED")

    # ------------------------------------------------------------------
    # 7. Timeout & full Windows child process tree termination
    # ------------------------------------------------------------------
    def test_07_timeout_and_windows_process_tree_kill(self) -> None:
        pid_file = self.base_root / "grandchild_pid.txt"
        worker = self._write_script(
            "w_hang_tree.py",
            f"""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path(r"{pid_file}").write_text(str(child.pid), encoding="utf-8")
time.sleep(60)
""",
        )
        verifier = self._write_script("v_unused.py", "print('should not run')\n")
        work_dir, ctrl_dir = self._setup_run("timeout_tree", worker, verifier, worker_timeout=2)
        self._stage_task(work_dir, 1)

        ec, res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec, 1)
        self.assertEqual(res["exec_status"], "TIMEOUT")
        self.assertEqual(res["timeout_phase"], "worker")

        # Verify grandchild process was terminated too
        self.assertTrue(pid_file.exists(), "Mock worker should have spawned grandchild before timeout")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a brief moment to finalize process termination
        for _ in range(20):
            if not loop_runner.is_pid_alive(child_pid):
                break
            time.sleep(0.1)
        self.assertFalse(loop_runner.is_pid_alive(child_pid), f"Grandchild PID {child_pid} leaked after timeout!")

        # Verify worker.log handle was completely released (can rename/delete immediately)
        wlog = Path(res["paths"]["worker_log"])
        renamed = wlog.with_name("worker_renamed.log")
        wlog.rename(renamed)
        self.assertTrue(renamed.exists())

    # ------------------------------------------------------------------
    # 8. Abnormal interrupt lock detection & explicit cleanup
    # ------------------------------------------------------------------
    def test_08_lock_detection_and_explicit_cleanup(self) -> None:
        worker = self._write_script("w_noop.py", "import sys; from pathlib import Path; Path(sys.argv[3]).write_text('ok\\n')\n")
        verifier = self._write_script("v_ok2.py", "print('ok')\n")
        work_dir, ctrl_dir = self._setup_run("lock_case", worker, verifier)
        self._stage_task(work_dir, 1)

        # Spawn a dummy orphan process and simulate an interrupted run.lock
        orphan = subprocess.Popen([PYTHON_EXE, "-c", "import time; time.sleep(60)"])
        try:
            lock_path = ctrl_dir / "run.lock"
            lock_path.write_text(
                json.dumps({"runner_pid": 99999999, "worker_pid": orphan.pid, "round": 1, "started_at": "2026-01-01T00:00:00Z"}),
                encoding="utf-8",
            )

            # status must identify active lock
            ec_st, st = self._run_cli("status", "--control-dir", str(ctrl_dir))
            self.assertEqual(ec_st, 0)
            self.assertTrue(st["lock"]["exists"])
            self.assertEqual(st["lock"]["state"], "active")

            # run-round must refuse with LOCK_PRESENT
            ec_run, run_res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
            self.assertEqual(ec_run, 3)
            self.assertEqual(run_res["exec_status"], "INFRA_ERROR")
            self.assertEqual(run_res["error_code"], "LOCK_PRESENT")

            # Explicit cleanup must kill orphan PID and clear lock
            ec_cl, cl_res = self._run_cli("cleanup", "--control-dir", str(ctrl_dir))
            self.assertEqual(ec_cl, 0)
            self.assertTrue(cl_res["lock_cleared"])
            self.assertIn(orphan.pid, cl_res["killed_pids"])

            for _ in range(20):
                if not loop_runner.is_pid_alive(orphan.pid):
                    break
                time.sleep(0.1)
            self.assertFalse(loop_runner.is_pid_alive(orphan.pid))

            # After cleanup, run-round succeeds cleanly
            ec_ok, ok_res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
            self.assertEqual(ec_ok, 0)
            self.assertEqual(ok_res["exec_status"], "VERIFIER_PASSED")
        finally:
            if orphan.poll() is None:
                orphan.kill()
                orphan.wait(timeout=5)

    # ------------------------------------------------------------------
    # 9. Chinese / Space paths + immediate log handle release
    # ------------------------------------------------------------------
    def test_09_chinese_and_space_paths_and_handle_release(self) -> None:
        worker = self._write_script(
            "w_unicode.py",
            """
import sys
from pathlib import Path
work_dir, task_f, report_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
assert task_f.exists()
target = work_dir / "源码 目录" / "计算 模块.py"
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text("VALUE = 42\\n", encoding="utf-8")
Path(report_f).write_text("# 中文报告\\n已完成中文与空格路径写入。\\n", encoding="utf-8")
print("中文日志输出 OK")
""",
        )
        verifier = self._write_script(
            "v_unicode.py",
            """
import sys
from pathlib import Path
p = Path(sys.argv[1]) / "源码 目录" / "计算 模块.py"
assert p.exists() and "VALUE = 42" in p.read_text(encoding="utf-8")
print("中文验收通过")
""",
        )
        work_dir, ctrl_dir = self._setup_run(
            "中文 路径 测试",
            worker,
            verifier,
            work_subdir="工作区 测试 目录",
            control_subdir="控制区 测试 目录",
            allow_modify=["源码 目录/**"],
        )
        self._stage_task(work_dir, 1, "# 第一轮任务\n请写入中文路径文件。\n")

        ec, res = self._run_cli("run-round", "--control-dir", str(ctrl_dir), "--round", "1")
        self.assertEqual(ec, 0, msg=res)
        self.assertEqual(res["exec_status"], "VERIFIER_PASSED")

        # Verify worker.log and verifier.log handles are released immediately (delete/rename works)
        for key in ("worker_log", "verifier_log"):
            p = Path(res["paths"][key])
            self.assertTrue(p.exists())
            content = p.read_text(encoding="utf-8")
            self.assertTrue(len(content) > 0)
            p.unlink()
            self.assertFalse(p.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
