"""Provision a private CA and internal nginx TLS proxy for container-mode hosts.

Paperclip's `hermes_gateway` adapter rejects plain `http://` for non-loopback
container hostnames (`hermes_gateway_plain_http_remote_denied`), and setting
`dangerouslyAllowInsecureRemoteHttp` still fails harness verification.
Paperclip's Zulip client likewise requires HTTPS for non-loopback URLs.
Generating a per-deployment CA and running an internal `nginx` TLS terminator
with no published host ports lets Paperclip reach Hermes (and optional managed
Zulip) over strict TLS using `NODE_EXTRA_CA_CERTS`.
"""

from __future__ import annotations

import ipaddress
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from control_plane.common.constants import CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Shared pinned nginx digest from components/packages/repository/compose.yml.
INTERNAL_TLS_PROXY_IMAGE = (
    "nginx@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236"
)
INTERNAL_TLS_PROXY_HOST = "hermes-tls-proxy"
INTERNAL_CA_MOUNT_PATH = "/etc/ssl/certs/campo-internal-ca.crt"
INTERNAL_TLS_MEM_LIMIT = "128m"
INTERNAL_TLS_PIDS_LIMIT = 128

# 10-year private CA lifetime avoids unexpected internal outages; 825-day leaf
# certificate lifetime matches standard TLS client caps (e.g. macOS/OpenSSL).
_CA_VALIDITY_DAYS = 3650
_LEAF_VALIDITY_DAYS = 825


def internal_tls_dir(state_dir: Path) -> Path:
    """Return the directory holding per-deployment internal TLS files."""
    return state_dir / "tls"


def _write_private_key(path: Path, key: ec.EllipticCurvePrivateKey) -> None:
    raw = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _write_cert(path: Path, cert: x509.Certificate) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(path, 0o644)


def _load_or_create_ca(
    ca_key_path: Path, ca_cert_path: Path, host_name: str
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    if ca_key_path.is_file() and ca_cert_path.is_file():
        key = serialization.load_pem_private_key(
            ca_key_path.read_bytes(), password=None
        )
        cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        if isinstance(key, ec.EllipticCurvePrivateKey):
            return key, cert
    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"Campo Internal CA ({host_name})")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=_CA_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private_key(ca_key_path, ca_key)
    _write_cert(ca_cert_path, ca_cert)
    return ca_key, ca_cert


def _existing_sans(cert_path: Path) -> set[str]:
    if not cert_path.is_file():
        return set()
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    try:
        ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return set()
    names: set[str] = set(ext.value.get_values_for_type(x509.DNSName))
    names.update(str(ip) for ip in ext.value.get_values_for_type(x509.IPAddress))
    return names


def _san_entry(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def ensure_internal_tls_certs(
    tls_dir: Path, *, host_name: str, dns_names: Sequence[str]
) -> dict[str, Path]:
    """Ensure a private CA and leaf cert covering `dns_names` exist in `tls_dir`.

    Reuses the existing CA and leaf cert when all requested SANs are already
    present. If new SANs are added (for example, another profile or Zulip
    hostname), re-issues only the leaf cert so Paperclip keeps trusting the CA.
    """
    tls_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tls_dir, 0o700)
    ca_key_path = tls_dir / "ca.key"
    ca_cert_path = tls_dir / "ca.crt"
    server_key_path = tls_dir / "server.key"
    server_cert_path = tls_dir / "server.crt"

    required = sorted({name.strip() for name in dns_names if name.strip()})
    ca_key, ca_cert = _load_or_create_ca(ca_key_path, ca_cert_path, host_name)
    if (
        server_key_path.is_file()
        and server_cert_path.is_file()
        and set(required).issubset(_existing_sans(server_cert_path))
    ):
        return {
            "ca_key": ca_key_path,
            "ca_cert": ca_cert_path,
            "server_key": server_key_path,
            "server_cert": server_cert_path,
        }

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, INTERNAL_TLS_PROXY_HOST)]
            )
        )
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=_LEAF_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([_san_entry(name) for name in required]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private_key(server_key_path, leaf_key)
    _write_cert(server_cert_path, leaf_cert)
    return {
        "ca_key": ca_key_path,
        "ca_cert": ca_cert_path,
        "server_key": server_key_path,
        "server_cert": server_cert_path,
    }


def tls_dns_names(
    config: HostConfig, *, extra_dns_names: Sequence[str] = ()
) -> list[str]:
    """Return all DNS SANs needed for a host's internal TLS leaf certificate."""
    names = {INTERNAL_TLS_PROXY_HOST, "paperclip"}
    for profile in config.hermes.profiles:
        names.add(f"hermes-{profile.id}")
    names.update(n for n in extra_dns_names if n)
    return sorted(names)


def _server_block(listen_port: int, upstream: str, *, server_name: str = "_") -> str:
    return (
        "    server {\n"
        f"        listen {listen_port} ssl;\n"
        f"        server_name {server_name};\n"
        "        client_max_body_size 25m;\n"
        "        location / {\n"
        f"            proxy_pass {upstream};\n"
        "            proxy_http_version 1.1;\n"
        "            proxy_set_header Host $http_host;\n"
        "            proxy_set_header X-Forwarded-Proto https;\n"
        "            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "            proxy_read_timeout 300s;\n"
        "            proxy_send_timeout 300s;\n"
        "        }\n"
        "    }\n"
    )


def render_tls_proxy_nginx_conf(
    config: HostConfig,
    *,
    extra_upstreams: Sequence[tuple[int, str, int]] = (),
    zulip_upstream: tuple[str, str] | None = None,
) -> str:
    """Render minimal nginx config terminating TLS for Hermes and optional upstreams."""
    blocks = [
        _server_block(profile.port, f"http://hermes-{profile.id}:{profile.port}")
        for profile in config.hermes.profiles
    ]
    for listen_port, upstream_host, upstream_port in extra_upstreams:
        blocks.append(
            _server_block(listen_port, f"http://{upstream_host}:{upstream_port}")
        )
    if zulip_upstream is not None:
        hostname, target_url = zulip_upstream
        blocks.append(_server_block(443, target_url, server_name=hostname))
    return (
        "events {}\n\n"
        "http {\n"
        "    ssl_protocols TLSv1.2 TLSv1.3;\n"
        "    ssl_certificate /etc/nginx/tls/server.crt;\n"
        "    ssl_certificate_key /etc/nginx/tls/server.key;\n\n"
        + "\n".join(blocks)
        + "}\n"
    )


def tls_proxy_compose(
    config: HostConfig,
    tls_dir: Path,
    network_name: str,
    *,
    aliases: Sequence[str] = (),
) -> dict[str, Any]:
    """Render Docker Compose for the internal-only nginx TLS proxy (no host ports)."""
    net_aliases = [INTERNAL_TLS_PROXY_HOST, *(a for a in aliases if a)]
    return {
        "services": {
            INTERNAL_TLS_PROXY_HOST: {
                "image": INTERNAL_TLS_PROXY_IMAGE,
                "networks": {"campo_host": {"aliases": net_aliases}},
                "volumes": [
                    f"{tls_dir / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
                    f"{tls_dir / 'server.crt'}:/etc/nginx/tls/server.crt:ro",
                    f"{tls_dir / 'server.key'}:/etc/nginx/tls/server.key:ro",
                ],
                "mem_limit": INTERNAL_TLS_MEM_LIMIT,
                "pids_limit": INTERNAL_TLS_PIDS_LIMIT,
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": ["CMD-SHELL", "nginx -t >/dev/null 2>&1"],
                    "interval": "37s",
                    "start_interval": "5s",
                    "timeout": "4s",
                    "retries": 3,
                    "start_period": "30s",
                },
                "restart": "unless-stopped",
            }
        },
        "networks": {
            "campo_host": {
                "name": network_name,
                "external": True,
            }
        },
    }


@dataclass(frozen=True)
class TlsProxyExtras:
    """Optional extra upstreams and SANs terminated by `hermes-tls-proxy`."""

    extra_upstreams: Sequence[tuple[int, str, int]] = ()
    extra_dns_names: Sequence[str] = ()
    aliases: Sequence[str] = ()
    zulip_upstream: tuple[str, str] | None = None


def render_internal_tls(
    config: HostConfig,
    network_name: str,
    *,
    extras: TlsProxyExtras | None = None,
) -> tuple[Path | None, Path | None, dict[str, str]]:
    """Provision internal CA certs, nginx config, and proxy Compose when enabled."""
    if config.hermes.runtime != "container" or not config.hermes.internal_tls:
        return None, None, {}
    extra = extras or TlsProxyExtras()
    tdir = internal_tls_dir(config.state_dir)
    certs = ensure_internal_tls_certs(
        tdir,
        host_name=config.name,
        dns_names=tls_dns_names(config, extra_dns_names=extra.extra_dns_names),
    )
    (tdir / "nginx.conf").write_text(
        render_tls_proxy_nginx_conf(
            config,
            extra_upstreams=extra.extra_upstreams,
            zulip_upstream=extra.zulip_upstream,
        ),
        encoding="utf-8",
    )
    tls_compose_path = tdir / "compose.yaml"
    tls_compose_path.write_text(
        yaml.safe_dump(
            tls_proxy_compose(config, tdir, network_name, aliases=extra.aliases),
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    urls = {
        p.id: f"https://{INTERNAL_TLS_PROXY_HOST}:{p.port}"
        for p in config.hermes.profiles
    }
    return tls_compose_path, certs["ca_cert"], urls


def doctor_internal_tls(config: HostConfig) -> list[CheckResult]:
    """Verify internal CA certificate and 0600 server key on container hosts."""
    if config.hermes.runtime != "container" or not config.hermes.internal_tls:
        return []
    tdir = internal_tls_dir(config.state_dir)
    ca_ok = (tdir / "ca.crt").is_file()
    key_path = tdir / "server.key"
    key_ok = key_path.is_file() and stat.S_IMODE(key_path.stat().st_mode) == 0o600
    tls_ok = ca_ok and key_ok
    return [
        CheckResult(
            "tls",
            "internal TLS proxy certs",
            tls_ok,
            "CA and 0600 key present"
            if tls_ok
            else f"missing or insecure TLS files in {tdir}",
            "" if tls_ok else "Run `campo host apply` to provision internal TLS.",
        )
    ]
