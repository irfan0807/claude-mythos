"""Demo: a container dials back to this PC, then we drive it over that link.

Run from the repo root:  python scripts/reverse_demo.py

It starts a sandbox container in reverse mode (no published ports), waits for
it to connect back to a listener on this host, runs a few commands and a file
round-trip inside it, then removes the container. Add --tls to encrypt the
link (run ./scripts/gen_certs.sh first).

To drive it with the LLM instead of canned commands, replace the command block
with:  from host.agent import run_agent; run_agent("your task", client)
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from host.sandbox import ReverseDockerSandbox


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tls", action="store_true", help="encrypt the link (needs ./certs)")
    args = ap.parse_args()

    kw = {"tls_cert_dir": "certs"} if args.tls else {}

    print("Starting container in reverse mode; waiting for it to dial back...")
    with ReverseDockerSandbox(**kw) as client:
        print(f"Connected from {client.peer}  (TLS: {args.tls})\n")
        for cmd in ["whoami && hostname", "grep PRETTY /etc/os-release",
                    "python3 -c 'print(sum(range(101)))'"]:
            print(f"$ {cmd}\n{client.exec(cmd).for_model()}\n")
        client.write_file("hello.txt", b"written over the reverse link")
        print("file round-trip:", client.read_file("hello.txt"))
    print("\nContainer removed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
