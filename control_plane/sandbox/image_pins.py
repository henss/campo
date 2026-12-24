"""Declarative image-recipe and pin-input tables for sandbox image caching."""

from control_plane.sandbox.release import PACKAGE_DIR

GATEWAY_DEFAULTS_INPUT = "components/agent-runtime/hermes/deploy/hermes-gateway.json"
PAPERCLIP_CLI_INPUT = f"{PACKAGE_DIR}/paperclip_cli.py"
PATCH_SERIES = (
    "components/agent-runtime/hermes/image/series",
    "components/orchestration/paperclip/image/series",
)
IMAGE_RECIPES = {
    "paperclip-reporting-line": (
        PATCH_SERIES[1],
        "paperclip-managed.Dockerfile",
        "reporting-line",
    ),
    "hermes-standing": (PATCH_SERIES[0], "hermes.Dockerfile", "baseline"),
    "hermes-managed": (PATCH_SERIES[0], "hermes.Dockerfile", "managed"),
}
# pins.env keys consumed by build.sh and Dockerfiles per family (+ SOURCE_DATE_EPOCH).
IMAGE_BUILD_PINS = {
    "paperclip": (
        "PAPERCLIP_BASE_IMAGE",
        "PAPERCLIP_SOURCE",
        "PAPERCLIP_BASE_REVISION",
    ),
    "hermes": (
        "HERMES_BASE_IMAGE",
        "HERMES_SOURCE",
        "HERMES_BASE_REVISION",
        "HERMES_ADAPTER_SOURCE",
        "HERMES_ADAPTER_REVISION",
        "HERMES_OTEL_SOURCE",
        "HERMES_OTEL_REVISION",
        "HERMES_OTEL_TAG",
        "CLAUDE_CODE_URL",
        "CLAUDE_CODE_SHA256",
        "CLAUDE_PLUGIN_ARCHIVE",
        "CLAUDE_PLUGIN_SHA256",
        "CLAUDE_PLUGIN_REVISION",
        "PUEUE_VERSION",
        "PUEUE_URL",
        "PUEUE_SHA256",
        "PUEUED_URL",
        "PUEUED_SHA256",
        "UV_VERSION",
        "UV_URL",
        "UV_SHA256",
        "GH_VERSION",
        "GH_URL",
        "GH_SHA256",
        "PAPERCLIP_MCP_VERSION",
    ),
}
INPUTS = (
    "config/catalog/components.yml",
    "qualification/ci/ubuntu-24.04.yaml",
    "requirements.lock",
    "requirements.yml",
    "components/orchestration/paperclip/reporting/compose.yml",
    "components/orchestration/paperclip/cli/package.json",
    "components/orchestration/paperclip/cli/pnpm-lock.yaml",
    "components/orchestration/paperclip/cli/pnpm-workspace.yaml",
    PAPERCLIP_CLI_INPUT,
    "components/build/build.sh",
    "components/build/pins.env",
    "components/orchestration/paperclip/image/paperclip-managed.Dockerfile",
    "components/agent-runtime/hermes/image/hermes.Dockerfile",
)
