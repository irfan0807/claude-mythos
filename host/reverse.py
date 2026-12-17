"""Reverse-connection transport (host / PC side).

The container dials out to this listener. Once it connects and the mutual
handshake passes, `ReverseClient` exposes the same surface as the HTTP
`SandboxClient` (exec / restart / read_file / write_file), so the agent loop
in `host/agent.py` runs over it unchanged.

    container (TCP client, executes)  ──dials──▶  PC (TCP server, sends commands)
                                                        │
                                              ReverseListener.accept()
                                                        │
                                                 ReverseClient  ──▶ run_agent(...)
"""

from __future__ import annotations

import base64
import socket
import threading
from typing import Any

from common import wire
from common.tls import server_context

from .sandbox import ExecResult, SandboxError


class ReverseClient:
    """Drives one authenticated reverse connection. Thread-safe: each call
    sends a request and reads its matching response under a lock."""

    def __init__(self, sock: socket.socket, peer: str):
        self._sock = sock
        self.peer = peer
        self._id = 0
        self._lock = threading.Lock()

    def _call(self, op: str, **fields: Any) -> dict:
        with self._lock:
            self._id += 1
            req_id = self._id
            try:
                wire.send_msg(self._sock, {"type": "req", "id": req_id, "op": op, **fields})
                resp = wire.recv_msg(self._sock)
            except wire.WireError as e:
                raise SandboxError(f"reverse connection to {self.peer} failed: {e}") from e
            if not isinstance(resp, dict) or resp.get("id") != req_id:
                raise SandboxError(f"out-of-order reply from {self.peer}: {resp!r}")
            if not resp.get("ok"):
                raise SandboxError(resp.get("error", "unknown error from container"))
            return resp.get("result") or {}

    def ping(self) -> bool:
        try:
            return self._call("ping").get("pong") is True
        except SandboxError:
            return False

    def exec(self, command: str, timeout: float = 120.0) -> ExecResult:
        result = self._call("exec", command=command, timeout=timeout)
        return ExecResult(**result)

    def restart(self) -> None:
        self._call("restart")

    def read_file(self, path: str) -> bytes:
        result = self._call("read_file", path=path)
        return base64.b64decode(result["data_b64"])

    def write_file(self, path: str, data: bytes) -> None:
        self._call("write_file", path=path, data_b64=base64.b64encode(data).decode())

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class ReverseListener:
    """Listens for the container to dial back. Use as a context manager.

    TLS is on when all three cert paths are given; otherwise the channel is
    HMAC-authenticated but unencrypted, which is refused on a non-loopback
    bind unless `insecure_plaintext=True`.
    """

    def __init__(self, token: str, *, host: str = "127.0.0.1", port: int = 9000,
                 tls_certfile: str | None = None, tls_keyfile: str | None = None,
                 tls_client_cert: str | None = None, insecure_plaintext: bool = False):
        self.token = token
        self.host, self.port = host, port
        self._tls = None
        if tls_certfile and tls_keyfile and tls_client_cert:
            self._tls = server_context(tls_certfile, tls_keyfile, tls_client_cert)
        elif not _is_loopback(host) and not insecure_plaintext:
            raise SandboxError(
                f"refusing to listen on {host} without TLS: this channel runs commands "
                "in the container, so bind to 127.0.0.1, enable TLS, or pass "
                "insecure_plaintext=True for a trusted LAN.")
        self._srv: socket.socket | None = None

    def __enter__(self) -> "ReverseListener":
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, self.port))
        self._srv.listen(8)
        self.port = self._srv.getsockname()[1]  # resolve port 0 to the real one
        return self

    def accept(self, timeout: float | None = 120.0) -> ReverseClient:
        """Block until a container connects and authenticates, then return a
        client for it. Connections that fail the handshake are dropped and the
        wait continues until `timeout` elapses."""
        assert self._srv is not None
        import time
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self._srv.settimeout(None if deadline is None else max(0.0, deadline - time.monotonic()))
            try:
                raw, addr = self._srv.accept()
            except socket.timeout:
                raise SandboxError(f"no container connected within {timeout}s") from None
            peer = f"{addr[0]}:{addr[1]}"
            try:
                raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock = self._tls.wrap_socket(raw, server_side=True) if self._tls else raw
                sock.settimeout(None)
                wire.server_handshake(sock, self.token)
                return ReverseClient(sock, peer)
            except (wire.WireError, OSError) as e:
                print(f"[reverse] rejected connection from {peer}: {e}")
                try:
                    raw.close()
                except OSError:
                    pass
                if deadline is not None and time.monotonic() >= deadline:
                    raise SandboxError(f"no container authenticated within {timeout}s") from e

    def __exit__(self, *exc) -> None:
        if self._srv:
            self._srv.close()
            self._srv = None


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")
