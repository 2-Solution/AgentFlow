# AgentFlow (2-Solution/AgentFlow fork) as a Docker stack on the workstation (aipc#997).
# The backend (FastAPI, Python >= 3.12) serves the built Vue frontend itself; zellij and the
# coding CLIs (claude) are baked in so the agent tabs work inside the container.
FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN for i in 1 2 3; do \
        npm ci && break; \
        echo "npm ci attempt $i failed, retrying"; sleep $((i*15)); \
    done
COPY frontend/ ./
RUN npm run build

FROM python:3.12-bookworm
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

# apt and pip are retried with a growing backoff (deploy machines' DNS/PyPI answers fail
# intermittently, same pattern as the other stack Dockerfiles).
RUN for i in 1 2 3; do \
        apt-get update -o Acquire::Retries=5 && \
        apt-get install -y --no-install-recommends git curl ca-certificates unzip less nodejs npm socat && \
        rm -rf /var/lib/apt/lists/* && exit 0; \
        echo "apt-get attempt $i failed, retrying"; sleep $((i*15)); \
    done; exit 1

# zellij (agent tabs). Pinned release; archive asset names change between versions, so the
# download tries the known patterns and the extract accepts any layout.
ARG ZELLIJ_VERSION=0.44.0
RUN case "$(dpkg --print-architecture)" in \
        amd64) ZARCH=x86_64 ;; \
        arm64) ZARCH=aarch64 ;; \
        *) echo "unsupported arch: $(dpkg --print-architecture)"; exit 1 ;; \
    esac && \
    for url in \
        "https://github.com/zellij-org/zellij/releases/download/v${ZELLIJ_VERSION}/zellij-${ZARCH}-unknown-linux-musl.tar.gz" \
        "https://github.com/zellij-org/zellij/releases/download/v${ZELLIJ_VERSION}/zellij-${ZARCH}-unknown-linux-musl-v${ZELLIJ_VERSION}.tar.gz"; do \
        curl -fsSL -o /tmp/zellij.tar.gz "$url" && break; \
        echo "zellij url failed: $url"; rm -rf /tmp/zj /tmp/zellij.tar.gz; \
    done && \
    mkdir -p /tmp/zj && tar -xz -C /tmp/zj -f /tmp/zellij.tar.gz && \
    BIN=$(find /tmp/zj -type f -name zellij | head -n1) && \
    install -m755 "$BIN" /usr/local/bin/zellij && \
    rm -rf /tmp/zj /tmp/zellij.tar.gz && zellij --version

# Claude Code CLI (harness "claude"); the agents run with the user's own credentials
RUN for i in 1 2 3; do \
        npm install -g @anthropic-ai/claude-code && claude --version && exit 0; \
        echo "claude install attempt $i failed, retrying"; sleep $((i*15)); \
    done; echo "WARNING: claude CLI install failed"; exit 1

# pre-answer Claude Code's first-run theme dialog so an unattended agent launch never stalls on
# it (an interactive terminal picks the theme; a headless zellij pane cannot answer)
RUN mkdir -p /root/.claude && printf '{\n  "theme": "dark"\n}\n' > /root/.claude/settings.json

# the backend looks for frontend/dist beside its package; site-packages has no frontend folder,
# so run from the source checkout (python -m agentflow.main) instead of the installed copy
COPY --from=frontend /build/dist /opt/agentflow/frontend/dist
COPY backend /opt/agentflow/backend
RUN pip install --no-cache-dir --retries 10 --timeout 120 /opt/agentflow/backend \
    && rm -rf /root/.cache/pip

# default config for the container: all state under /data (the volume); Jira off (no instance)
COPY deploy/docker/config.json /data-config.json

# AGENTFLOW_HOME holds config.json, the database, task data and worktrees (a volume)
ENV AGENTFLOW_HOME=/data \
    PYTHONPATH=/opt/agentflow/backend
EXPOSE 8765
WORKDIR /opt/agentflow
# seed the volume with the default config on first start (an existing config wins)
CMD ["sh", "-c", "mkdir -p /data /data/home && [ -f /data/config.json ] || cp /data-config.json /data/config.json && cd /opt/agentflow/backend && exec python -m agentflow.main --host 0.0.0.0 --port 8765"]