"""Reverse-connection transport: run the listener (PC) and the dialer
(container-side serve_reverse) in one process, over a real loopback socket."""

import secrets
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "sandbox"))
import agentd  # noqa: E402  (the container-side daemon)

from common.wire import AuthError  # noqa: E402
from host.reverse import ReverseListener  # noqa: E402
from host.sandbox import SandboxError  # noqa: E402


class Dialer:
    """Runs serve_reverse in a thread, like agentd inside a container would."""

    def __init__(self, host, port, token, workdir, retry=False):
        self.args = (host, port, token, Path(workdir))
        self.retry = retry
        self.stop = threading.Event()
        self.thread = None
        self.error = None

    def start(self):
        def run():
            try:
                agentd.serve_reverse(*self.args, retry=self.retry, stop_event=self.stop,
                                     connect_timeout=5.0)
            except Exception as e:  # noqa: BLE001 - captured for the test to assert on
                self.error = e
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)


@pytest.fixture()
def connected(tmp_path):
    token = secrets.token_urlsafe(16)
    with ReverseListener(token, host="127.0.0.1", port=0) as listener:
        dialer = Dialer("127.0.0.1", listener.port, token, tmp_path)
        dialer.start()
        client = listener.accept(timeout=10)
        try:
            yield client, dialer, tmp_path
        finally:
            client.close()
            dialer.close()


def test_handshake_then_exec(connected):
    client, _, _ = connected
    assert client.ping() is True
    r = client.exec("echo reverse works")
    assert r.exit_code == 0 and "reverse works" in r.output


def test_shell_state_persists_over_reverse_link(connected):
    client, _, tmp_path = connected
    client.exec("mkdir -p d && cd d && export K=v")
    r = client.exec('pwd; echo $K')
    assert r.output.strip().splitlines() == [str(tmp_path / "d"), "v"]


def test_restart_resets_state(connected):
    client, _, _ = connected
    client.exec("export K=v")
    client.restart()
    assert client.exec("echo [$K]").output.strip() == "[]"


def test_file_roundtrip_and_path_escape(connected):
    client, _, _ = connected
    client.write_file("sub/a.txt", b"payload")
    assert client.exec("cat sub/a.txt").output == "payload"
    assert client.read_file("sub/a.txt") == b"payload"
    with pytest.raises(SandboxError, match="workspace"):
        client.read_file("../../etc/hostname")


def test_timeout_is_reported_over_the_link(connected):
    client, _, _ = connected
    r = client.exec("sleep 30", timeout=1)
    assert r.timed_out and r.shell_restarted
    assert client.exec("echo alive").output.strip() == "alive"


def test_wrong_token_is_rejected(tmp_path):
    token = secrets.token_urlsafe(16)
    with ReverseListener(token, host="127.0.0.1", port=0) as listener:
        bad = Dialer("127.0.0.1", listener.port, "not-the-token", tmp_path)
        bad.start()
        with pytest.raises(SandboxError, match="within 2s"):
            listener.accept(timeout=2)
        bad.close()
        assert isinstance(bad.error, AuthError)  # the dialer also rejects the bad exchange


def test_plaintext_refused_on_non_loopback_bind():
    token = secrets.token_urlsafe(16)
    with pytest.raises(SandboxError, match="without TLS"):
        ReverseListener(token, host="0.0.0.0", port=0)
    # explicit opt-out is allowed
    with ReverseListener(token, host="0.0.0.0", port=0, insecure_plaintext=True):
        pass
