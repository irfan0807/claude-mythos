"""Tests for agentd + the host client, using LocalSandbox (no Docker needed)."""

import pytest

from host.sandbox import LocalSandbox, SandboxClient, SandboxError


@pytest.fixture()
def sandbox(tmp_path):
    with LocalSandbox(tmp_path) as client:
        yield client


def test_runs_command_and_returns_output(sandbox):
    r = sandbox.exec("echo hello; echo oops >&2")
    assert r.exit_code == 0
    assert "hello" in r.output and "oops" in r.output


def test_exit_code_is_reported(sandbox):
    r = sandbox.exec("false")
    assert r.exit_code == 1
    assert "[exit code: 1]" in r.for_model()


def test_shell_state_persists_between_commands(sandbox, tmp_path):
    sandbox.exec("mkdir -p sub && cd sub && export GREETING=hi")
    r = sandbox.exec('pwd; echo "$GREETING"')
    assert r.output.strip().splitlines() == [str(tmp_path / "sub"), "hi"]


def test_restart_resets_state(sandbox):
    sandbox.exec("export X=1")
    sandbox.restart()
    assert sandbox.exec('echo "[$X]"').output.strip() == "[]"


def test_timeout_kills_command_and_restarts_shell(sandbox):
    r = sandbox.exec("echo started; sleep 30", timeout=1)
    assert r.timed_out and r.shell_restarted and r.exit_code is None
    assert "started" in r.output
    assert sandbox.exec("echo alive").output.strip() == "alive"


def test_exit_in_command_restarts_shell(sandbox):
    r = sandbox.exec("echo bye; exit 3")
    assert r.exit_code == 3 and r.shell_restarted
    assert sandbox.exec("echo back").output.strip() == "back"


def test_stdin_reading_command_does_not_hang(sandbox):
    r = sandbox.exec("cat", timeout=5)
    assert not r.timed_out and r.exit_code == 0


def test_syntax_error_is_rejected_fast(sandbox):
    r = sandbox.exec("echo 'unclosed", timeout=5)
    assert r.exit_code == 2 and not r.timed_out


def test_large_output_is_truncated_in_the_middle(sandbox):
    r = sandbox.exec("seq 1 100000")
    assert r.truncated
    assert r.output.startswith("1\n2\n") and r.output.rstrip().endswith("100000")
    assert "elided" in r.output


def test_file_roundtrip_and_path_escape_blocked(sandbox):
    sandbox.write_file("data/in.txt", b"abc")
    assert sandbox.exec("cat data/in.txt").output == "abc"
    assert sandbox.read_file("data/in.txt") == b"abc"
    with pytest.raises(SandboxError, match="400"):
        sandbox.read_file("../../etc/passwd")


def test_requests_without_token_are_rejected(sandbox):
    anon = SandboxClient(sandbox.base_url, token=None)
    with pytest.raises(SandboxError, match="401"):
        anon.exec("echo no")


def test_token_is_not_visible_to_commands(sandbox):
    assert "AGENTD_TOKEN" not in sandbox.exec("env").output
