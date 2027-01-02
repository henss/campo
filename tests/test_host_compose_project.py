"""Tests for site-scoped connected-host Compose project names and migration."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from control_plane.host import cli, config, render
from control_plane.host.compose_project import (
    LEGACY_MARKER_NAME,
    compose_project_name,
    detect_legacy_paperclip_volumes,
    mark_legacy_compose_if_needed,
    retire_legacy_containers_if_marked,
)
from tests.conftest import REPO_ROOT


def _sample_config(tmp_path: Path, name: str = "dev-vm") -> config.HostConfig:
    example = (REPO_ROOT / "examples/host/connected-vm.yml").read_text(encoding="utf-8")
    cfg_path = tmp_path / "host.yml"
    cfg_path.write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        + example.replace("name: dev-vm", f"name: {name}", 1).replace(
            "runtime: host", "runtime: container", 1
        )
        + "\nhiring:\n  enabled: true\n",
        encoding="utf-8",
    )
    return config.load(cfg_path, resolve_browser_access=False)


def test_compose_project_name_sanitizes_site_and_validates_component() -> None:
    assert compose_project_name("Dev.VM 01", "paperclip") == "campo-dev-vm-01-paperclip"
    assert compose_project_name("alpha", "hermes") == "campo-alpha-hermes"
    assert compose_project_name("alpha", "tls") == "campo-alpha-tls"
    assert compose_project_name("alpha", "hire") == "campo-alpha-hire"
    with pytest.raises(ValueError, match="Unknown Compose component"):
        compose_project_name("alpha", "other")
    with pytest.raises(ValueError, match="Cannot derive"):
        compose_project_name("---", "hermes")


def test_fresh_render_sets_site_scoped_compose_project_names(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path, name="alpha-site")
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    for key, component in (
        ("paperclip_compose", "paperclip"),
        ("hermes_compose", "hermes"),
        ("tls_compose", "tls"),
        ("hire_compose", "hire"),
    ):
        compose_path = Path(rendered[key])
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        assert data["name"] == f"campo-alpha-site-{component}"
        assert not compose_path.with_name(LEGACY_MARKER_NAME).exists()

    pc = yaml.safe_load(Path(rendered["paperclip_compose"]).read_text(encoding="utf-8"))
    assert pc["volumes"] == {"pgdata": {}, "paperclip": {}}


def test_legacy_paperclip_volumes_preserved_idempotently(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path, name="legacy-site")
    pc_compose = cfg.state_dir / "paperclip" / "compose.yaml"
    pc_compose.parent.mkdir(parents=True)
    pc_compose.write_text(
        yaml.safe_dump({"services": {}, "volumes": {"pgdata": {}, "paperclip": {}}}),
        encoding="utf-8",
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid123\n", stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"{pc_compose}\n", stderr=""
            )
        if cmd[1:3] == ["volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        raise AssertionError(f"unexpected docker command: {cmd}")

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=fake_run),
    ):
        rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    data = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert data["name"] == "campo-legacy-site-paperclip"
    assert data["volumes"] == {
        "pgdata": {"name": "paperclip_pgdata", "external": True},
        "paperclip": {"name": "paperclip_paperclip", "external": True},
    }
    assert pc_compose.with_name(LEGACY_MARKER_NAME).read_text(encoding="utf-8") == (
        "paperclip\n"
    )

    # Second render preserves legacy external volumes without invoking Docker.
    with patch.object(subprocess, "run") as run_mock:
        rendered_again = render.render_all(cfg, repo_root=REPO_ROOT)
    run_mock.assert_not_called()
    data_again = yaml.safe_load(
        Path(rendered_again["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert data_again["volumes"] == data["volumes"]


def test_legacy_volume_detection_refuses_foreign_owner_or_missing_volume(
    tmp_path: Path,
) -> None:
    compose = tmp_path / "paperclip" / "compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\nvolumes:\n  pgdata: {}\n", encoding="utf-8")

    def foreign_owner(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="other-cid\n", stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="/other/site/paperclip/compose.yaml\n", stderr=""
            )
        raise AssertionError(f"should not inspect volumes: {cmd}")

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=foreign_owner),
    ):
        assert detect_legacy_paperclip_volumes(compose) == frozenset()

    def missing_volume(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="No such volume"
            )
        raise AssertionError(f"unexpected docker command: {cmd}")

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=missing_volume),
    ):
        assert detect_legacy_paperclip_volumes(compose) == frozenset()


def test_retire_legacy_containers_removes_only_matching_site(tmp_path: Path) -> None:
    compose = tmp_path / "hermes" / "compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\n", encoding="utf-8")

    # Without a marker, zero docker commands are executed.
    with patch.object(subprocess, "run") as run_mock:
        assert retire_legacy_containers_if_marked("/usr/bin/docker", str(compose)) == []
    run_mock.assert_not_called()

    assert mark_legacy_compose_if_needed(compose) is True
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="mine\nother\n", stderr=""
            )
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    f"mine {compose.resolve()}\n"
                    "other /opt/other-site/hermes/compose.yaml\n"
                ),
                stderr="",
            )
        if cmd[1:2] == ["stop"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mine\n", stderr="")
        if cmd[1:2] == ["rm"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mine\n", stderr="")
        raise AssertionError(f"unexpected docker command: {cmd}")

    with patch.object(subprocess, "run", side_effect=fake_run):
        removed = retire_legacy_containers_if_marked("/usr/bin/docker", str(compose))

    assert removed == ["mine"]
    assert ["stop", "mine"] == calls[-2][1:]
    assert ["rm", "mine"] == calls[-1][1:]
    assert not compose.with_name(LEGACY_MARKER_NAME).exists()


def test_compose_up_runs_legacy_retirement_before_up(tmp_path: Path) -> None:
    compose = tmp_path / "hermes" / "compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    mark_legacy_compose_if_needed(compose)
    events: list[str] = []

    def _retire(*_args: object) -> list[str]:
        events.append("retire")
        return []

    with (
        patch.object(cli, "retire_legacy_containers_if_marked", side_effect=_retire),
        patch.object(
            subprocess,
            "run",
            side_effect=lambda cmd, **_kw: events.append(cmd[1]),
        ),
    ):
        cli._compose_up("/usr/bin/docker", str(compose))  # pylint: disable=protected-access

    assert events == ["retire", "compose"]


@pytest.mark.parametrize(
    "mode", ["missing-docker", "ps-error", "inspect-error", "volume-error", "timeout"]
)
def test_legacy_volume_detection_fails_closed_when_docker_unavailable(
    tmp_path: Path, mode: str
) -> None:
    cfg = _sample_config(tmp_path, name="legacy-fail-closed")
    pc_compose = cfg.state_dir / "paperclip" / "compose.yaml"
    pc_compose.parent.mkdir(parents=True)
    original = yaml.safe_dump(
        {"services": {}, "volumes": {"pgdata": {}, "paperclip": {}}}
    )
    pc_compose.write_text(original, encoding="utf-8")

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if mode == "timeout":
            raise subprocess.TimeoutExpired(cmd, 15)
        if mode == "ps-error":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Cannot connect to the Docker daemon"
            )
        if cmd[1:3] == ["ps", "-aq"]:
            stdout = "cid123\n" if mode == "inspect-error" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="daemon error")
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Cannot connect to the Docker daemon"
        )

    docker_bin = None if mode == "missing-docker" else "/usr/bin/docker"
    with (
        patch.object(shutil, "which", return_value=docker_bin),
        patch.object(subprocess, "run", side_effect=fake_run),
        pytest.raises(
            RuntimeError, match=r"legacy paperclip volumes|legacy Compose|Docker volume"
        ),
    ):
        render.render_all(cfg, repo_root=REPO_ROOT)

    # Legacy compose.yaml must remain untouched and unmarked so a later retry works.
    assert pc_compose.read_text(encoding="utf-8") == original
    assert not pc_compose.with_name(LEGACY_MARKER_NAME).exists()


@pytest.mark.parametrize("kind", ["malformed", "non-mapping", "symlink"])
def test_corrupt_or_linked_existing_compose_fails_closed(
    tmp_path: Path, kind: str
) -> None:
    cfg = _sample_config(tmp_path, name="corrupt-legacy")
    pc_compose = cfg.state_dir / "paperclip" / "compose.yaml"
    pc_compose.parent.mkdir(parents=True)
    if kind == "malformed":
        pc_compose.write_text("services: [\n", encoding="utf-8")
    elif kind == "non-mapping":
        pc_compose.write_text("- not-a-mapping\n", encoding="utf-8")
    else:
        target = tmp_path / "elsewhere.yaml"
        target.write_text("services: {}\n", encoding="utf-8")
        pc_compose.symlink_to(target)
    with pytest.raises(RuntimeError, match="Cannot inspect existing Compose file"):
        render.render_all(cfg, repo_root=REPO_ROOT)


def test_legacy_volume_detection_raises_on_mixed_ownership(tmp_path: Path) -> None:
    compose = tmp_path / "paperclip" / "compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\nvolumes:\n  pgdata: {}\n", encoding="utf-8")

    def mixed_owner(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="mine\nother\n", stderr=""
            )
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"{compose.resolve()}\n/opt/other-site/paperclip/compose.yaml\n",
                stderr="",
            )
        raise AssertionError(f"should not inspect volumes on mixed owner: {cmd}")

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=mixed_owner),
        pytest.raises(RuntimeError, match="shared by"),
    ):
        detect_legacy_paperclip_volumes(compose)


def test_legacy_hire_volumes_preserved_and_fail_closed(tmp_path: Path) -> None:
    cfg = _sample_config(tmp_path, name="hire-legacy")
    hire_compose = cfg.state_dir / "hire" / "compose.yaml"
    hire_compose.parent.mkdir(parents=True)
    hire_compose.write_text(
        yaml.safe_dump(
            {
                "services": {},
                "volumes": {
                    "hire-slot-1-data": {},
                    "hire-slot-1-supervisor": {},
                    "hire-slot-2-data": {},
                    "hire-slot-2-supervisor": {},
                },
            }
        ),
        encoding="utf-8",
    )

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="hc1\n", stderr="")
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"{hire_compose}\n", stderr=""
            )
        if cmd[1:3] == ["volume", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        raise AssertionError(f"unexpected docker command: {cmd}")

    with (
        patch.object(shutil, "which", return_value="/usr/bin/docker"),
        patch.object(subprocess, "run", side_effect=fake_run),
    ):
        rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    data = yaml.safe_load(Path(rendered["hire_compose"]).read_text(encoding="utf-8"))
    assert data["name"] == "campo-hire-legacy-hire"
    assert data["volumes"]["hire-slot-1-data"] == {
        "name": "hire_hire-slot-1-data",
        "external": True,
    }
    assert data["volumes"]["hire-slot-1-supervisor"] == {
        "name": "hire_hire-slot-1-supervisor",
        "external": True,
    }
    assert hire_compose.with_name(LEGACY_MARKER_NAME).read_text(encoding="utf-8") == (
        "hire\n"
    )
