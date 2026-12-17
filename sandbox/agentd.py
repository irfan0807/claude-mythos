"""agentd: the process that runs *inside* the sandbox container.

It plays the role that `process_api` plays in a Claude Code cloud VM: it
listens on a port, accepts commands from the host-side harness, runs them in
a persistent bash session, and returns stdout/stderr + exit code as JSON.

Standard library only, so the container image stays tiny.

Endpoints (all require `Authorization: Bearer $AGENTD_TOKEN`):
    GET  /health                -> {"ok": true}
    POST /exec   {"command", "timeout"?}
                                -> {"output", "exit_code", "timed_out",
                                    "truncated", "duration_ms", "shell_restarted"}
    POST /restart               -> {"ok": true}
    GET  /files?path=rel/path   -> raw bytes of a file under the workspace
    PUT  /files?path=rel/path   -> writes the request body to that file
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import select
import signal
import subprocess
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEFAULT_TIMEOUT_S = 120.0
MAX_TIMEOUT_S = 1800.0
# Output returned to the model is capped; the middle is elided so both the
# start (usually the command echo / first error) and the end (usually the
# final error or result) survive.
MAX_OUTPUT_CHARS = 30_000
# Hard cap on what we buffer while waiting for the end marker.
MAX_BUFFER_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def safe_join(workdir: Path, rel: str) -> Path | None:
    """Resolve `rel` under `workdir`, or None if it escapes (path traversal)."""
    if not rel:
        return None
    target = (workdir / rel).resolve()
    return target if target.is_relative_to(workdir.resolve()) else None


class ShellSession:
    """A long-lived bash process. `cd`, `export`, venvs etc. persist between
    commands, which is what the Anthropic bash tool expects."""

    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.proc: subprocess.Popen[bytes] | None = None
        self.lock = threading.Lock()
        self._start()

    def _start(self) -> None:
        self.proc = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # interleave stderr with stdout, like a terminal
            cwd=self.workdir,
            env={**os.environ, "PS1": "", "PS2": "", "TERM": "dumb", "PAGER": "cat"},
            start_new_session=True,  # own process group, so a timeout can kill children too
        )
        assert self.proc.stdout is not None
        os.set_blocking(self.proc.stdout.fileno(), False)

    def _kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait(timeout=5)

    def restart(self) -> None:
        with self.lock:
            self._kill()
            self._start()

    def run(self, command: str, timeout: float) -> dict:
        timeout = max(1.0, min(float(timeout), MAX_TIMEOUT_S))
        # Reject syntax errors up front: an unclosed quote or brace would
        # otherwise leave bash waiting for more input until the timeout.
        check = subprocess.run(
            ["/bin/bash", "-n", "-c", command], capture_output=True, text=True
        )
        if check.returncode != 0:
            return {
                "output": check.stderr.strip() or "bash: syntax error",
                "exit_code": 2,
                "timed_out": False,
                "truncated": False,
                "duration_ms": 0,
                "shell_restarted": False,
            }

        with self.lock:
            return self._run_locked(command, timeout)

    def _run_locked(self, command: str, timeout: float) -> dict:
        assert self.proc and self.proc.stdin and self.proc.stdout
        restarted = False
        if self.proc.poll() is not None:  # a previous `exit` killed the shell
            self._start()
            restarted = True

        marker = f"__AGENTD_DONE_{uuid.uuid4().hex}__"
        # stdin comes from /dev/null so a command that reads stdin cannot
        # swallow the end marker we write after it.
        script = (
            "{\n" + command + "\n} </dev/null\n"
            f"__agentd_rc=$?; printf '\\n{marker}:%s\\n' \"$__agentd_rc\"\n"
        )
        started = time.monotonic()
        try:
            self.proc.stdin.write(script.encode())
            self.proc.stdin.flush()
        except BrokenPipeError:
            self._start()
            return self._run_locked(command, timeout)

        buf = bytearray()
        marker_b = f"\n{marker}:".encode()
        fd = self.proc.stdout.fileno()
        deadline = started + timeout
        exit_code: int | None = None
        timed_out = False
        shell_died = False

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.5))
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:  # EOF: the shell exited (e.g. the command ran `exit`)
                    shell_died = True
                    break
                if len(buf) < MAX_BUFFER_BYTES:
                    buf.extend(chunk)
                idx = buf.find(marker_b)
                if idx != -1:
                    tail = buf[idx + len(marker_b):]
                    nl = tail.find(b"\n")
                    if nl != -1:
                        exit_code = int(tail[:nl] or b"0")
                        del buf[idx:]
                        break
            elif self.proc.poll() is not None:
                shell_died = True
                break

        if timed_out or shell_died:
            if shell_died:
                exit_code = self.proc.wait()
            self._kill()
            self._start()
            restarted = True

        text = buf.decode("utf-8", errors="replace")
        truncated = len(text) > MAX_OUTPUT_CHARS
        if truncated:
            half = MAX_OUTPUT_CHARS // 2
            elided = len(text) - MAX_OUTPUT_CHARS
            text = f"{text[:half]}\n\n... [{elided} characters elided] ...\n\n{text[-half:]}"

        return {
            "output": text,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "truncated": truncated,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "shell_restarted": restarted,
        }


def make_handler(shell: ShellSession, token: str | None, workdir: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = "agentd/1.0"

        def log_message(self, fmt, *args):  # one line per request on stderr
            print(f"[agentd] {self.address_string()} {fmt % args}", flush=True)

        # --- helpers -------------------------------------------------------
        def _authorized(self) -> bool:
            if token is None:
                return True
            got = self.headers.get("Authorization", "")
            ok = hmac.compare_digest(got.encode(), f"Bearer {token}".encode())
            if not ok:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return ok

        def _json(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self, limit: int) -> bytes | None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body too large"})
                return None
            return self.rfile.read(length)

        def _resolve(self) -> Path | None:
            qs = parse_qs(urlparse(self.path).query)
            target = safe_join(workdir, (qs.get("path") or [""])[0])
            if target is None:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "path must be inside the workspace"})
            return target

        # --- routes --------------------------------------------------------
        def do_GET(self):
            if not self._authorized():
                return
            route = urlparse(self.path).path
            if route == "/health":
                self._json(HTTPStatus.OK, {"ok": True})
            elif route == "/files":
                target = self._resolve()
                if target is None:
                    return
                if not target.is_file():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "no such file"})
                    return
                data = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_PUT(self):
            if not self._authorized():
                return
            if urlparse(self.path).path != "/files":
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            target = self._resolve()
            if target is None:
                return
            body = self._read_body(MAX_UPLOAD_BYTES)
            if body is None:
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            self._json(HTTPStatus.OK, {"ok": True, "bytes": len(body)})

        def do_POST(self):
            if not self._authorized():
                return
            route = urlparse(self.path).path
            if route == "/restart":
                shell.restart()
                self._json(HTTPStatus.OK, {"ok": True})
                return
            if route != "/exec":
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            raw = self._read_body(1024 * 1024)
            if raw is None:
                return
            try:
                req = json.loads(raw or b"{}")
                command = req["command"]
                if not isinstance(command, str) or not command.strip():
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "body must be {\"command\": \"...\"}"})
                return
            result = shell.run(command, req.get("timeout", DEFAULT_TIMEOUT_S))
            self._json(HTTPStatus.OK, result)

    return Handler


# --------------------------------------------------------------------------
# Reverse connection: dial OUT to the controller and serve the same ops over
# a length-prefixed JSON socket. For when the container can't be reached
# directly (NAT, no published ports).
# --------------------------------------------------------------------------

def dispatch(op: str, req: dict, shell: ShellSession, workdir: Path) -> dict:
    """Execute one request and return the response payload (without id/type)."""
    import base64
    if op == "ping":
        return {"ok": True, "result": {"pong": True}}
    if op == "restart":
        shell.restart()
        return {"ok": True, "result": {}}
    if op == "exec":
        command = req.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"ok": False, "error": "exec needs a non-empty 'command'"}
        return {"ok": True, "result": shell.run(command, req.get("timeout", DEFAULT_TIMEOUT_S))}
    if op in ("read_file", "write_file"):
        target = safe_join(workdir, req.get("path", ""))
        if target is None:
            return {"ok": False, "error": "path must be inside the workspace"}
        if op == "read_file":
            if not target.is_file():
                return {"ok": False, "error": "no such file"}
            return {"ok": True, "result": {"data_b64": base64.b64encode(target.read_bytes()).decode()}}
        data = base64.b64decode(req.get("data_b64", ""))
        if len(data) > MAX_UPLOAD_BYTES:
            return {"ok": False, "error": "file too large"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"ok": True, "result": {"bytes": len(data)}}
    return {"ok": False, "error": f"unknown op: {op}"}


def _serve_one_connection(sock, shell: ShellSession, workdir: Path) -> None:
    from common import wire
    while True:
        try:
            req = wire.recv_msg(sock)
        except wire.ConnectionClosed:
            return
        if not isinstance(req, dict) or req.get("type") != "req":
            wire.send_msg(sock, {"type": "resp", "id": req.get("id") if isinstance(req, dict) else None,
                                 "ok": False, "error": "expected a req frame"})
            continue
        resp = dispatch(req.get("op", ""), req, shell, workdir)
        wire.send_msg(sock, {"type": "resp", "id": req.get("id"), **resp})


def serve_reverse(host: str, port: int, token: str, workdir: Path, *,
                  tls_server_cert: str | None = None, tls_certfile: str | None = None,
                  tls_keyfile: str | None = None, retry: bool = True,
                  connect_timeout: float = 15.0, max_backoff: float = 30.0,
                  stop_event: "threading.Event | None" = None) -> None:
    import socket as _socket
    from common import wire

    tls_ctx = None
    if tls_server_cert and tls_certfile and tls_keyfile:
        from common.tls import client_context
        tls_ctx = client_context(tls_server_cert, tls_certfile, tls_keyfile)

    shell = ShellSession(workdir)
    backoff = 1.0
    while stop_event is None or not stop_event.is_set():
        try:
            print(f"[agentd] dialing controller at {host}:{port}", flush=True)
            raw = _socket.create_connection((host, port), timeout=connect_timeout)
            raw.setsockopt(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE, 1)
            sock = tls_ctx.wrap_socket(raw, server_hostname=host) if tls_ctx else raw
            sock.settimeout(None)
            wire.client_handshake(sock, token)
            print("[agentd] connected and authenticated; serving commands", flush=True)
            backoff = 1.0  # reset after a successful connection
            _serve_one_connection(sock, shell, workdir)
            print("[agentd] controller closed the connection", flush=True)
        except wire.AuthError as e:
            # A token/version mismatch won't fix itself by retrying.
            print(f"[agentd] handshake refused, not retrying: {e}", flush=True)
            shell._kill()
            raise
        except (OSError, wire.WireError) as e:
            print(f"[agentd] connection failed: {e}", flush=True)
        if not retry:
            break
        if stop_event is not None and stop_event.wait(backoff):
            break
        elif stop_event is None:
            time.sleep(backoff)
        backoff = min(backoff * 2, max_backoff)
    shell._kill()


def main() -> None:
    ap = argparse.ArgumentParser(description="Command execution daemon for an LLM sandbox")
    ap.add_argument("--host", default="0.0.0.0", help="HTTP mode: address to listen on")
    ap.add_argument("--port", type=int, default=2024, help="HTTP mode: port to listen on")
    ap.add_argument("--workdir", default=os.environ.get("AGENTD_WORKDIR", "/workspace"))
    ap.add_argument("--insecure-no-auth", action="store_true",
                    help="HTTP mode: skip the bearer token check (local testing only)")
    ap.add_argument("--reverse", metavar="HOST:PORT",
                    help="reverse mode: dial out to this controller instead of listening")
    ap.add_argument("--no-retry", action="store_true", help="reverse mode: don't reconnect on drop")
    ap.add_argument("--tls-server-cert", help="reverse mode: controller cert to trust (enables TLS)")
    ap.add_argument("--tls-cert", help="reverse mode: our client certificate")
    ap.add_argument("--tls-key", help="reverse mode: our client private key")
    args = ap.parse_args()

    token = os.environ.pop("AGENTD_TOKEN", None)  # pop: commands must not see it
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if args.reverse:
        if not token:
            raise SystemExit("AGENTD_TOKEN must be set for reverse mode")
        host, _, port = args.reverse.rpartition(":")
        if not host or not port.isdigit():
            raise SystemExit("--reverse must be HOST:PORT")
        serve_reverse(host, int(port), token, workdir, retry=not args.no_retry,
                      tls_server_cert=args.tls_server_cert,
                      tls_certfile=args.tls_cert, tls_keyfile=args.tls_key)
        return

    if not token and not args.insecure_no_auth:
        raise SystemExit("AGENTD_TOKEN is not set (or pass --insecure-no-auth for local testing)")
    shell = ShellSession(workdir)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(shell, token, workdir))
    print(f"[agentd] listening on {args.host}:{args.port}, workdir={workdir}", flush=True)
    try:
        server.serve_forever()
    finally:
        shell._kill()


if __name__ == "__main__":
    main()
