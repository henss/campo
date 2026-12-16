"""Validate the connected Linux VM starter config and host deployment guide."""

import importlib
import importlib.util
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = REPO_ROOT / "examples" / "host" / "connected-vm.yml"
GUIDE_PATH = REPO_ROOT / "docs" / "host-deployment.md"

_SECRET_PREFIXES = ("ghp_", "github_pat_", "sk-", "xoxb-", "xoxp-")


def _all_strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        values: list[str] = []
        for val in node.values():
            values.extend(_all_strings(val))
        return values
    if isinstance(node, list):
        values = []
        for item in node:
            values.extend(_all_strings(item))
        return values
    return []


def test_connected_vm_example_structure_and_safety() -> None:
    raw = yaml.safe_load(EXAMPLE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    assert raw["name"] == "dev-vm"
    assert raw["paperclip"]["port"] == 3100
    assert raw["hermes"]["runtime"] in ("host", "container")
    assert raw["hermes"]["listen_host"] == "127.0.0.1"

    profiles = raw["hermes"]["profiles"]
    assert len(profiles) >= 2
    ports = [raw["paperclip"]["port"], *(p["port"] for p in profiles)]
    assert len(ports) == len(set(ports))
    assert all(1024 <= port <= 65535 for port in ports)

    git_provider = raw["git_provider"]
    assert git_provider["kind"] == "github"
    assert "/" in git_provider["repository"]
    assert "token" not in git_provider

    for text in _all_strings(raw):
        assert not text.startswith(_SECRET_PREFIXES)


def test_connected_vm_example_loads_and_renders_when_host_module_present(
    tmp_path: Path,
) -> None:
    if importlib.util.find_spec("control_plane.host") is None:
        return
    if importlib.util.find_spec("control_plane.host.config") is None:
        return
    host_config = importlib.import_module("control_plane.host.config")
    host_render = importlib.import_module("control_plane.host.render")

    raw = yaml.safe_load(EXAMPLE_PATH.read_text(encoding="utf-8"))
    raw["state_dir"] = str(tmp_path / "state")
    copy_path = tmp_path / "connected-vm.yml"
    copy_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    loaded = host_config.load(copy_path)
    rendered = host_render.render_all(
        loaded, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    assert Path(rendered["paperclip_compose"]).is_file()
    assert len(rendered["systemd_units"]) == len(loaded.hermes.profiles)


def test_host_deployment_guide_references_example_and_runtimes() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")
    assert "examples/host/connected-vm.yml" in guide
    assert "runtime: host" in guide
    assert "runtime: container" in guide
    assert "git_provider" in guide
    assert "register_provider" in guide
