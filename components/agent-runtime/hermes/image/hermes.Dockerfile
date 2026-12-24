ARG BASE_IMAGE=nousresearch/hermes-agent
FROM ${BASE_IMAGE} AS base
RUN printf '%s\n' 'zulip==0.9.1 --hash=sha256:37682bad54714a53f9286586a534c2e13217b2bbddf0b4e71c60ef67d43b9043' > /tmp/zulip-requirements.txt \
    && /usr/local/bin/python3 -m pip install --no-cache-dir --no-compile --no-deps --only-binary=:all: --require-hashes --target "$(/opt/hermes/.venv/bin/python -c 'import site; print(site.getsitepackages()[0])')" -r /tmp/zulip-requirements.txt \
    && rm /tmp/zulip-requirements.txt
COPY zulip/ /opt/board/zulip/
RUN mkdir -p /opt/agent-plugins && ln -s /opt/board/zulip /opt/agent-plugins/zulip
COPY LICENSE /usr/share/licenses/hermes-zulip-adapter/LICENSE
COPY --chown=1000:1000 hermes-otel.git/ /opt/vendor/hermes-otel.git/
COPY gateway/ /opt/hermes/gateway/
COPY agent/ /opt/hermes/agent/
ARG CLAUDE_CODE_URL
ARG CLAUDE_CODE_SHA256
ARG CLAUDE_PLUGIN_ARCHIVE
ARG CLAUDE_PLUGIN_SHA256
ARG CLAUDE_PLUGIN_REVISION
# Claude subscription support: the unmodified Claude Code CLI and the Hermes DirectSDK
# provider plugin. Both inputs are pinned by SHA-256. The plugin finds `claude` on PATH.
# The source is a pinned HTTPS URL; hadolint cannot see through the build argument.
# hadolint ignore=DL3020
ADD --checksum=sha256:${CLAUDE_CODE_SHA256} --chmod=755 ${CLAUDE_CODE_URL} /usr/local/bin/claude
# The source is a pinned HTTPS URL; hadolint cannot see through the build argument.
# hadolint ignore=DL3020
ADD --checksum=sha256:${CLAUDE_PLUGIN_SHA256} ${CLAUDE_PLUGIN_ARCHIVE} /tmp/hermes-official-plugins.tar.gz
RUN mkdir -p /opt/hermes/plugins/model-providers/claude-subscription-directsdk \
    && tar -xzf /tmp/hermes-official-plugins.tar.gz \
        -C /opt/hermes/plugins/model-providers/claude-subscription-directsdk \
        --strip-components=2 --exclude='*/tests' --exclude='*/evals' \
        "hermes-official-plugins-${CLAUDE_PLUGIN_REVISION}/claude-subscription-directsdk" \
    && rm /tmp/hermes-official-plugins.tar.gz \
    && chmod -R a+rX,go-w /opt/hermes/plugins/model-providers/claude-subscription-directsdk

FROM base AS standing
RUN groupmod -o -g 1000 hermes && usermod -o -u 1000 -g hermes hermes

FROM base AS managed
COPY hermes_cli/ /opt/hermes/hermes_cli/
ARG PUEUE_URL
ARG PUEUE_SHA256
ARG PUEUED_URL
ARG PUEUED_SHA256
ARG UV_URL
ARG UV_SHA256
ARG GH_URL
ARG GH_SHA256
# Debian trixie does not supply these tools. Use the approved upstream archives and binaries.
# hadolint ignore=DL3020
ADD --checksum=sha256:${PUEUE_SHA256} --chmod=755 ${PUEUE_URL} /usr/local/bin/pueue
# hadolint ignore=DL3020
ADD --checksum=sha256:${PUEUED_SHA256} --chmod=755 ${PUEUED_URL} /usr/local/bin/pueued
# hadolint ignore=DL3020
ADD --checksum=sha256:${UV_SHA256} ${UV_URL} /opt/campo-uv.tar.gz
RUN tar -xzf /opt/campo-uv.tar.gz -C /opt uv-x86_64-unknown-linux-musl/uv \
    && install -m 0755 /opt/uv-x86_64-unknown-linux-musl/uv /usr/local/bin/uv \
    && rm -r /opt/campo-uv.tar.gz /opt/uv-x86_64-unknown-linux-musl
# Pinned GitHub CLI for container-mode connected hosts (credentials stay mounted at runtime).
# hadolint ignore=DL3020
ADD --checksum=sha256:${GH_SHA256} ${GH_URL} /opt/campo-gh.tar.gz
RUN tar -xzf /opt/campo-gh.tar.gz -C /opt --strip-components=2 'gh_*/bin/gh' \
    && install -m 0755 /opt/gh /usr/local/bin/gh \
    && rm -r /opt/campo-gh.tar.gz /opt/gh
# Pinned @paperclipai/mcp-server locked with npm integrity hashes for role-scoped MCP tools.
COPY paperclip-mcp/package.json paperclip-mcp/package-lock.json /opt/campo-mcp/
RUN /usr/local/bin/npm --prefix /opt/campo-mcp ci --omit=dev --ignore-scripts \
    && ln -sf /opt/campo-mcp/node_modules/.bin/paperclip-mcp-server /usr/local/bin/paperclip-mcp-server \
    && /usr/local/bin/npm cache clean --force
