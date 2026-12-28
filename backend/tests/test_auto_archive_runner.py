"""The nightly orchestrator's process runners, exercised with real subprocesses.

scripts/auto_archive.py is not a package, so it is loaded from its path.
"""
import importlib.util
import os
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_auto_archive():
    path = os.path.join(REPO_ROOT, "scripts", "auto_archive.py")
    spec = importlib.util.spec_from_file_location("auto_archive", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_module_reports_success_and_indents_child_output(capsys):
    auto_archive = _load_auto_archive()
    ok = auto_archive.run_module(sys.executable, "json.tool", args=("--help",), cwd=REPO_ROOT)
    out = capsys.readouterr().out
    assert ok is True
    assert "Success: json.tool" in out
    assert "  usage:" in out  # the child's stdout, indented like every other step


def test_run_module_reports_failure_on_nonzero_exit():
    auto_archive = _load_auto_archive()
    assert auto_archive.run_module(sys.executable, "no_such_module_xyz", cwd=REPO_ROOT) is False


def test_run_script_still_skips_missing_files(capsys):
    auto_archive = _load_auto_archive()
    assert auto_archive.run_script(sys.executable, os.path.join(REPO_ROOT, "nope.py")) is False


def test_a_frozen_step_is_stopped_with_its_children(tmp_path, capsys):
    # The step starts a child that shares its pipes, like a venv launcher does.
    # Killing only the parent would leave this call waiting on the child.
    auto_archive = _load_auto_archive()
    heartbeat = tmp_path / "heartbeat"
    child = f"import time\nwhile True: open({str(heartbeat)!r}, 'a').write('.'); time.sleep(0.1)"
    step = tmp_path / "frozen.py"
    step.write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}])\n", encoding="utf-8")
    started = time.monotonic()
    assert auto_archive._run("frozen", [sys.executable, str(step)], timeout_s=4) is False
    assert time.monotonic() - started < 20
    assert "Timed out: frozen" in capsys.readouterr().err
    size = heartbeat.stat().st_size
    time.sleep(1)
    assert size > 0 and heartbeat.stat().st_size == size


def test_a_failed_step_logs_the_reason_it_printed(tmp_path, capsys):
    auto_archive = _load_auto_archive()
    step = tmp_path / "fails.py"
    step.write_text("print('FAILED: the index is damaged')\nraise SystemExit(1)\n", encoding="utf-8")
    assert auto_archive.run_script(sys.executable, str(step)) is False
    assert "FAILED: the index is damaged" in capsys.readouterr().err
