"""安装期 center-info 生成：`ops/docker/center/gen-center-info.sh`。

部署机不保证有 python，生成器是纯 bash；这里直接跑真实脚本（Linux/macOS），
断言契约 v1 字段、派生 URL、令牌复用、权限、幂等/保留，以及不打印秘密。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from tools.build_center_info import TEMPLATE_FILENAME, build_center_info
from tools.build_center_package import PLACEHOLDER_PUBLIC_URL, build_center_package
from tools.verify_v2_packages import load_release

from coglink.client.__main__ import main as client_main
from coglink.common.certs import inline_ca_context
from coglink.common.config import CenterConfig

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "docker" / "center" / "gen-center-info.sh"
INSTALL = ROOT / "ops" / "docker" / "center" / "install.sh"

VERSION = "9.9.9"
PUBLIC_URL = "https://center.example:10083"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAwDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""
OTHER_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAxDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""

pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win") or shutil.which("bash") is None,
    reason="gen-center-info.sh 是部署机（Linux/macOS）脚本",
)


def _write_center_yaml(
    path: Path,
    *,
    client_token: str = CLIENT_TOKEN,
    client_id: str | None = CLIENT_ID,
) -> None:
    tokens = {
        "client": client_token,
        "edge_enroll": EDGE_TOKEN,
    }
    if client_id is not None:
        tokens = {"client_id": client_id, **tokens}
    payload = {
        "version": 1,
        "server": {"public_url": PUBLIC_URL},
        "tokens": tokens,
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _stage(tmp_path: Path) -> tuple[Path, Path]:
    center_yaml = tmp_path / "center.yaml"
    _write_center_yaml(center_yaml)
    ca_file = tmp_path / "coglink-center-ca.crt"
    ca_file.write_text(CA_PEM, encoding="utf-8")
    return center_yaml, ca_file


def _run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _write_package_metadata(pkg: Path, *, arch: str) -> None:
    files: list[dict[str, object]] = []
    for path in sorted(pkg.rglob("*")):
        if not path.is_file() or path.name in {"manifest.json", "SHA256SUMS"}:
            continue
        relative = path.relative_to(pkg).as_posix()
        files.append(
            {
                "path": relative,
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "mode": f"{stat.S_IMODE(path.stat().st_mode):04o}",
            }
        )
    manifest = {
        "schema": "coglink.package/v2",
        "component": "center",
        "version": VERSION,
        "center_id": None,
        "api_version": "v1",
        "platform": f"linux-{arch}",
        "built_at": "2026-11-25T00:00:00.000Z",
        "commit": "test",
        "reproducible": False,
        "secrets": {"embedded": False, "rotation": "none"},
        "files": files,
    }
    manifest_path = pkg / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    lines = []
    for path in sorted(pkg.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS":
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.relative_to(pkg).as_posix()}")
    (pkg / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fake_install_package(
    tmp_path: Path,
    *,
    public_url: str | None = None,
    standalone_compose: bool = False,
    legacy_compose_images_status: int | None = None,
    arch: str | None = None,
) -> tuple[Path, Path]:
    """构造一个最小发布包，并用 PATH stub 跑通 install.sh（不碰 Docker/网络）。"""
    pkg = tmp_path / "center"
    pkg.mkdir()
    for name in ("install.sh", "uninstall.sh", "center.yaml.example"):
        shutil.copy2(ROOT / "ops" / "docker" / "center" / name, pkg / name)
    if public_url is not None:
        example = pkg / "center.yaml.example"
        text = example.read_text(encoding="utf-8")
        text = text.replace(
            f'public_url: "{PLACEHOLDER_PUBLIC_URL}"',
            f'public_url: "{public_url}"',
            1,
        )
        example.write_text(text, encoding="utf-8")
    images = pkg / "images"
    images.mkdir()
    machine = platform.machine().lower()
    arch = arch or ("arm64" if machine in {"aarch64", "arm64"} else "amd64")
    compose = INSTALL.with_name(f"compose-{arch}.yaml").read_text(encoding="utf-8")
    compose = compose.replace("@VERSION@", VERSION)
    (pkg / "compose.yaml").write_text(compose, encoding="utf-8")
    image = yaml.safe_load(compose)["services"]["center"]["image"]
    (images / f"coglink-center-{VERSION}-linux-{arch}.tar").write_bytes(b"fake-image")
    certs = images / "certs"
    certs.mkdir()
    (certs / "coglink-center-ca.crt").write_text(CA_PEM, encoding="utf-8")
    if public_url is not None:
        build_center_info(
            center_yaml=pkg / "center.yaml.example",
            public_url=public_url,
            ca_file=certs / "coglink-center-ca.crt",
            out=certs / "center-info.yaml",
            center_id=CENTER_ID,
            version=VERSION,
        )
    _write_package_metadata(pkg, arch=arch)
    (pkg / "data").mkdir()
    config = yaml.safe_load((pkg / "center.yaml.example").read_text(encoding="utf-8"))
    config["tokens"] = {"edge_enroll": EDGE_TOKEN, "admin": ADMIN_TOKEN}
    config["admin"]["password"] = "fixture-password"
    (pkg / "data" / "center.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "uname", f"#!/bin/bash\nprintf '%s\\n' {arch}\n")
    docker_stub = (
        "#!/usr/bin/env bash\n"
        "set -u\n"
        'if [ -n "${COGLINK_DOCKER_LOG:-}" ]; then\n'
        '  printf "%s\\n" "$*" >>"$COGLINK_DOCKER_LOG"\n'
        "fi\n"
        'if [ "${1:-}" = "compose" ]; then\n'
        "  shift\n"
        "  while [ $# -gt 0 ]; do\n"
        '    case "$1" in\n'
        '      -f) compose_file="$2"; shift 2 ;;\n'
        "      version) printf 'Docker Compose version v2.24.0\\n'; exit 0 ;;\n"
        '      config) [ "$2" = "--images" ] || exit 0; '
        '        if [ -n "${COGLINK_LEGACY_COMPOSE_IMAGES_STATUS:-}" ]; then '
        '          printf "Usage: config [options]\\n" >&2; '
        '          exit "$COGLINK_LEGACY_COMPOSE_IMAGES_STATUS"; fi; '
        f"        printf '%s\\n' '{image}'; exit 0 ;;\n"
        "      exec) exit 23 ;;\n"
        "      ps) exit 0 ;;\n"
        "      up)\n"
        '        cp "$compose_file" "$COGLINK_DOCKER_LOG.compose"\n'
        '        if [ -n "${COGLINK_TEST_INSTALL_GATE:-}" ] && '
        'mkdir "$COGLINK_TEST_INSTALL_GATE" 2>/dev/null; then\n'
        '          until [ -f "$COGLINK_TEST_INSTALL_GATE/release" ]; do /bin/sleep 0.02; done\n'
        "        fi\n"
        "        exit 0 ;;\n"
        "      down|restart|logs) exit 0 ;;\n"
        "      *) shift ;;\n"
        "    esac\n"
        "  done\n"
        "  exit 0\n"
        "fi\n"
        'case "${1:-}" in\n'
        "  load) printf 'Loaded image\\n'; exit 0 ;;\n"
        "  run)\n"
        '    [ "$2 $3 $4 $5 $6 $7 $8 $9 ${11}" = "--rm -i --network none --pull never '
        '--entrypoint coglink-center check-config" ] || exit 24\n'
        f'    [ "${{10}}" = "{image}" ] || exit 24\n'
        '    shift 10\n'
        '    exec "$COGLINK_TEST_PYTHON" -m coglink.center "$@" ;;\n'
        "  ps|inspect) exit 0 ;;\n"
        "esac\n"
        "exit 0\n"
    )
    if standalone_compose or legacy_compose_images_status is not None:
        _write_exec(bin_dir / "docker-with-compose", docker_stub)
        standalone = '#!/usr/bin/env bash\n'
        if legacy_compose_images_status is not None:
            standalone += (
                'if [ "$1" = version ]; then printf "1.29.2\\n"; exit 0; fi\n'
                f'export COGLINK_LEGACY_COMPOSE_IMAGES_STATUS={legacy_compose_images_status}\n'
            )
        standalone += 'exec "$(dirname "$0")/docker-with-compose" compose "$@"\n'
        _write_exec(bin_dir / "docker-compose", standalone)
        docker_stub = docker_stub.replace(
            'if [ "${1:-}" = "compose" ]; then\n',
            'if [ "${1:-}" = "compose" ]; then exit 1; fi\nif false; then\n',
        )
    _write_exec(bin_dir / "docker", docker_stub)
    _write_exec(bin_dir / "curl", "#!/usr/bin/env bash\nprintf '200'\n")
    _write_exec(
        bin_dir / "ss",
        "#!/usr/bin/env bash\n"
        "printf 'State Recv-Q Send-Q Local Address:Port Peer Address:Port\\n'\n",
    )
    _write_exec(bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n")
    return pkg, bin_dir


def _run_install(
    pkg: Path,
    bin_dir: Path,
    *,
    host_port: str | None = None,
    trace: bool = False,
    args: tuple[str, ...] = (),
    wait_seconds: str = "5",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("COGLINK_CENTER_HOST_PORT", None)
    if host_port is not None:
        env["COGLINK_CENTER_HOST_PORT"] = host_port
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["WAIT_SECONDS"] = wait_seconds
    env["COGLINK_DOCKER_LOG"] = str(bin_dir / "docker.log")
    env["COGLINK_TEST_PYTHON"] = sys.executable
    return subprocess.run(
        ["bash", *(["-x"] if trace else []), str(pkg / "install.sh"), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=15,
    )


def _generate(
    tmp_path: Path,
    center_yaml: Path,
    ca_file: Path | None,
    *extra: object,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "data" / "center-info.yaml"
    ca_args = ("--ca-file", ca_file) if ca_file is not None else ()
    result = _run(
        "--center-yaml",
        center_yaml,
        *ca_args,
        "--version",
        VERSION,
        "--center-id",
        CENTER_ID,
        "--out",
        out,
        *extra,
    )
    return result, out


@pytest.fixture(scope="module")
def tls_certificates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("openssl") is None:
        pytest.skip("证书链测试需要 openssl")
    directory = tmp_path_factory.mktemp("center-tls")

    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=directory, capture_output=True, check=True)

    ca_extensions = (
        "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n"
    )
    (directory / "root.cnf").write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ca\n[dn]\n[ca]\n" + ca_extensions,
        encoding="utf-8",
    )
    # 两张 CA 使用相同的 subject，确保脚本验证签名，而非只比较签发者名称。
    for name in ("site", "package"):
        openssl(
            "req",
            "-config",
            "root.cnf",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=Center Test CA",
            "-keyout",
            f"{name}.key",
            "-out",
            f"{name}.crt",
        )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=center.example",
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "site.crt",
        "-CAkey",
        "site.key",
        "-set_serial",
        "1",
        "-days",
        "2",
        "-out",
        "server.crt",
    )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=Intermediate CA",
        "-keyout",
        "intermediate.key",
        "-out",
        "intermediate.csr",
    )
    for name, issuer, csr, extensions in (
        ("intermediate", "site", "intermediate", ca_extensions),
        (
            "chained-leaf",
            "intermediate",
            "server",
            "subjectAltName=DNS:center.example,IP:127.0.0.1\n",
        ),
    ):
        extfile = directory / f"{name}.ext"
        extfile.write_text(extensions + "authorityKeyIdentifier=keyid:always\n", encoding="utf-8")
        openssl(
            "x509",
            "-req",
            "-in",
            f"{csr}.csr",
            "-CA",
            f"{issuer}.crt",
            "-CAkey",
            f"{issuer}.key",
            "-set_serial",
            "2",
            "-days",
            "2",
            "-extfile",
            extfile.name,
            "-out",
            f"{name}.crt",
        )
    return directory


@pytest.mark.parametrize(
    "mode", ["implicit", "wrong", "site", "override", "leaf_only", "issuer_file", "auto"]
)
def test_site_tls_chain_guards_center_info(
    tmp_path: Path, tls_certificates: Path, mode: str
) -> None:
    center_yaml, _ = _stage(tmp_path)
    site_ca = tmp_path / "ca.crt"
    package_ca = tmp_path / "certs" / "coglink-center-ca.crt"
    if mode != "auto":
        package_ca.parent.mkdir()
        shutil.copy2(tls_certificates / "package.crt", package_ca)
    if mode != "leaf_only":
        shutil.copy2(tls_certificates / "site.crt", site_ca)
    site_leaf = (tls_certificates / "server.crt").read_bytes()
    server_cert = tmp_path / "server.crt"
    if mode in {"leaf_only", "issuer_file", "auto"}:
        server_cert.write_bytes(site_leaf)
    else:
        server_cert.write_bytes(site_leaf + site_ca.read_bytes())
    selected_ca = {"implicit": None, "auto": None, "site": site_ca}.get(mode, package_ca)
    extra: tuple[object, ...] = ()
    if mode == "site":
        server_cert = server_cert.rename(tmp_path / "proxy.pem")
        extra = ("--server-cert-file", server_cert)
    elif mode == "auto":
        server_cert.rename(tmp_path / "proxy.pem")
        with center_yaml.open("a", encoding="utf-8") as config:
            config.write("tls:\n  cert_file: proxy.pem\n")
    elif mode == "override":
        extra = ("--allow-ca-mismatch",)
    result, out = _generate(tmp_path, center_yaml, selected_ca, *extra)

    if mode not in {"site", "auto"}:
        assert "站点 TLS 证书链校验失败" in result.stderr
        expected = tls_certificates / ("server.crt" if mode == "leaf_only" else "site.crt")
        for cert in (package_ca, expected):
            fingerprint = (
                subprocess.check_output(
                    ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
                    text=True,
                )
                .strip()
                .split("=", 1)[1]
            )
            assert fingerprint in result.stderr
    if mode in {"implicit", "wrong", "leaf_only", "issuer_file"}:
        assert result.returncode != 0
        assert not out.exists()
    else:
        assert result.returncode == 0, result.stderr
        data = yaml.safe_load(out.read_text(encoding="utf-8"))
        expected_ca = package_ca if mode == "override" else site_ca
        assert data["tls"]["ca_pem"] == expected_ca.read_text(encoding="utf-8")
        if mode == "override":
            assert "警告（--allow-ca-mismatch）" in result.stderr


@pytest.mark.parametrize("anchor", ["site", "intermediate", "chained-leaf", "leaf-in-bundle"])
def test_center_info_tls_with_intermediate_ca(
    tmp_path: Path, tls_certificates: Path, anchor: str
) -> None:
    center_yaml, _ = _stage(tmp_path)
    leaf = tls_certificates / "chained-leaf.crt"
    intermediate = tls_certificates / "intermediate.crt"
    site_chain = tmp_path / "proxy.pem"
    site_chain.write_bytes(leaf.read_bytes() + intermediate.read_bytes())
    ca_file = tls_certificates / f"{anchor}.crt"
    if anchor == "leaf-in-bundle":
        ca_file = tmp_path / "ca-bundle.pem"
        ca_file.write_bytes(intermediate.read_bytes() + leaf.read_bytes())

    result, out = _generate(
        tmp_path, center_yaml, ca_file, "--server-cert-file", site_chain
    )

    if anchor in {"chained-leaf", "leaf-in-bundle"}:
        assert result.returncode != 0
        assert "CA 文件含有站点叶证书" in result.stderr
        assert not out.exists()
        return

    assert result.returncode == 0, result.stderr
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    exported_ca = data["tls"]["ca_pem"]
    assert exported_ca == ca_file.read_text(encoding="utf-8")

    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(site_chain, tls_certificates / "server.key")
    client_context = inline_ca_context(exported_ca)
    server_socket, client_socket = socket.socketpair()
    with server_socket, client_socket, ThreadPoolExecutor(max_workers=1) as pool:
        server_socket.settimeout(5)
        client_socket.settimeout(5)
        server = pool.submit(server_context.wrap_socket, server_socket, server_side=True)
        with client_context.wrap_socket(client_socket, server_hostname="center.example"):
            server.result(timeout=5).close()


@pytest.mark.parametrize(
    "scenario", ["valid", "wrong-ca", "pending", "blank-token", "invalid-env-ca"]
)
async def test_client_doctor_checks_tls_using_only_configured_site_ca(
    tmp_path: Path,
    tls_certificates: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    site_ca = (tls_certificates / "site.crt").read_text(encoding="utf-8")
    chain = tmp_path / "server-chain.crt"
    chain.write_bytes(
        (tls_certificates / "chained-leaf.crt").read_bytes()
        + (tls_certificates / "intermediate.crt").read_bytes()
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain, tls_certificates / "server.key")

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "bin/coglink-client")])
    if scenario == "wrong-ca":
        # A legacy directory CA would make this handshake succeed with the wrong inline CA.
        (tmp_path / "certs").mkdir()
        (tmp_path / "certs/coglink-center-ca.crt").write_text(site_ca, encoding="utf-8")
        site_ca = (tls_certificates / "package.crt").read_text(encoding="utf-8")
    if scenario == "invalid-env-ca":
        monkeypatch.setenv("COGLINK__CENTER__CA_PEM", "invalid")

    tls_handshakes = 0

    def record_handshake(
        _socket: ssl.SSLSocket, _name: str | None, _context: ssl.SSLContext
    ) -> None:
        nonlocal tls_handshakes
        tls_handshakes += 1

    context.set_servername_callback(record_handshake)

    def close_after_handshake(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(close_after_handshake, "127.0.0.1", 0, ssl=context)
    async with server:
        port = server.sockets[0].getsockname()[1]
        config = tmp_path / "client.yaml"
        payload = {
            "version": 1,
            "client": {"id": "client-ca", "name": "TLS test"},
            "center": {
                "ws_url": f"wss://127.0.0.1:{port}/ws/v1/client",
                "api_url": f"https://127.0.0.1:{port}/api/v1",
                "ca_pem": site_ca,
                "tls_verify": True,
                "connect_timeout_ms": 5000,
            },
            "credentials": {"token_store": "inline", "token": "test-token"},
            "knowledge": {"node_id": "client-ca", "state_dir": str(tmp_path / "state")},
            "logging": {"file": str(tmp_path / "logs/client.log")},
        }
        if scenario == "pending":
            payload["client"] = {"id": "__enroll__", "name": "__enroll__"}
            payload["knowledge"]["node_id"] = "__enroll__"
        if scenario in {"pending", "blank-token"}:
            payload["credentials"]["token"] = ""
        config.write_text(yaml.safe_dump(payload), encoding="utf-8")
        result = await asyncio.to_thread(client_main, ["doctor", "--config", str(config)])

    output = capsys.readouterr()
    assert "SSL_CERT_FILE" not in os.environ
    if scenario == "valid":
        assert result == 0, output.out
        assert "TLS 证书链：通过" in output.out
        assert tls_handshakes == 1
    elif scenario == "wrong-ca":
        assert result == 1, output.out
        assert "TLS 证书链：失败" in output.out
        assert "CERTIFICATE_VERIFY_FAILED" in output.out
        assert tls_handshakes == 1
    elif scenario in {"pending", "blank-token"}:
        assert result == 1
        assert "待登记" in output.err
        assert "client_token：已配置" not in output.out
        assert tls_handshakes == 0
    else:
        assert result == 2
        assert "center.ca_pem" in output.err
        assert tls_handshakes == 0


def test_generates_token_free_contract_v1(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file)

    assert result.returncode == 0, result.stderr
    assert str(out) in result.stdout
    # 不允许把任何令牌打进 stdout/stderr。
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700

    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["schema"] == "coglink.center-info/v1"
    assert data["center_id"] == CENTER_ID
    assert data["version"] == VERSION
    assert data["api_version"] == "v1"
    assert data["server"] == {
        "public_url": PUBLIC_URL,
        "client_ws_url": "wss://center.example:10083/ws/v1/client",
        "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
        "api_url": "https://center.example:10083/api/v1",
        "edge_enroll_url": "https://center.example:10083/api/v1/edge/enroll",
    }
    assert data["tls"]["verify"] is True
    assert data["tls"]["ca_pem"].strip() == CA_PEM.strip()
    assert data["tokens"] == {"client_id": CLIENT_ID}


def test_existing_center_info_is_not_overwritten(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file)
    assert result.returncode == 0, result.stderr
    before = out.read_bytes()

    again = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert again.returncode != 0
    assert "已存在" in again.stderr
    assert out.read_bytes() == before


def test_verify_accepts_edge_rotation_and_rejects_client_id_change(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file)
    assert result.returncode == 0, result.stderr

    ok = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert ok.returncode == 0, ok.stderr

    center_yaml.write_text(center_yaml.read_text().replace(EDGE_TOKEN, "edge_enroll-" + "d" * 32))
    rotated = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert rotated.returncode == 0, rotated.stderr

    _write_center_yaml(center_yaml, client_id="changed-client")
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "tokens.client_id" in changed.stderr


def test_verify_rejects_ca_change(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file)
    assert result.returncode == 0, result.stderr

    ca_file.write_text(OTHER_CA_PEM, encoding="utf-8")
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ca_pem" in changed.stderr


def test_verify_refresh_version_keeps_identity_and_tokens(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    out = tmp_path / "data" / "center-info.yaml"
    first = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        "1.0.0",
        "--center-id",
        CENTER_ID,
        "--out",
        out,
    )
    assert first.returncode == 0, first.stderr
    before = yaml.safe_load(out.read_text(encoding="utf-8"))

    refreshed = _run(
        "--verify",
        "--refresh-version",
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert refreshed.returncode == 0, refreshed.stderr
    after = yaml.safe_load(out.read_text(encoding="utf-8"))

    assert after["version"] == VERSION
    assert after["center_id"] == before["center_id"] == CENTER_ID
    assert after["tokens"] == before["tokens"]
    assert after["tls"] == before["tls"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_verify_rejects_malformed_existing_center_id(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file)
    assert result.returncode == 0, result.stderr
    out.write_text(
        out.read_text(encoding="utf-8").replace(CENTER_ID, "not-a-ulid"),
        encoding="utf-8",
    )

    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ULID" in changed.stderr


def test_validate_needs_no_admin_token_and_writes_nothing(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    out = tmp_path / "data" / "center-info.yaml"
    result = _run(
        "--validate",
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert result.returncode == 0, result.stderr
    assert not out.exists()


def test_validate_without_out_writes_nothing(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result = _run(
        "--validate",
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--version",
        VERSION,
    )

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "data" / "center-info.yaml").exists()


def test_legacy_center_yaml_without_client_id_uses_config_client(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    _write_center_yaml(center_yaml, client_id=None)
    before = center_yaml.read_bytes()

    result, out = _generate(tmp_path, center_yaml, ca_file)

    assert result.returncode == 0, result.stderr
    assert "config-client" in result.stderr
    assert "不打印任何令牌" in result.stderr
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["tokens"] == {"client_id": "config-client"}
    assert center_yaml.read_bytes() == before
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr


def test_rejects_http_public_url(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    result, _out = _generate(
        tmp_path, center_yaml, ca_file, "--public-url", "http://center.example"
    )
    assert result.returncode != 0
    assert "https" in result.stderr


def test_rejects_private_key_in_ca_file(tmp_path: Path) -> None:
    center_yaml, ca_file = _stage(tmp_path)
    ca_file.write_text(
        "-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n"
        "-----BEGIN " + "PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    result, _out = _generate(tmp_path, center_yaml, ca_file)
    assert result.returncode != 0
    assert "私钥" in result.stderr


def test_install_creates_key_once_without_ca_or_site_metadata(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)

    key = pkg / "data" / "secret_key"
    check = _run_install(pkg, bin_dir, args=("--check",))
    assert check.returncode == 0, check.stderr
    assert "正式安装会生成" in check.stdout
    assert not key.exists()

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    assert not (pkg / "data" / "center-info.yaml").exists()
    assert not (pkg / "data" / "credentials.txt").exists()
    generated = key.read_bytes()
    assert len(generated) == 32
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert not (pkg / "data" / "coglink-center-ca.crt").exists()
    assert "安装完成" in result.stdout
    assert "http://127.0.0.1:8080/admin/login" in result.stdout
    assert (bin_dir / "docker.log.compose").read_bytes() == (pkg / "compose.yaml").read_bytes()

    again = _run_install(pkg, bin_dir)
    assert again.returncode == 0, again.stderr
    assert key.read_bytes() == generated


def test_install_can_retry_after_interrupted_key_write(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    _write_exec(bin_dir / "head", "#!/bin/bash\nprintf partial-key\nexit 1\n")

    result = _run_install(pkg, bin_dir)
    assert result.returncode != 0
    assert not (pkg / "data" / "secret_key").exists()
    assert not list((pkg / "data").glob(".secret_key.*"))
    assert "up -d" not in (bin_dir / "docker.log").read_text()

    (bin_dir / "head").unlink()
    retry = _run_install(pkg, bin_dir)
    assert retry.returncode == 0, retry.stderr
    assert (pkg / "data" / "secret_key").stat().st_size == 32


def test_install_reuses_host_port_and_preserves_release_checksums(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    release_files = [pkg / name for name in ("compose.yaml", "manifest.json", "SHA256SUMS")]
    original = [path.read_bytes() for path in release_files]

    attempts = [
        ("18080", "18080"), ("18080", "18080"), (None, "18080"),
        ("8080", "8080"), (None, "8080"),
    ]
    for explicit_port, expected in attempts:
        if explicit_port is None:
            (pkg / "data" / ".compose.runtime.yaml").unlink()
        result = _run_install(pkg, bin_dir, host_port=explicit_port)

        assert result.returncode == 0, result.stderr
        assert f"http://127.0.0.1:{expected}/admin/login" in result.stdout
        runtime = yaml.safe_load((bin_dir / "docker.log.compose").read_text(encoding="utf-8"))
        assert runtime["services"]["center"]["ports"] == [f"{expected}:8080"]
        assert (pkg / "data" / ".install-state").read_text(encoding="utf-8") == f"{expected}\n"
        assert [path.read_bytes() for path in release_files] == original


def test_install_ignores_non_image_checksums_before_applying_host_port(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    compose = pkg / "compose.yaml"
    with compose.open("a", encoding="utf-8") as handle:
        handle.write("# modified after packaging\n")
    sums = pkg / "SHA256SUMS"
    image_checksum = next(line for line in sums.read_text().splitlines() if "  images/" in line
                          and line.endswith(".tar"))
    sums.write_text(f"{image_checksum}\n")

    result = _run_install(pkg, bin_dir, host_port="18080")

    assert result.returncode == 0, result.stderr
    assert (pkg / "data" / ".compose.runtime.yaml").exists()
    assert "load " in (bin_dir / "docker.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("images_status", [0, 1], ids=["empty-output", "nonzero-exit"])
@pytest.mark.parametrize(
    ("arch", "tag_suffix"), [("amd64", ""), ("arm64", "-arm64")], ids=["amd64", "arm64"],
)
def test_legacy_compose_loads_checks_starts_and_stops(
    tmp_path: Path, images_status: int, arch: str, tag_suffix: str,
) -> None:
    pkg, bin_dir = _fake_install_package(
        tmp_path, legacy_compose_images_status=images_status, arch=arch,
    )
    result = _run_install(pkg, bin_dir, args=("--check",))
    assert result.returncode == 0, result.stderr
    assert "Center 配置校验通过" in result.stdout
    assert "compose: docker-compose  (1.29.2)" in result.stdout
    calls = (bin_dir / "docker.log").read_text()
    assert f"coglink-center:{VERSION}{tag_suffix} check-config" in calls
    assert "up -d" not in calls

    result = _run_install(pkg, bin_dir, host_port="18080")
    assert result.returncode == 0, result.stderr
    calls = (bin_dir / "docker.log").read_text()
    assert ".compose.runtime.yaml up -d" in calls
    assert ".compose.runtime.yaml ps -q center" in calls
    assert ".compose.runtime.yaml config -q" in calls

    _write_exec(bin_dir / "curl", "#!/bin/bash\nprintf 503\n")
    result = _run_install(pkg, bin_dir, wait_seconds="0")
    assert result.returncode == 1
    assert ".compose.runtime.yaml logs --tail 60 center" in (bin_dir / "docker.log").read_text()

    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "COGLINK_DOCKER_LOG": str(bin_dir / "docker.log")}
    result = subprocess.run(["bash", str(pkg / "uninstall.sh")], env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert ".compose.runtime.yaml down" in (bin_dir / "docker.log").read_text()
    assert (pkg / "data" / "center.yaml").is_file()


@pytest.mark.parametrize("port", ["", "0", "65536", "18080:8081"])
def test_install_rejects_invalid_host_port(tmp_path: Path, port: str) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)

    result = _run_install(pkg, bin_dir, host_port=port)

    assert result.returncode != 0
    assert "必须为 1–65535" in result.stderr
    assert not (pkg / "data" / ".compose.runtime.yaml").exists()
    assert "load " not in (bin_dir / "docker.log").read_text(encoding="utf-8")


def test_site_template_validates_without_being_packaged_or_installed(tmp_path: Path) -> None:
    fixture, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    arch = "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "amd64"
    archive = build_center_package(
        arch=arch, version=VERSION, out=tmp_path,
        image_tar=fixture / "images" / f"coglink-center-{VERSION}-linux-{arch}.tar",
        center_info=fixture / "images" / "certs" / TEMPLATE_FILENAME,
        public_url=PUBLIC_URL,
    )
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    pkg = tmp_path / archive.stem
    expected = {
        "center.yaml.example", "compose.yaml", "data", "images",
        "install.sh", "manifest.json", "SHA256SUMS", "uninstall.sh",
    }
    assert {entry.name for entry in pkg.iterdir()} == expected
    assert not list((pkg / "data").iterdir())
    shutil.copyfile(fixture / "data" / "center.yaml", pkg / "data" / "center.yaml")

    result = _run_install(pkg, bin_dir, host_port="18080")

    assert result.returncode == 0, result.stderr + result.stdout
    assert not (pkg / "images" / "certs" / TEMPLATE_FILENAME).exists()
    assert not (pkg / "data" / TEMPLATE_FILENAME).exists()
    assert PUBLIC_URL not in (pkg / "center.yaml.example").read_text()
    assert not (pkg / "data" / "coglink-center-ca.crt").exists()
    assert {entry.name for entry in pkg.iterdir()} == expected
    assert (pkg / "data" / ".compose.runtime.yaml").is_file()
    center_yaml = yaml.safe_load((pkg / "data" / "center.yaml").read_text(encoding="utf-8"))
    assert "client" not in center_yaml["tokens"]
    assert "/admin/clients" in result.stdout
    assert (pkg / "data" / "center.yaml").stat().st_mode & 0o777 == 0o600
    for secret in (center_yaml["tokens"]["edge_enroll"], ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr

    calls = (bin_dir / "docker.log").read_text(encoding="utf-8").splitlines()
    assert not any("exec" in line for line in calls)


@pytest.mark.parametrize("prebuilt", [False, True])
def test_install_configured_admin_token(tmp_path: Path, prebuilt: bool) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "data" / "center.yaml"
    token = ADMIN_TOKEN
    info = pkg / "data" / "center-info.yaml"
    if prebuilt:
        release = load_release(ROOT / "release.yaml")
        client_version = release.group_version("client")
        admin_version = release.group_version("center")
        ca = pkg / "images" / "certs" / "coglink-center-ca.crt"
        args = (
            "--center-yaml", config, "--ca-file", ca,
             "--center-id", CENTER_ID, "--version", admin_version, "--out", info,
        )
        assert _run(*args, "--validate").returncode == 0
        assert not info.exists()
        offline = _run(*args)
        assert offline.returncode == 0, offline.stderr
        assert token not in offline.stdout + offline.stderr
        assert not (bin_dir / "docker.log").exists()
        assert yaml.safe_load(info.read_text())["center_id"] == CENTER_ID
        assert yaml.safe_load(info.read_text())["tokens"] == {"client_id": "config-client"}
        packages = tmp_path / "packages"
        commands = (
             ["export_skills_v2.py", "--center-id", CENTER_ID, "--ca-file", str(ca),
             "--version", client_version,
             "--out", str(packages), "--step", "client-skill"],
            ["export_skills_v2.py", "--center-id", CENTER_ID, "--ca-file", str(ca),
             "--version", admin_version,
             "--out", str(packages), "--step", "admin"],
            ["verify_v2_packages.py", "--packages", str(packages), "--expect-center-id",
             CENTER_ID, "--entry", "client-skill", "--entry", "admin"],
        )
        for script, *flags in commands:
            checked = subprocess.run(
                [sys.executable, str(ROOT / "tools" / script), *flags],
                cwd=ROOT, capture_output=True, text=True, check=False, timeout=15,
            )
            assert token not in checked.stdout + checked.stderr
            assert checked.returncode == 0, checked.stdout + checked.stderr
        for archive in packages.glob("*.zip"):
            with zipfile.ZipFile(archive) as exported:
                for metadata in ("manifest.json", "SHA256SUMS"):
                    assert token.encode() not in exported.read(f"{archive.stem}/{metadata}")
                if archive.name.startswith("CogLink-Admin-"):
                    admin = yaml.safe_load(exported.read(f"{archive.stem}/admin.yaml"))
                    assert admin["credentials"]["admin_token"] == "admin-" + "0" * 32
                else:
                    assert all(
                        token.encode() not in exported.read(name) for name in exported.namelist()
                    )

    before = info.read_bytes() if prebuilt else None
    for _ in range(2):
        result = _run_install(pkg, bin_dir, trace=True)
        assert result.returncode == 0, result.stderr + result.stdout
        assert token not in result.stdout + result.stderr
        assert (info.read_bytes() if info.exists() else None) == before
    assert "exec" not in (bin_dir / "docker.log").read_text(encoding="utf-8")
    assert token not in (pkg / "manifest.json").read_text()
    assert token not in (pkg / "SHA256SUMS").read_text()

    config.write_text(config.read_text().replace(token, "admin-" + "d" * 32))
    rotated = _run_install(pkg, bin_dir)
    assert rotated.returncode == 0, rotated.stderr
    assert (info.read_bytes() if info.exists() else None) == before


def test_install_copies_template_without_injecting_credentials(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config = pkg / "data" / "center.yaml"
    config.unlink()
    config.parent.rmdir()
    example = pkg / "center.yaml.example"
    payload = yaml.safe_load(example.read_text())
    assert payload["tokens"] == {
        "edge_enroll": "edge_enroll-" + "0" * 32,
        "admin": "admin-" + "0" * 32,
    }
    assert payload["admin"] == {"username": "admin", "password": "coglink"}

    check = _run_install(pkg, bin_dir, args=("--check",))
    assert check.returncode != 0
    assert "tokens.edge_enroll 与 tokens.admin" in check.stderr
    assert "密码仍为默认值" in check.stderr
    assert not config.exists()
    assert not (pkg / "data").exists()

    result = _run_install(pkg, bin_dir)
    assert result.returncode != 0
    assert config.read_bytes() == example.read_bytes()
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert "up -d" not in (bin_dir / "docker.log").read_text()

    payload["tokens"] = {"edge_enroll": EDGE_TOKEN, "admin": ADMIN_TOKEN}
    payload["admin"]["password"] = "fixture-password"
    config.write_text(yaml.safe_dump(payload, sort_keys=False))
    assert _run_install(pkg, bin_dir, args=("--check",)).returncode == 0
    assert _run_install(pkg, bin_dir).returncode == 0
    assert "  center.yaml.example\n" in (pkg / "SHA256SUMS").read_text()
    assert "  center.yaml\n" not in (pkg / "SHA256SUMS").read_text()


@pytest.mark.parametrize("flow", [False, True], ids=["section-comments", "flow-mappings"])
def test_install_check_reads_yaml_like_center(tmp_path: Path, flow: bool) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config = pkg / "data" / "center.yaml"
    source = (pkg / "center.yaml.example").read_text(encoding="utf-8")
    if flow:
        data = yaml.safe_load(source)
        sections = {key: data.pop(key) for key in ("tokens", "admin")}
        text = yaml.safe_dump(data) + yaml.safe_dump(sections, default_flow_style=None)
    else:
        text = source.replace("tokens:\n", "tokens: # Credentials\n")
        text = text.replace("\nadmin:\n", "\nadmin: # Login\n")
    config.write_text(text, encoding="utf-8")

    result = _run_install(pkg, bin_dir, args=("--check",))

    assert result.returncode != 0
    assert "请替换" in result.stderr
    assert "tokens.edge_enroll 与 tokens.admin" in result.stderr
    assert "密码仍为默认值" in result.stderr
    assert not (pkg / "data" / "secret_key").exists()
    assert "up -d" not in (bin_dir / "docker.log").read_text()


def test_install_check_rejects_malformed_yaml_without_printing_credential(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config = pkg / "data" / "center.yaml"
    secret = "fake-password-with-unclosed-yaml-quote"
    text = config.read_text(encoding="utf-8").replace("fixture-password", f'"{secret}')
    config.write_text(text, encoding="utf-8")

    result = _run_install(pkg, bin_dir, args=("--check",))

    assert result.returncode != 0
    assert "不是合法 YAML" in result.stderr
    assert secret not in result.stdout + result.stderr


@pytest.mark.parametrize("empty_yaml", ['""', "null", " # 未预设"])
def test_install_accepts_explicitly_empty_client_token(tmp_path: Path, empty_yaml: str) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "data" / "center.yaml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "tokens:\n", f"tokens:\n  client: {empty_yaml}\n"
        ),
        encoding="utf-8",
    )

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    parsed = CenterConfig.model_validate(yaml.safe_load(config.read_text(encoding="utf-8")))
    assert parsed.tokens is not None and parsed.tokens.client is None
    assert not (pkg / "data" / TEMPLATE_FILENAME).exists()


def test_configured_edge_token_is_private_and_reinstall_preserves_it(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL, standalone_compose=True)

    result = _run_install(pkg, bin_dir, trace=True)

    assert result.returncode == 0, result.stderr
    assert "compose: docker-compose " in result.stdout
    config = pkg / "data" / "center.yaml"
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["tokens"]["edge_enroll"] == EDGE_TOKEN
    assert EDGE_TOKEN not in (bin_dir / "docker.log").read_text(encoding="utf-8")
    log = tmp_path / "install.log"
    log.write_text(result.stdout + result.stderr, encoding="utf-8")
    token_file = tmp_path / "edge-test.token"
    token_file.write_text(EDGE_TOKEN + "\n", encoding="utf-8")
    args = ["bash", str(INSTALL.with_name("verify.sh")), str(log), str(token_file)]
    verification = subprocess.run(args, capture_output=True, text=True, check=False)
    assert verification.returncode == 0, verification.stdout + verification.stderr
    with log.open("a", encoding="utf-8") as handle:
        handle.write(EDGE_TOKEN + "\n")
    verification = subprocess.run(args, capture_output=True, text=True, check=False)
    assert verification.returncode == 1
    assert EDGE_TOKEN not in verification.stdout + verification.stderr

    prior = config.read_bytes()
    result = _run_install(pkg, bin_dir)
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == prior
    updated = prior.replace(EDGE_TOKEN.encode(), ("edge_enroll-" + "d" * 32).encode())
    config.write_bytes(updated)
    result = _run_install(pkg, bin_dir)
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == updated


def test_concurrent_install_rejects_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    gate = tmp_path / "first-install-in-compose-up"
    monkeypatch.setenv("COGLINK_TEST_INSTALL_GATE", str(gate))

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(
            _run_install, pkg, bin_dir
        )
        deadline = time.monotonic() + 5
        while not gate.is_dir() and not first.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            assert gate.is_dir(), "首次安装应到达 Compose up"
            second = _run_install(
                pkg, bin_dir
            )
            assert second.returncode != 0
            assert "此部署目录已有安装正在进行" in second.stderr
        finally:
            gate.mkdir(exist_ok=True)
            (gate / "release").touch()
        result = first.result()

    assert result.returncode == 0, result.stderr
    config = yaml.safe_load((pkg / "data" / "center.yaml").read_text(encoding="utf-8"))
    assert config["tokens"]["edge_enroll"] == EDGE_TOKEN
    assert not (pkg / "data" / TEMPLATE_FILENAME).exists()
    assert _run_install(pkg, bin_dir).returncode == 0


def test_install_ignores_legacy_credential_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "data" / "center.yaml"
    before = config.read_bytes()
    monkeypatch.setenv("ADMIN_PASSWORD", "unused-password")
    monkeypatch.setenv("COGLINK_EDGE_ENROLL_TOKEN", "unused-edge-token")
    monkeypatch.setenv("COGLINK_ADMIN_TOKEN_FILE", "/unused-file")

    result = _run_install(pkg, bin_dir, trace=True)

    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == before
    assert "unused-" not in result.stdout + result.stderr
    assert "exec" not in (bin_dir / "docker.log").read_text()


def test_install_leaves_unrecognized_existing_metadata_untouched(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    info = pkg / "data" / TEMPLATE_FILENAME
    info.write_text("legacy metadata: [\n")
    info.chmod(0o640)

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    assert info.read_text() == "legacy metadata: [\n"
    assert stat.S_IMODE(info.stat().st_mode) == 0o640


@pytest.mark.parametrize("at_root", [True, False], ids=["root-config", "data-config"])
def test_upgrade_into_extracted_center_package(tmp_path: Path, at_root: bool) -> None:
    old, bin_dir = _fake_install_package(tmp_path)
    data = old / "data"
    config = data / "center.yaml"
    config.write_text(config.read_text().replace(PLACEHOLDER_PUBLIC_URL, PUBLIC_URL))
    ca = old / "images" / "certs" / "coglink-center-ca.crt"
    info = data / TEMPLATE_FILENAME
    result = _run("--center-yaml", config, "--ca-file", ca,
                  "--center-id", CENTER_ID, "--version", "1.0.0", "--out", info)
    assert result.returncode == 0, result.stderr
    old_info = info.read_text()
    key = data / "secret_key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    database = data / "admin.db"
    database.write_bytes(b"preserved database fixture")
    artifacts = {path.name: path.read_bytes() for path in (config, key, database)}
    if at_root:
        config.rename(old / config.name)

    arch = "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "amd64"
    archive = build_center_package(
        arch=arch, version=VERSION, out=tmp_path,
        image_tar=old / "images" / f"coglink-center-{VERSION}-linux-{arch}.tar",
        public_url=PUBLIC_URL,
    )
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    new = tmp_path / archive.stem
    assert not list((new / "data").iterdir())
    guide = (ROOT / "docs" / "quickstart" / "06-center-upgrade.md").read_text()
    copy_step = guide.split("## 第 3 步", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
    subprocess.run(
        ["bash", "-ec", "sudo() { \"$@\"; }\n" + copy_step], check=True,
        env={**os.environ, "OLD": str(old), "NEW": str(new)},
    )

    # A failed launch must leave the previous release metadata intact.
    curl = bin_dir / "curl"
    curl_script = curl.read_text()
    _write_exec(curl, "#!/bin/bash\nprintf 503\n")
    result = _run_install(new, bin_dir)
    new_info = new / "data" / TEMPLATE_FILENAME
    assert result.returncode == 1
    assert new_info.read_text() == old_info
    _write_exec(curl, curl_script)
    result = _run_install(new, bin_dir)

    assert result.returncode == 0, result.stderr
    assert new_info.read_text() == old_info
    assert stat.S_IMODE(new_info.stat().st_mode) == 0o600
    assert info.read_text() == old_info
    assert not (new / "data" / "data").exists()
    assert {path.name for path in new.iterdir()} == {
        "center.yaml.example", "compose.yaml", "data", "images", "install.sh",
        "manifest.json", "SHA256SUMS", "uninstall.sh",
    }
    for name, contents in artifacts.items():
        assert (new / "data" / name).read_bytes() == contents
    again = _run_install(new, bin_dir)
    assert again.returncode == 0, again.stderr
    assert new_info.read_text() == old_info


def test_installer_imports_legacy_config_into_data(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config = pkg / "data" / "center.yaml"
    legacy = pkg / "center.yaml"
    config.rename(legacy)
    original = legacy.read_bytes()

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == legacy.read_bytes() == original
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


def test_install_ignores_legacy_package_template_with_different_url(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "data" / "center.yaml"
    config.write_text(config.read_text().replace(PUBLIC_URL, "https://wrong.example"))

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    assert "load " in (bin_dir / "docker.log").read_text()
    assert not (pkg / "data" / TEMPLATE_FILENAME).exists()


@pytest.mark.parametrize("problem", ["image", "missing-entry", "duplicate-entry"])
def test_corrupted_image_is_rejected_before_docker_load(tmp_path: Path, problem: str) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    image = next((pkg / "images").glob("*.tar"))
    if problem == "image":
        image.write_bytes(b"corrupted-image")
    else:
        sums = pkg / "SHA256SUMS"
        lines = sums.read_text().splitlines()
        matches = [line for line in lines if line.endswith(f"  images/{image.name}")]
        assert len(matches) == 1
        lines = lines + matches if problem == "duplicate-entry" else [
            line for line in lines if line not in matches
        ]
        sums.write_text("\n".join(lines) + "\n")

    result = _run_install(pkg, bin_dir)

    assert result.returncode != 0
    assert "SHA256SUMS 校验失败" in result.stderr
    calls = (bin_dir / "docker.log").read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("load ") for line in calls), calls


def test_install_script_does_not_provision_credentials_or_site_metadata() -> None:
    text = INSTALL.read_text(encoding="utf-8")
    assert "gen-center-info.sh" not in text
    assert "center-info" not in text
    assert "create-admin" not in text
    assert "gen-secrets.sh" not in text
    assert "ADMIN_TOKEN_FILE" not in text


def test_install_script_points_v2_exports_at_ci_configuration() -> None:
    text = INSTALL.read_text(encoding="utf-8")

    assert "client.yaml" not in text
    assert "edge.yaml" not in text
    assert "按 CI/CD 交付手册使用构建期站点配置" in text
