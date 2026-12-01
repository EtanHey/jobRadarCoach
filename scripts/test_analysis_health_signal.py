"""Supervisor checks with real child processes and disposable relay adapters."""
import json
import sys

import pytest

from scripts import local_analysis_supervisor as supervisor


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\nexit 0\n")
    codex.chmod(0o755)
    monkeypatch.setenv("CODEX", str(codex))
    deliveries = tmp_path / "deliveries.jsonl"
    # Exercises the real subprocess adapter without importing or writing live BrainLayer.
    bridge = tmp_path / "relay-python"
    bridge.write_text(f'#!{sys.executable}\nimport json,sys\n'
        f'with open({str(deliveries)!r}, "a") as out: out.write(json.dumps(sys.argv[1:])+"\\n")\n')
    bridge.chmod(0o755)
    monkeypatch.setenv("JRC_LOCAL_ANALYSIS_HEALTH_PYTHON", str(bridge))
    monkeypatch.setenv("JRC_LOCAL_ANALYSIS_HEALTH_ALERT_PATH", str(tmp_path / "job-alerts.json"))
    return codex, deliveries


def run(tmp_path, events=(), exit_code=0):
    code = "import json\n" + "\n".join(f"print({json.dumps(event)!r})" for event in events)
    return supervisor.run_once([sys.executable, "-c", code + f"\nraise SystemExit({exit_code})"],
        state_dir=tmp_path / "state", timeout_seconds=5, monitor_codex=True)


def status(tmp_path):
    return json.loads((tmp_path / "state/status.json").read_text())


@pytest.mark.parametrize("mode", ["missing", "not_executable"])
def test_invalid_binary_records_reason_before_child_and_deduplicates(tmp_path, runtime, mode):
    codex, deliveries = runtime
    if mode == "missing":
        codex.unlink()
    else:
        codex.chmod(0o600)
    for _ in range(2):
        assert run(tmp_path) == 127
        assert status(tmp_path)["failure"] == "codex_" + mode
    assert len(deliveries.read_text().splitlines()) == 1
    assert not any(path.read_bytes() for path in (tmp_path / "state/logs").glob("*.stderr.log"))


def test_launch_errors_only_for_this_run_and_measured_recovery(tmp_path, runtime):
    _, deliveries = runtime
    failed = {"event": "provider_request", "provider": "codex", "category": "launch_error"}
    for _ in range(2):
        assert run(tmp_path, [failed, failed], 1) == 1
        assert status(tmp_path)["failure"] == "codex_all_launch_error"
    assert len(deliveries.read_text().splitlines()) == 1
    # An idle run does not prove provider recovery.
    assert run(tmp_path) == 0
    assert status(tmp_path)["codex_health"]["state"] == "failing"
    assert len(deliveries.read_text().splitlines()) == 1
    assert run(tmp_path, [{**failed, "category": "success"}]) == 0
    assert status(tmp_path)["codex_health"]["state"] == "healthy"
    assert len(deliveries.read_text().splitlines()) == 2
    assert run(tmp_path, [failed], 1) == 1
    assert len(deliveries.read_text().splitlines()) == 3


def test_relay_failure_is_visible_and_retried(tmp_path, runtime, monkeypatch):
    codex, deliveries = runtime
    bridge = tmp_path / "relay-python"
    bridge.chmod(0o600)
    codex.unlink()
    assert run(tmp_path) == 127
    assert status(tmp_path)["codex_health"]["relay"] == "pending"
    bridge.chmod(0o755)
    assert run(tmp_path) == 127
    assert status(tmp_path)["codex_health"]["relay"] == "delivered"
    assert len(deliveries.read_text().splitlines()) == 1


@pytest.mark.parametrize('mode', ['missing', 'not_executable'])
def test_service_entrypoint_refuses_codex_before_credential_helper(tmp_path, runtime, monkeypatch, mode):
    codex, _deliveries = runtime
    if mode == 'missing':
        codex.unlink()
    else:
        codex.chmod(0o600)
    marker = tmp_path / 'credential-helper-ran'
    helper = tmp_path / 'credential-helper'
    helper.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n')
    helper.chmod(0o755)
    monkeypatch.setenv('JRC_LOCAL_ANALYSIS_CREDENTIAL_HELPER', str(helper))
    monkeypatch.setenv('JRC_LOCAL_ANALYSIS_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('DATABASE_URL', 'postgresql://analysis@db.test/jobs')
    assert supervisor.main([]) == 127
    assert not marker.exists()
    assert status(tmp_path)['failure'] == 'codex_' + mode
