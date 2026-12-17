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
