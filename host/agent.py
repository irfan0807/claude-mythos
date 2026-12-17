"""The harness: the agent loop that connects Claude to the sandbox.

    user task
       |
       v
    Claude (Messages API) --tool_use{command}--> harness --HTTP /exec--> agentd (in container)
       ^                                            |                       |
       +-------------tool_result{output}------------+<------JSON result-----+

Each step is also written to an event log (JSONL), the equivalent of the
event stream a cloud session flushes to the app that displays it.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

import anthropic

from .sandbox import DockerSandbox, LocalSandbox, ReverseDockerSandbox, SandboxClient, SandboxError

MODEL = "claude-opus-5-5"
# Anthropic-defined bash tool: the model already knows its schema
# ({"command": str} or {"restart": true}); we only declare type + name.
BASH_TOOL = {"type": "bash_20250124", "name": "bash"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_PROMPT = """\
You operate a Linux sandbox through the bash tool. Every command runs in one \
persistent bash session inside an isolated, disposable container, so the \
working directory and environment variables carry over between commands. The \
workspace is /workspace. Commands time out after {timeout} seconds; run long \
jobs in the background and poll them. Output longer than about 30,000 \
characters is cut in the middle, so filter large output (head, tail, grep).

Work until the task is done, checking your results by running them. Then reply \
with a short summary of what you did and what the results were, including any \
part you could not finish."""


# --------------------------------------------------------------------------
# Event log
# --------------------------------------------------------------------------

@dataclass
class EventLog:
    """Writes one JSON object per event to a file and a readable line to the console."""
    path: Path | None = None
    console: TextIO | None = sys.stderr
    session_id: str = field(default_factory=lambda: f"run_{uuid.uuid4().hex[:12]}")
    _fh: TextIO | None = None

    def __post_init__(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a", encoding="utf-8")

    def emit(self, kind: str, **data: Any) -> None:
        event = {"ts": time.time(), "session": self.session_id, "type": kind, **data}
        if self._fh:
            self._fh.write(json.dumps(event, default=str) + "\n")
            self._fh.flush()
        if self.console:
            self.console.write(self._pretty(kind, data))
            self.console.flush()

    @staticmethod
    def _pretty(kind: str, d: dict) -> str:
        if kind == "tool_call":
            return f"\n\033[36m$ {d.get('command') or '<restart shell>'}\033[0m\n"
        if kind == "tool_result":
            out = d["content"]
            if len(out) > 2000:
                out = out[:1000] + "\n...\n" + out[-1000:]
            return f"\033[2m{out}\033[0m\n"
        if kind == "assistant_text":
            return f"\n{d['text']}\n"
        if kind in ("error", "refusal", "max_turns"):
            return f"\n\033[31m[{kind}] {d.get('message', '')}\033[0m\n"
        if kind == "turn":
            return f"\033[2m-- turn {d['turn']} | in {d['input_tokens']} / out {d['output_tokens']} tokens --\033[0m\n"
        return ""

    def close(self) -> None:
        if self._fh:
            self._fh.close()


# --------------------------------------------------------------------------
# Tool execution
# --------------------------------------------------------------------------

Approver = Callable[[str], bool]


def run_bash_tool(sandbox: SandboxClient, tool_input: dict, *, timeout: float,
                  approve: Approver | None) -> tuple[str, bool]:
    """Execute one bash tool call. Returns (content for the model, is_error)."""
    if tool_input.get("restart"):
        sandbox.restart()
        return "The bash session was restarted.", False

    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return "Error: the bash tool needs a non-empty 'command' string.", True
    if approve is not None and not approve(command):
        return "The user declined to run this command.", True
    try:
        result = sandbox.exec(command, timeout=timeout)
    except SandboxError as e:
        return f"Sandbox error: {e}", True
    return result.for_model(), result.timed_out


# --------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------

@dataclass
class AgentResult:
    final_text: str
    stop: str  # "end_turn" | "refusal" | "max_turns" | "max_tokens"
    turns: int
    messages: list


def run_agent(task: str, sandbox: SandboxClient, *, client: anthropic.Anthropic | None = None,
              model: str = MODEL, effort: str = "high", max_turns: int = 40,
              command_timeout: float = 120.0, approve: Approver | None = None,
              log: EventLog | None = None) -> AgentResult:
    client = client or anthropic.Anthropic()
    log = log or EventLog()
    messages: list = [{"role": "user", "content": task}]
    log.emit("session_start", task=task, model=model, effort=effort)

    for turn in range(1, max_turns + 1):
        params = dict(
            model=model,
            max_tokens=64000,
            system=SYSTEM_PROMPT.format(timeout=int(command_timeout)),
            tools=[BASH_TOOL],
            messages=messages,
            output_config={"effort": effort},
            # If a safety classifier declines, the API re-runs the request on a
            # fallback model chosen by refusal category, inside the same call.
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        # Streaming keeps long turns clear of HTTP timeouts; we only need the
        # final message, so collect it with get_final_message().
        with client.beta.messages.stream(**params) as stream:
            response = stream.get_final_message()

        log.emit("turn", turn=turn, stop_reason=response.stop_reason,
                 input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens)
        # Append the full content (thinking + text + tool_use blocks) unchanged.
        messages.append({"role": "assistant", "content": response.content})

        text = "\n".join(b.text for b in response.content if b.type == "text").strip()
        if text:
            log.emit("assistant_text", text=text)

        if response.stop_reason == "refusal":
            details = response.stop_details
            msg = f"category={getattr(details, 'category', None)}: {getattr(details, 'explanation', '')}"
            log.emit("refusal", message=msg)
            return AgentResult(text, "refusal", turn, messages)

        if response.stop_reason == "max_tokens":
            # A tool call cut off mid-way may hold incomplete input: never run it.
            log.emit("error", message="response hit max_tokens; stopping")
            return AgentResult(text, "max_tokens", turn, messages)

        if response.stop_reason == "pause_turn":
            continue  # resend as-is; the server resumes the paused turn

        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            log.emit("session_end", final_text=text, turns=turn)
            return AgentResult(text, "end_turn", turn, messages)

        # Run every call, then return ALL results in a single user message.
        results = []
        for tu in tool_uses:
            log.emit("tool_call", tool_use_id=tu.id, command=tu.input.get("command"),
                     restart=bool(tu.input.get("restart")))
            content, is_error = run_bash_tool(sandbox, tu.input, timeout=command_timeout, approve=approve)
            log.emit("tool_result", tool_use_id=tu.id, content=content, is_error=is_error)
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": content, "is_error": is_error})
        messages.append({"role": "user", "content": results})

    log.emit("max_turns", message=f"stopped after {max_turns} turns")
    return AgentResult("", "max_turns", max_turns, messages)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _ask_approval(command: str) -> bool:
    print(f"\n\033[33mRun this command?\033[0m\n  {command}", file=sys.stderr)
    return input("[y/N] ").strip().lower() in ("y", "yes")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Let Claude run commands in a sandbox container.")
    ap.add_argument("task", help="what you want done, in plain language")
    ap.add_argument("--sandbox", choices=["docker", "local", "reverse"], default="docker",
                    help="docker (host dials in, default); reverse (container dials back to the "
                         "host); local (agentd as a subprocess: NOT isolated)")
    ap.add_argument("--workdir", default="./workspace", help="workspace for --sandbox local")
    ap.add_argument("--image", default="llm-sandbox:latest")
    ap.add_argument("--no-network", action="store_true", help="docker only: no outbound network")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--timeout", type=float, default=120.0, help="per-command timeout, seconds")
    ap.add_argument("--approve", action="store_true", help="ask before every command")
    ap.add_argument("--log", default=None, help="JSONL event log path (default runs/<id>.jsonl)")
    args = ap.parse_args(argv)

    session_id = f"run_{uuid.uuid4().hex[:12]}"
    log = EventLog(path=Path(args.log or f"runs/{session_id}.jsonl"), session_id=session_id)

    if args.sandbox == "local":
        box = LocalSandbox(args.workdir)
    elif args.sandbox == "reverse":
        box = ReverseDockerSandbox(args.image)
    else:
        box = DockerSandbox(args.image, allow_network=not args.no_network)
    try:
        with box as sandbox:
            result = run_agent(args.task, sandbox, model=args.model, effort=args.effort,
                               max_turns=args.max_turns, command_timeout=args.timeout,
                               approve=_ask_approval if args.approve else None, log=log)
    except anthropic.AuthenticationError:
        print("No valid Anthropic credentials: run `ant auth login` or set ANTHROPIC_API_KEY.", file=sys.stderr)
        return 2
    except anthropic.RateLimitError:
        print("Rate limited even after the SDK's retries; try again later.", file=sys.stderr)
        return 1
    except anthropic.APIStatusError as e:
        print(f"API error {e.status_code}: {e.message}", file=sys.stderr)
        return 1
    except anthropic.APIConnectionError:
        print("Could not reach the Anthropic API (network).", file=sys.stderr)
        return 1
    except SandboxError as e:
        print(f"Sandbox error: {e}", file=sys.stderr)
        return 1
    finally:
        log.close()

    print(f"\nEvent log: {log.path}", file=sys.stderr)
    if result.final_text:
        print(result.final_text)
    return 0 if result.stop == "end_turn" else 1


if __name__ == "__main__":
    raise SystemExit(main())
