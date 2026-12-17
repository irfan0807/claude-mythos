# llm-sandbox

Claude sends shell commands to an isolated container, the container runs them,
and Claude reads the output and decides what to do next. It is a small working
copy of the setup a Claude Code cloud session uses.

## Architecture

```
 ┌───────────────────────────── host ─────────────────────────────┐
 │                                                                │
 │  you ──task──▶ host/agent.py  (the harness / agent loop)       │
 │                  │      ▲                                      │
 │   Messages API   │      │ tool_use {"command": "pytest -q"}    │
 │   (Claude)  ◀────┘      │                                      │
 │                  tool_result {"output", "exit code"}           │
 │                  │                                             │
 │                  │ HTTP POST /exec  (Bearer token, 127.0.0.1)  │
 │                  ▼                                             │
 │   ┌──────── Docker container (llm-sandbox image) ──────────┐   │
 │   │ tini ─▶ agentd.py ─▶ persistent /bin/bash  (/workspace) │   │
 │   │ user "agent", all caps dropped, CPU/mem/PID limits,     │   │
 │   │ optional: no network                                    │   │
 │   └─────────────────────────────────────────────────────────┘   │
 │                                                                │
 │  runs/<id>.jsonl  ◀── every event (the "event stream")          │
 └────────────────────────────────────────────────────────────────┘
```

| Piece | File | Counterpart in a Claude Code cloud VM |
|---|---|---|
| Isolation boundary | Docker container, `sandbox/Dockerfile` | Firecracker microVM |
| In-sandbox daemon | `sandbox/agentd.py` | `process_api` (PID 1, listens on port 2024) |
| Harness / agent loop | `host/agent.py` | Claude Code itself |
| Reverse transport (optional) | `common/wire.py`, `host/reverse.py` | container dialing back to a controller |
| Model | Claude via the Messages API, `bash_20250124` tool | the same |
| Results stream | `runs/<id>.jsonl` + console | events flushed to the session ingress, shown in the app |

### One turn, step by step

1. `agent.py` sends the conversation to Claude, with the Anthropic-defined bash
   tool declared.
2. Claude answers with a `tool_use` block: `{"command": "..."}` (or
   `{"restart": true}`).
3. The harness POSTs the command to `agentd` inside the container.
4. `agentd` writes it into a long-lived bash process, followed by a unique end
   marker that carries `$?`. It reads stdout and stderr until the marker comes
   back, or until the timeout. A timeout kills the whole process group and
   starts a fresh shell.
5. `agentd` returns `{output, exit_code, timed_out, truncated, ...}`, and the
   harness turns that into a `tool_result` for Claude.
6. The loop repeats until Claude replies with no tool call (`end_turn`), or
   until the turn cap is reached.

Because the shell is persistent, `cd`, `export` and activated virtualenvs
carry over between commands, which is what the bash tool expects.

## agentd HTTP API

Every request needs `Authorization: Bearer <token>`. The token is generated
for each run and removed from the environment that commands see.

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/health` | | `{"ok": true}` |
| POST | `/exec` | `{"command": str, "timeout": seconds}` | `{"output", "exit_code", "timed_out", "truncated", "duration_ms", "shell_restarted"}` |
| POST | `/restart` | | `{"ok": true}` |
| GET | `/files?path=rel` | | file bytes (paths must stay inside `/workspace`) |
| PUT | `/files?path=rel` | raw bytes | `{"ok": true, "bytes": n}` |

## Run it

```bash
pip install -r requirements.txt
ant auth login            # or: export ANTHROPIC_API_KEY=...

# Isolated (needs Docker; the image builds on first run)
python -m host.agent "Write a Python script that finds primes under 1000, run it, and show the count"

# Options
python -m host.agent "..." --no-network     # container has no route out
python -m host.agent "..." --approve        # confirm each command before it runs
python -m host.agent "..." --effort medium --max-turns 20 --timeout 300

# Without Docker (agentd as a local subprocess: commands run on YOUR machine, no isolation)
python -m host.agent "..." --sandbox local --workdir ./workspace
```

To use it from your own code:

```python
from host.agent import run_agent
from host.sandbox import DockerSandbox

with DockerSandbox() as sandbox:
    result = run_agent("set up a venv and run the tests in /workspace", sandbox)
    print(result.final_text)
    report = sandbox.read_file("report.md")   # fetch files the agent wrote
```

## Reverse connection (container dials back to the PC)

By default the PC dials into the container. When the container can't be reached
directly — it's behind NAT, on another host, or has no published ports — flip
the direction: the container dials **out** to a listener on your PC, and your
LLM drives commands back down that same connection. This is the OPC UA
"ReverseHello" / autossh pattern.

```
          dials out (outbound only)
 container ─────────────────────────▶ PC (listener, where the LLM runs)
  (executes commands)   ◀─────────────  sends commands over the same socket
```

The TCP roles and the application roles are deliberately opposite: the
container is the TCP *client* but the command *executor*; the PC is the TCP
*server* but the command *sender*.

- **Wire protocol** (`common/wire.py`): length-prefixed JSON frames (4-byte
  big-endian length, max-size capped), with a mutual HMAC challenge-response
  handshake so the shared token never crosses the wire and neither side's
  reply can be reflected at the other.
- **Auth is required.** Over loopback, the HMAC handshake alone is enough. The
  listener **refuses** a non-loopback bind without either TLS or an explicit
  `insecure_plaintext=True`, because this channel runs commands in the
  container.
- **TLS** (`common/tls.py`, certs from `scripts/gen_certs.sh`): mutual TLS with
  each side pinning the other's self-signed cert. Encrypts the link and stops a
  MITM.
- **Reconnect:** the dialer retries with exponential backoff and resets after a
  good connection, but stops immediately on an auth/version mismatch.

### Run it

```bash
# Through the harness (starts a container that dials back, then runs the task):
python -m host.agent "build and test the project in /workspace" --sandbox reverse

# Standalone demo, plaintext on the local Docker bridge:
python scripts/reverse_demo.py

# Same demo over mutual TLS:
./scripts/gen_certs.sh            # writes ./certs/{server,client}.{crt,key}
python scripts/reverse_demo.py --tls
```

Start the container yourself (e.g. on another machine) and point it at your PC:

```bash
export AGENTD_TOKEN=<same token the listener uses>
python3 /opt/agentd/agentd.py --reverse YOUR_PC_HOST:9000 \
    --tls-server-cert server.crt --tls-cert client.crt --tls-key client.key
```

From your own code, the reverse client has the same interface as the HTTP one:

```python
from host.reverse import ReverseListener
from host.agent import run_agent

with ReverseListener(token, host="0.0.0.0", port=9000,
                     tls_certfile="certs/server.crt", tls_keyfile="certs/server.key",
                     tls_client_cert="certs/client.crt") as listener:
    client = listener.accept(timeout=120)   # blocks until the container dials in
    run_agent("your task", client)          # the agent loop, unchanged
```

The reverse op protocol (PC → container): `ping`, `exec {command, timeout}`,
`restart`, `read_file {path}`, `write_file {path, data_b64}`.

## Model settings

- Model `claude-opus-5-5`, with `effort` set to `high` (the API default for this model is `medium`).
- Requests are streamed, and only the final message is used, which keeps long turns clear of HTTP timeouts.
- Server-side refusal fallback is on (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`). If a safety classifier declines a turn, the API retries it on a fallback model inside the same call. To turn it off, remove `betas` and `fallbacks` in `run_agent`.
- On a `refusal` or `max_tokens` stop, the loop ends without running any tool call from that turn.

## Security notes

- Commands are untrusted model output. The container is the boundary, so keep
  the hardening flags in `DockerSandbox` (`--cap-drop ALL`,
  `no-new-privileges`, resource limits, non-root user). Use `--no-network`
  unless the task needs the internet.
- Never mount host secrets or your home directory into the container. Copy
  files in with `write_file`.
- For stronger isolation, swap Docker for gVisor (`--runtime=runsc`) or a
  Firecracker microVM. `agentd` runs unchanged in either.
- `--sandbox local` is for development only.
- `--no-network` reaches the container by its IP address. That works with
  Docker on Linux, not with Docker Desktop on macOS or Windows.

## Tests

```bash
python -m pytest -q     # agentd + harness tests; Docker tests are skipped without a daemon
```
