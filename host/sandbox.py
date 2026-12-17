"""Host-side handles to a running sandbox.

`SandboxClient` speaks agentd's HTTP protocol. `DockerSandbox` starts a
hardened container and gives you a client for it. `LocalSandbox` runs agentd
as a plain subprocess on this machine, for development without Docker; it
provides NO isolation.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTD_PATH = REPO_ROOT / "sandbox" / "agentd.py"
DOCKERFILE = REPO_ROOT / "sandbox" / "Dockerfile"


class SandboxError(RuntimeError):
    pass


@dataclass
class ExecResult:
    output: str
    exit_code: int | None
    timed_out: bool
    truncated: bool
    duration_ms: int
    shell_restarted: bool

    def for_model(self) -> str:
        """Render the result as the text the model reads in its tool_result."""
        parts = [self.output.rstrip("\n") or "(no output)"]
        if self.timed_out:
            parts.append("[command timed out; the shell was restarted, so cwd and env were reset]")
        elif self.shell_restarted:
            parts.append("[the shell exited and was restarted; cwd and env were reset]")
        if self.exit_code not in (0, None):
            parts.append(f"[exit code: {self.exit_code}]")
        return "\n".join(parts)


class SandboxClient:
    def __init__(self, base_url: str, token: str | None):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _request(self, method: str, path: str, body: bytes | None = None,
                 timeout: float = 30.0, content_type: str = "application/json") -> bytes:
        req = urllib.request.Request(self.base_url + path, data=body, method=method)
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if body is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise SandboxError(f"agentd {method} {path} -> {e.code}: {e.read().decode(errors='replace')}") from e
        except (urllib.error.URLError, OSError) as e:
            raise SandboxError(f"cannot reach agentd at {self.base_url}: {e}") from e

    def health(self) -> bool:
        try:
            return json.loads(self._request("GET", "/health", timeout=2)).get("ok") is True
        except SandboxError:
            return False

    def wait_ready(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.health():
                return
            time.sleep(0.2)
        raise SandboxError(f"agentd at {self.base_url} did not become ready in {timeout}s")

    def exec(self, command: str, timeout: float = 120.0) -> ExecResult:
        body = json.dumps({"command": command, "timeout": timeout}).encode()
        # HTTP timeout = command timeout + slack for the response itself
        data = json.loads(self._request("POST", "/exec", body, timeout=timeout + 15))
        return ExecResult(**data)

    def restart(self) -> None:
        self._request("POST", "/restart", b"{}")

    def read_file(self, path: str) -> bytes:
        return self._request("GET", f"/files?path={quote(path)}", timeout=60)

    def write_file(self, path: str, data: bytes) -> None:
        self._request("PUT", f"/files?path={quote(path)}", data, timeout=60,
                      content_type="application/octet-stream")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class DockerSandbox:
    """One container per agent run, removed when the `with` block exits.

    Hardening defaults: all capabilities dropped, no-new-privileges, CPU /
    memory / PID limits, agentd's port bound to 127.0.0.1 only.

    `allow_network=False` puts the container on an internal Docker network
    with no route out. Docker cannot publish ports from such a network, so
    the host talks to the container's own IP instead; that works with Docker
    on Linux, not with Docker Desktop on macOS/Windows.
    """

    def __init__(self, image: str = "llm-sandbox:latest", *, cpus: str = "1",
                 memory: str = "1g", pids: int = 256, allow_network: bool = True,
                 build: bool = True):
        self.image = image
        self.cpus, self.memory, self.pids = cpus, memory, pids
        self.allow_network = allow_network
        self.build = build
        self.container_id: str | None = None
        self.client: SandboxClient | None = None

    def __enter__(self) -> SandboxClient:
        if self.build:
            subprocess.run(["docker", "build", "-q", "-f", str(DOCKERFILE), "-t", self.image,
                            str(REPO_ROOT)], check=True, stdout=subprocess.DEVNULL)
        token = secrets.token_urlsafe(32)
        cmd = [
            "docker", "run", "-d", "--rm",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", self.cpus, "--memory", self.memory, "--pids-limit", str(self.pids),
            "-e", f"AGENTD_TOKEN={token}",
        ]
        if self.allow_network:
            cmd += ["-p", "127.0.0.1::2024"]
        else:
            subprocess.run(["docker", "network", "create", "--internal", "llm-sandbox-internal"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cmd += ["--network", "llm-sandbox-internal"]
        cmd.append(self.image)
        self.container_id = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()
        try:
            if self.allow_network:
                port_line = subprocess.run(["docker", "port", self.container_id, "2024/tcp"],
                                           check=True, capture_output=True, text=True).stdout.splitlines()[0]
                base_url = f"http://127.0.0.1:{port_line.rsplit(':', 1)[1]}"
            else:
                ip = subprocess.run(
                    ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                     self.container_id], check=True, capture_output=True, text=True).stdout.strip()
                base_url = f"http://{ip}:2024"
            self.client = SandboxClient(base_url, token)
            self.client.wait_ready()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self.client

    def __exit__(self, *exc) -> None:
        if self.container_id:
            subprocess.run(["docker", "rm", "-f", self.container_id],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.container_id = None


class ReverseDockerSandbox:
    """Like DockerSandbox, but the container DIALS BACK to a listener on this
    host instead of exposing a port. Use when the container can't be reached
    directly. Yields a client with the same interface as SandboxClient.

    The listener must bind an address the container can reach (the Docker
    bridge gateway, not loopback), so without TLS it needs `insecure_plaintext`
    — acceptable for a container on this host's own bridge. Pass the cert paths
    from scripts/gen_certs.sh to encrypt instead.
    """

    def __init__(self, image: str = "llm-sandbox:latest", *, memory: str = "1g",
                 pids: int = 256, accept_timeout: float = 30.0, build: bool = True,
                 tls_cert_dir: str | None = None):
        # tls_cert_dir, if given, holds server.{crt,key} and client.{crt,key}
        # from scripts/gen_certs.sh. It is mounted read-only into the container.
        self.image, self.memory, self.pids = image, memory, pids
        self.accept_timeout, self.build = accept_timeout, build
        self.tls_cert_dir = Path(tls_cert_dir).resolve() if tls_cert_dir else None
        self.container_id: str | None = None
        self._listener = None
        self._mount_dir: str | None = None

    def __enter__(self):
        # Imported here so host.sandbox has no hard dependency on the reverse stack.
        from .reverse import ReverseListener
        if self.build:
            subprocess.run(["docker", "build", "-q", "-f", str(DOCKERFILE), "-t", self.image,
                            str(REPO_ROOT)], check=True, stdout=subprocess.DEVNULL)
        token = secrets.token_urlsafe(32)
        d = self.tls_cert_dir
        self._listener = ReverseListener(
            token, host="0.0.0.0", port=0, insecure_plaintext=d is None,
            tls_certfile=str(d / "server.crt") if d else None,
            tls_keyfile=str(d / "server.key") if d else None,
            tls_client_cert=str(d / "client.crt") if d else None)
        self._listener.__enter__()

        reverse_cmd = ["python3", "/opt/agentd/agentd.py", "--reverse",
                       f"host.docker.internal:{self._listener.port}", "--workdir", "/workspace"]
        mounts = []
        if d is not None:
            # Copy only the three files the dialer needs (not server.key) into a
            # temp dir the container's unprivileged user can read, and mount that.
            self._mount_dir = tempfile.mkdtemp(prefix="llm-sandbox-certs-")
            os.chmod(self._mount_dir, 0o755)  # the container user must traverse it
            for name in ("server.crt", "client.crt", "client.key"):
                dst = Path(self._mount_dir) / name
                shutil.copyfile(d / name, dst)
                os.chmod(dst, 0o644)
            mounts = ["-v", f"{self._mount_dir}:/certs:ro"]
            reverse_cmd += ["--tls-server-cert", "/certs/server.crt",
                            "--tls-cert", "/certs/client.crt", "--tls-key", "/certs/client.key"]
        cmd = [
            "docker", "run", "-d", "--rm",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", self.memory, "--pids-limit", str(self.pids),
            "--add-host", "host.docker.internal:host-gateway",
            "-e", f"AGENTD_TOKEN={token}", *mounts,
            self.image, *reverse_cmd,
        ]
        self.container_id = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()
        try:
            return self._listener.accept(timeout=self.accept_timeout)
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc) -> None:
        if self.container_id:
            subprocess.run(["docker", "rm", "-f", self.container_id],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.container_id = None
        if self._listener:
            self._listener.__exit__(*exc)
            self._listener = None
        if self._mount_dir:
            shutil.rmtree(self._mount_dir, ignore_errors=True)
            self._mount_dir = None


class LocalSandbox:
    """agentd as a local subprocess. For development and tests only:
    commands run directly on THIS machine, with your user's permissions."""

    def __init__(self, workdir: str | Path):
        self.workdir = Path(workdir)
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> SandboxClient:
        token = secrets.token_urlsafe(32)
        port = _free_port()
        self.proc = subprocess.Popen(
            [sys.executable, str(AGENTD_PATH), "--host", "127.0.0.1", "--port", str(port),
             "--workdir", str(self.workdir)],
            env={"AGENTD_TOKEN": token, "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.workdir)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        client = SandboxClient(f"http://127.0.0.1:{port}", token)
        try:
            client.wait_ready(10)
        except Exception:
            self.__exit__()
            raise
        return client

    def __exit__(self, *exc) -> None:
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=5)
            self.proc = None
