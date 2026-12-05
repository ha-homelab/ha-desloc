"""Platform branches of the session-capture helper; synthetic processes only.

``scripts/capture.py`` runs on macOS, Linux and Windows. Its virtualenv script
lookup and its process check differ per platform, so these tests drive both
branches with a stubbed ``mimic`` module and never start a proxy.
"""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "capture.py"


@pytest.fixture(scope="module")
def capture():
    """Load the helper with a stub mimic; the test environment needs no capture tools."""
    stubs = {name: ModuleType(name) for name in ("mimic", "mimic.sources", "mimic.sources.mitm")}
    stubs["mimic.sources.mitm"].Mitm = object
    stubs["mimic.sources.mitm"].hosts = lambda flows: []
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("desloc_capture_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


def test_posix_venv_script_prefers_the_active_environment(capture, tmp_path):
    script = tmp_path / "bin" / "mitmweb"
    script.parent.mkdir()
    script.write_text("")
    with patch.object(capture, "os", SimpleNamespace(name="posix")), \
            patch.object(capture, "sys", SimpleNamespace(executable=str(tmp_path / "bin" / "python"))):
        assert capture.venv_script("mitmweb") == script


def test_posix_venv_script_falls_back_to_the_repository_venv(capture):
    with patch.object(capture, "os", SimpleNamespace(name="posix")), \
            patch.object(capture, "sys", SimpleNamespace(executable="/usr/bin/python3")):
        assert capture.venv_script("mimic") == capture.ROOT / ".venv" / "bin" / "mimic"


def test_windows_venv_script_uses_scripts_and_exe_suffix(capture, tmp_path):
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    (scripts / "mitmweb.exe").write_text("")
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture, "sys", SimpleNamespace(executable=str(scripts / "python.exe"))):
        assert capture.venv_script("mitmweb") == scripts / "mitmweb.exe"


def test_windows_venv_script_falls_back_to_the_repository_scripts(capture):
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture, "sys", SimpleNamespace(executable="C:/Python312/python.exe")):
        assert capture.venv_script("mitmweb") == capture.ROOT / ".venv" / "Scripts" / "mitmweb.exe"


def test_windows_process_command_reads_the_command_line(capture):
    completed = SimpleNamespace(returncode=0, stderr="",
                               stdout=' "C:\\venv\\Scripts\\mitmweb.exe" --set confdir=C:\\p\n')
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture.subprocess, "run", return_value=completed) as run:
        assert capture.process_command(4242) == '"C:\\venv\\Scripts\\mitmweb.exe" --set confdir=C:\\p'
    command = run.call_args.args[0]
    assert command[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
    assert "Get-CimInstance Win32_Process" in command[4]
    assert "ProcessId=4242" in command[4]


@pytest.mark.skipif(os.name != "posix", reason="the ps command is POSIX-only")
def test_posix_process_command_identifies_the_running_process(capture):
    assert "python" in capture.process_command(os.getpid()).lower()


@pytest.mark.skipif(os.name != "posix", reason="the ps command is POSIX-only")
def test_an_unused_pid_is_reported_as_not_running(capture):
    assert capture.process_command(2**31 - 1) is None


@pytest.mark.skipif(os.name != "nt", reason="PowerShell and taskkill are Windows-only")
def test_windows_process_control_with_a_real_child(capture):
    """Run the real PowerShell query and taskkill; the other tests mock them."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        command = capture.process_command(child.pid)
        assert command and "python" in command.lower()
        capture.terminate(child.pid)
        child.wait(timeout=30)
        for _ in range(20):
            if capture.process_command(child.pid) is None:
                break
            time.sleep(0.25)
        else:
            raise AssertionError("a stopped process is still reported as running")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)


def test_a_failed_inspection_refuses_to_signal(capture):
    failure = SimpleNamespace(returncode=1, stdout="", stderr="Access denied")
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture.subprocess, "run", return_value=failure):
        with pytest.raises(RuntimeError, match="refusing to signal"):
            capture.process_command(4242)


def test_a_finished_posix_process_is_reported_as_not_running(capture):
    missing = SimpleNamespace(returncode=1, stdout="", stderr="")
    with patch.object(capture, "os", SimpleNamespace(name="posix")), \
            patch.object(capture.subprocess, "run", return_value=missing):
        assert capture.process_command(4242) is None


def test_a_missing_inspection_tool_refuses_to_signal(capture):
    with patch.object(capture, "os", SimpleNamespace(name="posix")), \
            patch.object(capture.subprocess, "run", side_effect=FileNotFoundError("ps")):
        with pytest.raises(RuntimeError, match="refusing to signal"):
            capture.process_command(4242)


def test_windows_termination_uses_taskkill(capture):
    completed = SimpleNamespace(returncode=0, stdout="", stderr="")
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture.subprocess, "run", return_value=completed) as run:
        capture.terminate(4242)
    assert run.call_args.args[0] == ["taskkill", "/PID", "4242", "/T", "/F"]


def test_a_failed_windows_termination_is_reported(capture):
    failure = SimpleNamespace(returncode=1, stdout="", stderr="denied")
    with patch.object(capture, "os", SimpleNamespace(name="nt")), \
            patch.object(capture.subprocess, "run", return_value=failure):
        with pytest.raises(RuntimeError, match="Unable to stop"):
            capture.terminate(4242)


def test_posix_termination_sends_sigterm(capture):
    signalled = []
    with patch.object(capture, "os", SimpleNamespace(name="posix",
                                                     kill=lambda pid, sig: signalled.append((pid, sig)))):
        capture.terminate(4242)
    assert signalled == [(4242, signal.SIGTERM)]


def prepare_state(capture, tmp_path, monkeypatch, command):
    """Point stop() at synthetic state and record which PIDs it would signal."""
    state = tmp_path / "capture-state.json"
    state.write_text(json.dumps({"pid": 4242, "ip": "192.0.2.10",
                                 "url": "http://127.0.0.1:18081", "token": "test-token"}))
    monkeypatch.setattr(capture, "STATE", state)
    monkeypatch.setattr(capture, "PRIVATE", tmp_path)
    monkeypatch.setattr(capture, "process_command", lambda pid: command)
    stopped = []
    monkeypatch.setattr(capture, "terminate", lambda pid: stopped.append(pid))
    return stopped


def test_stop_refuses_a_reused_pid(capture, tmp_path, monkeypatch):
    stopped = prepare_state(capture, tmp_path, monkeypatch, "/usr/bin/other --serve")
    with pytest.raises(RuntimeError, match="PID identity changed"):
        capture.stop()
    assert stopped == []


def test_stop_terminates_the_verified_proxy(capture, tmp_path, monkeypatch):
    expected = f"{capture.venv_script('mitmweb')} --set confdir={tmp_path / 'mitmproxy'}"
    stopped = prepare_state(capture, tmp_path, monkeypatch, expected)
    capture.stop()
    assert stopped == [4242]


def test_stop_ignores_a_finished_proxy(capture, tmp_path, monkeypatch):
    stopped = prepare_state(capture, tmp_path, monkeypatch, None)
    capture.stop()
    assert stopped == []
