# AgentFlow (2-Solution/AgentFlow fork) as a Docker stack on the workstation (aipc#997).
# The backend (FastAPI, Python >= 3.12) serves the built Vue frontend itself; tmux, ttyd and the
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
# intermittently, same pattern as the other stack Dockerfiles). ttyd is not in Debian's
# archive, so it comes from its GitHub release (static musl binary, pinned version).
ARG TTYD_VERSION=1.7.7
RUN for i in 1 2 3; do \
        apt-get update -o Acquire::Retries=5 && \
        apt-get install -y --no-install-recommends git curl ca-certificates unzip less nodejs npm tmux && \
        rm -rf /var/lib/apt/lists/* && \
        curl -fsSL -o /usr/local/bin/ttyd \
            "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.x86_64" && \
        chmod 755 /usr/local/bin/ttyd && ttyd --version && exit 0; \
        echo "apt-get attempt $i failed, retrying"; sleep $((i*15)); \
    done; exit 1

# Claude Code CLI (harness "claude"); the agents run with the user's own credentials
RUN for i in 1 2 3; do \
        npm install -g @anthropic-ai/claude-code && claude --version && exit 0; \
        echo "claude install attempt $i failed, retrying"; sleep $((i*15)); \
    done; echo "WARNING: claude CLI install failed"; exit 1

# pre-answer Claude Code's first-run theme dialog so an unattended agent launch never stalls on
# it (an interactive terminal picks the theme; a headless tmux pane cannot answer)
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