"""Host retry, output sanitization, isolation, and CLI exit-code regressions."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "kernel"))

from sciforge import cli, host_retry, verdict_io  # noqa: E402
from sciforge.execution import host_process_env, host_sandbox_cmd  # noqa: E402
from sciforge.pipeline import Kernel  # noqa: E402
from sciforge.state import EventLog, release_lock  # noqa: E402


def test_task_notifications_do_not_poison_verdict_parsing():
    raw = (
        "<task-notification>background job finished</task-notification>\n"
        '{"verdict":"PASS","artifacts":[],"notes":"ok"}\n'
        "<system-reminder>host control text</system-reminder>"
    )
    assert verdict_io.parse_verdict_dict(raw)["verdict"] == "PASS"
    assert "task-notification" not in verdict_io.strip_host_control_blocks(raw)


def test_retry_caps_are_event_sourced(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".sciforge").mkdir(parents=True)
    log = EventLog(ws)
    bundle = ws / "bundle.md"
    bundle.write_text("bundle")
    assert host_retry.schedule(log, "1a", bundle, "host_output_protocol", "prose")
    assert host_retry.schedule(log, "1a", bundle, "host_output_protocol", "prose") is None
    assert host_retry.schedule(log, "1a", bundle, "host_api_429", "429")
    assert host_retry.schedule(log, "1a", bundle, "host_api_429", "429")
    assert host_retry.schedule(log, "1a", bundle, "host_api_429", "429") is None
    assert host_retry.schedule(log, "1a", bundle, "host_api_402", "402 credit") is None
    assert log.verify_chain()["ok"] is True


def test_pipeline_retries_429_then_protocol_then_succeeds(tmp_path, monkeypatch):
    ws = tmp_path / "run"
    script = tmp_path / "fake_host.py"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "ws = Path(os.environ['SCIFORGE_HOST_STATE_DIR']).parents[2]\n"
        "counter = ws / '.sciforge' / 'host' / 'attempts.txt'\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n == 1:\n"
        "    print('HTTP 429 Too Many Requests; Retry-After: 0.01')\n"
        "    raise SystemExit(1)\n"
        "if n == 2:\n"
        "    print('prose only, no verdict')\n"
        "    raise SystemExit(0)\n"
        "verdict = {'verdict': 'PASS', 'artifacts': [], 'notes': 'recovered'}\n"
        "Path(sys.argv[2]).write_text(json.dumps(verdict))\n"
        "print(json.dumps(verdict))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "SCIFORGE_HOST_CMD_CLAUDE",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{prompt}} {{verdict_out}}",
    )
    monkeypatch.setattr(host_retry, "_delay", lambda *a, **k: 0.0)
    monkeypatch.setenv("SCIFORGE_HOST_SANDBOX", "0")

    k = Kernel(ws)
    k.start("RETRY-1", "test retry", effort="lite", host="claude", human_skip=True)
    k.rs.update(phase="1a")
    k.rs.write()
    result = k.run(max_steps=1, max_polls=20)
    assert result["status"] == "max_steps", result
    assert k.rs.data["current_phase"] == "1b"
    events = k.log.replay()
    assert sum(e["kind"] == "host_retry_scheduled" for e in events) == 2
    assert sum(e["kind"] == "host_retry_started" for e in events) == 2
    assert k.log.verify_chain()["ok"] is True


def test_host_env_drops_unrelated_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-key")
    monkeypatch.setenv("GITHUB_TOKEN", "unrelated-secret")
    env = host_process_env(tmp_path / "ws")
    assert env["ANTHROPIC_API_KEY"] == "provider-key"
    assert "GITHUB_TOKEN" not in env
    assert env["NO_PROXY"]


def test_host_sandbox_denies_global_memory_but_allows_workspace(tmp_path):
    home = tmp_path / "home"
    memory = home / ".claude" / "projects" / "proj" / "memory"
    memory.mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    env = host_process_env(ws)
    env["HOME"] = str(home)
    sandbox = host_sandbox_cmd(ws, env=env, host="claude")
    if sandbox is None:
        pytest.skip("no supported host sandbox on this platform")
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "for p in (Path(sys.argv[1])/'blocked.txt', Path(sys.argv[2])/'ok.txt'):\n"
        "    try:\n"
        "        p.write_text('x')\n"
        "        print(p.name, 'OK')\n"
        "    except Exception as exc:\n"
        "        print(p.name, 'DENIED', type(exc).__name__)\n"
    )
    proc = subprocess.run(
        [*sandbox, sys.executable, "-c", code, str(memory), str(ws)],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "blocked.txt DENIED" in proc.stdout, proc.stdout
    assert "ok.txt OK" in proc.stdout, proc.stdout
    assert (ws / "ok.txt").is_file()
    assert not (memory / "blocked.txt").exists()


@pytest.mark.parametrize(
    ("status", "expected"),
    [("done", 0), ("advanced", 0), ("halted", 3), ("retry_wait", 3),
     ("max_steps", 3), ("blocked", 1), ("error", 1), ("blocked_checkpoint", 1)],
)
def test_exit_code_for_result(status, expected):
    assert cli.exit_code_for_result({"status": status}) == expected


def test_step_cli_does_not_report_background_wait_as_success(tmp_path, capsys):
    ws = tmp_path / "manual"
    k = Kernel(ws)
    k.start("STEP-1", "test", effort="lite", host="manual", human_skip=True)
    k.rs.update(phase="1a")
    k.rs.write()
    release_lock(ws)
    rc = cli.main(["step", "--workspace", str(ws)])
    assert rc == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "halted"
