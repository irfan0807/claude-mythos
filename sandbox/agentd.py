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
            rel = (qs.get("path") or [""])[0]
            target = (workdir / rel).resolve()
            if not rel or not target.is_relative_to(workdir.resolve()):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "path must be inside the workspace"})
                return None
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


def main() -> None:
    ap = argparse.ArgumentParser(description="Command execution daemon for an LLM sandbox")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=2024)
    ap.add_argument("--workdir", default=os.environ.get("AGENTD_WORKDIR", "/workspace"))
    ap.add_argument("--insecure-no-auth", action="store_true",
                    help="skip the bearer token check (local testing only)")
    args = ap.parse_args()

    token = os.environ.pop("AGENTD_TOKEN", None)  # pop: commands must not see it
    if not token and not args.insecure_no_auth:
        raise SystemExit("AGENTD_TOKEN is not set (or pass --insecure-no-auth for local testing)")

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    shell = ShellSession(workdir)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(shell, token, workdir))
    print(f"[agentd] listening on {args.host}:{args.port}, workdir={workdir}", flush=True)
    try:
        server.serve_forever()
    finally:
        shell._kill()


if __name__ == "__main__":
    main()
