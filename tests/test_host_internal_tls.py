"""Tests for container-mode private CA and internal nginx TLS proxy."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography import x509

from control_plane.host import cli, config, internal_tls, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _container_host(tmp_path: Path, *, internal_tls_on: bool = True) -> dict[str, Any]:
    return {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "https://paperclip.example.com"},
        "hermes": {
            "runtime": "container",
            "internal_tls": internal_tls_on,
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription-directsdk-experimental",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
    }


def test_ensure_internal_tls_certs_idempotent_and_regenerates_on_new_san(
    tmp_path: Path,
) -> None:
    tls_dir = tmp_path / "tls"
    first = internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=["hermes-tls-proxy", "paperclip"]
    )
    assert stat.S_IMODE(first["ca_key"].stat().st_mode) == 0o600
    assert stat.S_IMODE(first["server_key"].stat().st_mode) == 0o600
    assert stat.S_IMODE(first["ca_cert"].stat().st_mode) == 0o644
    assert stat.S_IMODE(first["server_cert"].stat().st_mode) == 0o644

    ca_bytes = first["ca_cert"].read_bytes()
    leaf_bytes = first["server_cert"].read_bytes()

    # Re-running with same SANs keeps both CA and leaf unchanged.
    internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=["hermes-tls-proxy", "paperclip"]
    )
    assert first["ca_cert"].read_bytes() == ca_bytes
    assert first["server_cert"].read_bytes() == leaf_bytes

    # Adding a new SAN regenerates only the leaf cert while preserving the CA.
    internal_tls.ensure_internal_tls_certs(
        tls_dir,
        host_name="cloud-vm",
        dns_names=["hermes-tls-proxy", "paperclip", "chat.example.com"],
    )
    assert first["ca_cert"].read_bytes() == ca_bytes
    updated_leaf = x509.load_pem_x509_certificate(first["server_cert"].read_bytes())
    san = updated_leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert "chat.example.com" in san.value.get_values_for_type(x509.DNSName)


def test_render_wires_internal_tls_proxy_and_paperclip_ca_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _container_host(tmp_path)
    del raw["hermes"]["internal_tls"]  # verify default True for container runtime
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    assert cfg.hermes.internal_tls is True

    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert rendered["internal_hermes_urls"] == {
        "lead": "https://hermes-tls-proxy:8642",
        "reviewer": "https://hermes-tls-proxy:8643",
    }

    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    pc_server = pc_compose["services"]["server"]
    assert (
        pc_server["environment"]["NODE_EXTRA_CA_CERTS"]
        == internal_tls.INTERNAL_CA_MOUNT_PATH
    )
    assert (
        f"{rendered['tls_ca_cert']}:{internal_tls.INTERNAL_CA_MOUNT_PATH}:ro"
        in pc_server["volumes"]
    )

    tls_compose = yaml.safe_load(
        Path(rendered["tls_compose"]).read_text(encoding="utf-8")
    )
    proxy = tls_compose["services"]["hermes-tls-proxy"]
    assert "ports" not in proxy
    assert proxy["image"] == internal_tls.INTERNAL_TLS_PROXY_IMAGE
    assert "no-new-privileges:true" in proxy["security_opt"]

    nginx_conf = (
        internal_tls.internal_tls_dir(cfg.state_dir) / "nginx.conf"
    ).read_text(encoding="utf-8")
    assert "listen 8642 ssl;" in nginx_conf
    assert "proxy_pass http://hermes-lead:8642;" in nginx_conf
    assert "proxy_pass http://hermes-reviewer:8643;" in nginx_conf

    # Apply starts Paperclip, Hermes, and internal TLS proxy; doctor checks certs.
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, check=False: calls.append(list(cmd))
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/docker",
        "compose",
        "-f",
        rendered["tls_compose"],
        "up",
        "-d",
        "--wait",
    ] in calls

    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["tls"].ok is True


def test_internal_tls_opt_out_skips_proxy_and_ca(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(
            tmp_path / "off.yml", _container_host(tmp_path, internal_tls_on=False)
        )
    )
    assert cfg.hermes.internal_tls is False
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert rendered["tls_compose"] is None
    assert rendered["tls_ca_cert"] is None
    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert "NODE_EXTRA_CA_CERTS" not in pc_compose["services"]["server"]["environment"]
