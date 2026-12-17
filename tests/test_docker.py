"""End-to-end against a real container. Skipped when Docker isn't available."""

import shutil
import subprocess

import pytest

from host.sandbox import DockerSandbox, ReverseDockerSandbox

docker_ok = shutil.which("docker") and subprocess.run(
    ["docker", "info"], capture_output=True).returncode == 0
pytestmark = pytest.mark.skipif(not docker_ok, reason="Docker daemon not available")


def test_container_is_unprivileged_and_isolated():
    with DockerSandbox() as sb:
        assert sb.exec("whoami").output.strip() == "agent"
        assert "CapEff:\t0000000000000000" in sb.exec("grep CapEff /proc/self/status").output
        sb.exec("cd /tmp && export A=1")
        assert sb.exec('pwd; echo $A').output.split() == ["/tmp", "1"]


def test_no_network_mode_blocks_egress():
    with DockerSandbox(build=False, allow_network=False) as sb:
        r = sb.exec("curl -sS -m 5 https://pypi.org -o /dev/null", timeout=15)
        assert r.exit_code != 0


def test_reverse_container_dials_back_and_runs_commands():
    with ReverseDockerSandbox(build=False) as client:
        assert client.ping() is True
        assert client.exec("whoami").output.strip() == "agent"
        client.write_file("r.txt", b"reverse")
        assert client.read_file("r.txt") == b"reverse"
