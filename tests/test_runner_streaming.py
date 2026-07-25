"""Part A of the TUI/web spec: logs must grow while the agent is still running."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

from orchestra.runners.base import BaseRunner
from orchestra.schemas import AgentSpec, PromptBundle

SLOW_SCRIPT = """\
import sys, time
print("line-one", flush=True)
time.sleep(1.5)
print("line-two", flush=True)
print("oops", file=sys.stderr, flush=True)
"""


class ScriptRunner(BaseRunner):
    vendor = "stub"

    def __init__(self, script: Path):
        self.script = script

    def build_argv(self, spec, bundle, cwd, tmpdir):
        return [sys.executable, str(self.script)]


def _spec() -> AgentSpec:
    return AgentSpec(vendor="stub", timeout_s=30)


def _bundle() -> PromptBundle:
    return PromptBundle(system="SYS", user="USR")


def test_log_grows_before_process_exits(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text(SLOW_SCRIPT)
    prefix = tmp_path / "logs" / "investigate.v1"
    runner = ScriptRunner(script)
    done = threading.Event()

    def _run():
        runner.run(_spec(), _bundle(), tmp_path, expect_json=False, log_prefix=prefix)
        done.set()

    t = threading.Thread(target=_run)
    t.start()
    log = Path(str(prefix) + ".log")
    saw_partial = False
    for _ in range(40):  # up to 4s; the script sleeps 1.5s after its first line
        if done.is_set():
            break
        if log.exists() and "line-one" in log.read_text() and "line-two" not in log.read_text():
            saw_partial = True
            break
        time.sleep(0.1)
    t.join(timeout=30)
    assert saw_partial, "log did not contain the first line before the process exited"
    assert "line-two" in log.read_text()


def test_meta_written_on_spawn_then_finalised(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text(SLOW_SCRIPT)
    prefix = tmp_path / "logs" / "investigate.v1"
    runner = ScriptRunner(script)
    meta_path = Path(str(prefix) + ".meta.json")
    seen_running = {}

    def _run():
        runner.run(
            _spec(),
            _bundle(),
            tmp_path,
            expect_json=False,
            log_prefix=prefix,
            meta={"role": "investigate", "iteration": 1},
        )

    t = threading.Thread(target=_run)
    t.start()
    for _ in range(40):
        if meta_path.exists():
            seen_running = json.loads(meta_path.read_text())
            if seen_running.get("exit_code") is None:
                break
        time.sleep(0.1)
    t.join(timeout=30)

    assert seen_running.get("pid"), "meta.json was not written on spawn with a pid"
    assert seen_running.get("exit_code") is None, "spawn-time meta must not carry an exit code"
    final = json.loads(meta_path.read_text())
    assert final["exit_code"] == 0
    assert final["finished_at"]
    assert final["role"] == "investigate"
    assert isinstance(final["argv"], list)


def test_prompt_file_records_what_was_sent(tmp_path):
    script = tmp_path / "fast.py"
    script.write_text("print('hi')\n")
    prefix = tmp_path / "logs" / "implement.v2"
    ScriptRunner(script).run(_spec(), _bundle(), tmp_path, expect_json=False, log_prefix=prefix)
    prompt = Path(str(prefix) + ".prompt.md").read_text()
    assert "SYS" in prompt and "USR" in prompt


def test_stderr_is_appended_to_the_log(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text(SLOW_SCRIPT)
    prefix = tmp_path / "logs" / "investigate.v1"
    ScriptRunner(script).run(_spec(), _bundle(), tmp_path, expect_json=False, log_prefix=prefix)
    text = Path(str(prefix) + ".log").read_text()
    assert "[stderr] oops" in text


def test_versioned_prefixes_do_not_collide(tmp_path):
    """L6: with_suffix() would fold investigate.v1 and .v2 into one investigate.log."""
    script = tmp_path / "fast.py"
    script.write_text("print('hi')\n")
    runner = ScriptRunner(script)
    for version in (1, 2):
        runner.run(
            _spec(),
            _bundle(),
            tmp_path,
            expect_json=False,
            log_prefix=tmp_path / "logs" / f"investigate.v{version}",
        )
    names = sorted(p.name for p in (tmp_path / "logs").glob("*.log"))
    assert names == ["investigate.v1.log", "investigate.v2.log"]


def test_result_unchanged_and_no_files_without_prefix(tmp_path):
    script = tmp_path / "fast.py"
    script.write_text("print('{\"ok\": 1}')\n")
    result = ScriptRunner(script).run(_spec(), _bundle(), tmp_path)
    assert result.ok
    assert result.parsed == {"ok": 1}
    assert not list(tmp_path.glob("**/*.log"))


def test_timeout_still_returns_ok_false(tmp_path):
    script = tmp_path / "hang.py"
    script.write_text("import time; time.sleep(60)\n")
    spec = AgentSpec(vendor="stub", timeout_s=1)
    result = ScriptRunner(script).run(spec, _bundle(), tmp_path, expect_json=False)
    assert not result.ok
    assert "timeout" in (result.error or "")


# ---------------------------------------------------------------------------
# process-tree control: a timeout and a kill must both actually end the call
# ---------------------------------------------------------------------------

# An agent CLI that leaves a helper holding stdout — an MCP server, a language
# server, a node daemon. Reading the pipe to EOF never returns while it lives.
SPAWNS_HELPER = """\
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print("working", flush=True)
time.sleep(120)
"""


def _helper_script(tmp_path) -> Path:
    script = tmp_path / "with_helper.py"
    script.write_text(SPAWNS_HELPER)
    return script


def test_timeout_ends_the_call_even_when_a_helper_holds_stdout(tmp_path):
    """The watchdog must not depend on the stdout pipe reaching EOF."""
    runner = ScriptRunner(_helper_script(tmp_path))
    started = time.monotonic()
    result = runner.run(
        AgentSpec(vendor="stub", timeout_s=2), _bundle(), tmp_path, expect_json=False
    )
    elapsed = time.monotonic() - started
    assert not result.ok
    assert "timeout" in (result.error or "")
    assert elapsed < 30, f"run() took {elapsed:.1f}s for a 2s timeout — it hung on the pipe"


def test_killing_the_agent_ends_the_call_even_when_a_helper_holds_stdout(tmp_path):
    """What the UI's kill button does: SIGTERM the pid in meta.json. The call must
    return promptly so the node can observe the failure and pause the item."""
    prefix = tmp_path / "logs" / "implement.v1"
    runner = ScriptRunner(_helper_script(tmp_path))
    outcome: dict = {}

    def _run():
        started = time.monotonic()
        outcome["result"] = runner.run(
            AgentSpec(vendor="stub", timeout_s=300),
            _bundle(),
            tmp_path,
            expect_json=False,
            log_prefix=prefix,
        )
        outcome["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=_run)
    thread.start()
    meta_path = Path(str(prefix) + ".meta.json")
    pid = None
    for _ in range(100):
        if meta_path.exists():
            pid = json.loads(meta_path.read_text()).get("pid")
            if pid:
                break
        time.sleep(0.1)
    assert pid, "no pid was published for the UI to kill"
    time.sleep(0.5)  # let the agent actually start its helper
    os.killpg(os.getpgid(pid), signal.SIGTERM)

    thread.join(timeout=40)
    assert not thread.is_alive(), "run() never returned after the agent was killed"
    assert not outcome["result"].ok
    assert outcome["elapsed"] < 30, f"took {outcome['elapsed']:.1f}s to notice the kill"


def test_the_agent_gets_its_own_process_group(tmp_path):
    """Killing by process group is only safe because the agent is its own session —
    otherwise the signal would reach the orchestrator that spawned it."""
    script = tmp_path / "show_pgid.py"
    script.write_text("import os; print(os.getpgid(0) == os.getpid())\n")
    result = ScriptRunner(script).run(_spec(), _bundle(), tmp_path, expect_json=False)
    assert result.raw_stdout.strip() == "True"
