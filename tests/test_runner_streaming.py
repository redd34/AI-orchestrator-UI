"""Part A of the TUI/web spec: logs must grow while the agent is still running."""

from __future__ import annotations

import json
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
