# The sandbox image: a normal Linux userland with agentd as its main process.
# Ubuntu 24.04, the same userland as a Claude Code cloud VM. Add whatever
# tools you want the model to have (node, compilers, ...).
FROM ubuntu:24.04

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bash coreutils procps curl git ca-certificates tini python3 python3-pip python3-venv \
 && rm -rf /var/lib/apt/lists/*

# Run as an unprivileged user: the container is the security boundary,
# but there is no reason for the model's commands to be root inside it.
RUN useradd --create-home --uid 10001 agent \
 && mkdir -p /workspace && chown agent:agent /workspace

# Build from the repo root:  docker build -f sandbox/Dockerfile -t llm-sandbox:latest .
COPY sandbox/agentd.py /opt/agentd/agentd.py
# The wire protocol, shared with the host; importable because /opt/agentd is
# the script's directory and so is on sys.path.
COPY common/ /opt/agentd/common/

USER agent
WORKDIR /workspace
EXPOSE 2024

# tini reaps zombie processes left behind by the model's commands.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "/opt/agentd/agentd.py", "--port", "2024", "--workdir", "/workspace"]
