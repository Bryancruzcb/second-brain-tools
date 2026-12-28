"""
auto_archive.py — nightly orchestrator for the chat-archive + RAG pipeline.

Runs, in order:
  1. batch_export_claude.py
  2. batch_export_codex.py
  3. batch_export_gemini.py
  4. clean_empty_chats.py
  5. rebuild_chat_indices.py
  6. vault_health_checker.py
  7. backend/scripts/rebuild_rag_index.py (incremental, via the backend venv)
  8. backend/eval/run_eval.py --check (re-scores the private eval set against
     the committed scorecard and warns on drift; skips on machines without it)
Then backs up the Obsidian vault to a dated zip and prunes old backups.

All paths are resolved relative to this file / sb_common — nothing is
hardcoded to a specific machine's home directory or OneDrive layout.
"""
import os
import signal
import sys
import subprocess
import shutil
import datetime

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPTS_DIR)

# Written after every fully-successful run; lets scheduled triggers (daily +
# at-logon catch-up) skip if today's run already happened.
MARKER_FILE = os.path.join(SCRIPTS_DIR, ".auto_archive_last_success")

sys.path.insert(0, SCRIPTS_DIR)
import sb_common  # noqa: E402


# A frozen step must not hold memory for hours or keep the vault backup from
# running. The index step can also wait 30 min for another indexer to finish.
STEP_TIMEOUT_S = 75 * 60
EVAL_TIMEOUT_S = 20 * 60

# Hour (local time) of the scheduled nightly trigger. A daytime run (logon
# catch-up or manual) no longer satisfies the nightly run, so edits made in
# the evening still get indexed the same night.
NIGHTLY_HOUR = int(os.environ.get("AUTO_ARCHIVE_NIGHTLY_HOUR", "21"))


def _read_marker():
    """Last successful run as a datetime, or None. Legacy date-only markers
    are treated as midnight of that day."""
    try:
        with open(MARKER_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return None
    try:
        return datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None


def already_ran_today(now=None) -> bool:
    """True when a --daily trigger should skip.

    Skips if a run already succeeded today, unless it is now at/after the
    nightly hour and today's only success came before it.
    """
    now = now or datetime.datetime.now()
    last = _read_marker()
    if last is None or last.date() != now.date():
        return False
    nightly = now.replace(hour=NIGHTLY_HOUR, minute=0, second=0, microsecond=0)
    if now >= nightly and last < nightly:
        return False
    return True


def write_success_marker():
    try:
        with open(MARKER_FILE, "w", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat(timespec="seconds"))
    except OSError as e:
        print(f"Could not write success marker: {e}", file=sys.stderr)


def run_script(python_exe, script_path, args=(), cwd=None):
    """Run a script with the given interpreter, printing indented output.

    Returns True on success (exit code 0 and the script exists), False otherwise.
    """
    name = os.path.basename(script_path)
    print(f"Running script: {name}...")

    if not os.path.exists(script_path):
        print(f"Script not found, skipping: {script_path}", file=sys.stderr)
        return False

    return _run(name, [python_exe, script_path, *args], cwd=cwd)


def run_module(python_exe, module, args=(), cwd=None, env_extra=None, timeout_s=STEP_TIMEOUT_S):
    """Run `python -m module` from cwd with the same reporting as run_script."""
    print(f"Running script: {module}...")
    env = {**os.environ, **(env_extra or {})}
    return _run(module, [python_exe, "-m", module, *args], cwd=cwd, env=env, timeout_s=timeout_s)


def _kill_tree(proc):
    """End a step and its children.

    A Windows venv's python.exe is a launcher, so killing only it would leave
    the real interpreter holding our pipes open and this process waiting.
    """
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        os.killpg(proc.pid, signal.SIGKILL)


def _run(name, cmd, cwd=None, env=None, timeout_s=STEP_TIMEOUT_S):
    try:
        # Children print vault filenames and eval questions; decode as UTF-8
        # with replacement so a stray character never turns a step into a
        # decode error in this process.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", cwd=cwd, env=env,
                                start_new_session=os.name != "nt")
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            print(f"Timed out: {name} was stopped after {timeout_s} s", file=sys.stderr)
            return False
        if proc.returncode == 0:
            print(f"Success: {name}")
            if stdout:
                for line in stdout.strip().split('\n'):
                    print(f"  {line}")
            return True
        else:
            print(f"Error executing {name} (Exit Code: {proc.returncode}):", file=sys.stderr)
            # The indexer explains a failure on stdout, so keep its last lines too.
            print("\n".join([*stdout.strip().split("\n")[-5:], stderr]), file=sys.stderr)
            return False
    except Exception as e:
        print(f"Failed to execute {name}: {e}", file=sys.stderr)
        return False


def create_vault_backup(vault_dir, backup_dir):
    os.makedirs(backup_dir, exist_ok=True)

    date_str = datetime.datetime.now().strftime('%Y-%m-%d')
    backup_base = os.path.join(backup_dir, f"vault-backup-{date_str}")
    zip_path = backup_base + ".zip"

    print("Creating backup of Obsidian Vault...")
    try:
        shutil.make_archive(backup_base, 'zip', vault_dir)
        print(f"Backup created successfully: {zip_path}")
        return True
    except Exception as e:
        print(f"Failed to create backup: {e}", file=sys.stderr)
        return False


def prune_old_backups(backup_dir, keep_limit=7):
    print(f"Pruning old backups (keeping last {keep_limit})...")
    try:
        backups = []
        for f in os.listdir(backup_dir):
            if f.startswith("vault-backup-") and f.endswith(".zip"):
                fp = os.path.join(backup_dir, f)
                backups.append((fp, os.path.getmtime(fp)))

        # Sort by mtime ascending (oldest first)
        backups.sort(key=lambda x: x[1])

        if len(backups) > keep_limit:
            to_delete = backups[:len(backups) - keep_limit]
            for fp, _ in to_delete:
                try:
                    os.remove(fp)
                    print(f"Deleted old backup: {os.path.basename(fp)}")
                except Exception as e:
                    print(f"Failed to delete old backup {fp}: {e}", file=sys.stderr)
        else:
            print("No old backups needed pruning.")
        return True
    except Exception as e:
        print(f"Error pruning backups: {e}", file=sys.stderr)
        return False


def main():
    # --daily: used by the scheduled triggers (9 PM + logon catch-up). A
    # laptop that was asleep at 9 PM gets its run at next logon instead,
    # while a day that already ran becomes a cheap no-op.
    if "--daily" in sys.argv[1:] and already_ran_today():
        print(f"Already ran successfully today ({datetime.date.today().isoformat()}); skipping (--daily).")
        return

    failures = 0
    steps_run = 0

    print("=" * 60)
    print(f"=== STARTING SECOND BRAIN AUTO-ARCHIVE & SYNC DAEMON ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ===")
    print("=" * 60 + "\n")

    # 1. Run all chat export and cleanup scripts in order, in SCRIPTS_DIR.
    scripts_to_run = [
        os.path.join(SCRIPTS_DIR, "batch_export_claude.py"),
        os.path.join(SCRIPTS_DIR, "batch_export_codex.py"),
        os.path.join(SCRIPTS_DIR, "batch_export_gemini.py"),
        os.path.join(SCRIPTS_DIR, "clean_empty_chats.py"),
        os.path.join(SCRIPTS_DIR, "rebuild_chat_indices.py"),
        os.path.join(SCRIPTS_DIR, "vault_health_checker.py"),
    ]

    for script in scripts_to_run:
        steps_run += 1
        if not run_script(sys.executable, script):
            failures += 1

    print("")

    # 2. Rebuild the RAG vector index (incremental by default) using the
    #    backend venv interpreter if it's available, else fall back to the
    #    interpreter running this script.
    venv_python = os.path.join(REPO_ROOT, "backend", "venv", "Scripts", "python.exe")
    if not os.path.exists(venv_python):
        venv_python = sys.executable
    rag_script = os.path.join(REPO_ROOT, "backend", "scripts", "rebuild_rag_index.py")

    steps_run += 1
    if not run_script(venv_python, rag_script):
        failures += 1

    print("")

    # 3. Re-score retrieval against the private eval set, if this machine has
    #    one, and warn when the number drifts from the committed scorecard.
    #    A drift warning is information for the next PR, not a failure; the
    #    step only fails if the eval itself crashes.
    steps_run += 1
    if not run_module(venv_python, "eval.run_eval", args=("--check",),
                      cwd=os.path.join(REPO_ROOT, "backend"),
                      env_extra={"PYTHONUTF8": "1", "TOKENIZERS_PARALLELISM": "false",
                                 # Cached models only; without these huggingface_hub
                                 # can die with "client has been closed" even offline.
                                 "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
                      timeout_s=EVAL_TIMEOUT_S):
        failures += 1

    print("")

    # 4. Run Obsidian Vault backup
    vault_dir = sb_common.get_vault_path()
    backup_dir = os.path.join(os.path.expanduser('~'), 'Documents', 'Obsidian Vault Backup')

    steps_run += 1
    if not create_vault_backup(vault_dir, backup_dir):
        failures += 1

    print("")

    # 5. Clean up older backups
    steps_run += 1
    if not prune_old_backups(backup_dir, keep_limit=7):
        failures += 1

    print("\n" + "=" * 60)
    print(f"=== AUTO-ARCHIVE & SYNC DAEMON FINISHED: {steps_run - failures}/{steps_run} steps succeeded"
          f"{f', {failures} FAILED' if failures else ''} ===")
    print("=" * 60)

    if failures:
        sys.exit(1)
    write_success_marker()


if __name__ == '__main__':
    main()
