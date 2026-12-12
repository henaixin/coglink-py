"""安装期 center-info 生成：`ops/docker/center/gen-center-info.sh`。

部署机不保证有 python，生成器是纯 bash；这里直接跑真实脚本（Linux/macOS），
断言契约 v1 字段、派生 URL、令牌复用、权限、幂等/保留，以及不打印秘密。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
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
from tools.export_skills_v2 import _load_center_info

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


def _stage(tmp_path: Path) -> tuple[Path, Path, Path]:
    center_yaml = tmp_path / "center.yaml"
    _write_center_yaml(center_yaml)
    ca_file = tmp_path / "coglink-center-ca.crt"
    ca_file.write_text(CA_PEM, encoding="utf-8")
    admin_file = tmp_path / "admin.token"
    admin_file.write_text(f"{ADMIN_TOKEN}\n", encoding="utf-8")
    return center_yaml, ca_file, admin_file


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
) -> tuple[Path, Path]:
    """构造一个最小发布包，并用 PATH stub 跑通 install.sh（不碰 Docker/网络）。"""
    pkg = tmp_path / "center"
    pkg.mkdir()
    for name in ("install.sh", "gen-secrets.sh", "gen-center-info.sh", "center.yaml.example"):
        shutil.copy2(ROOT / "ops" / "docker" / "center" / name, pkg / name)
    if public_url is not None:
        example = pkg / "center.yaml.example"
        text = example.read_text(encoding="utf-8")
        text = text.replace(
            'public_url: "http://127.0.0.1:8080"',
            f'public_url: "{public_url}"',
            1,
        )
        example.write_text(text, encoding="utf-8")
    images = pkg / "images"
    images.mkdir()
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"aarch64", "arm64"} else "amd64"
    shutil.copy2(INSTALL.with_name(f"compose-{arch}.yaml"), pkg / "compose.yaml")
    (images / f"coglink-center-{arch}.tar").write_bytes(b"fake-image")
    certs = pkg / "certs"
    certs.mkdir()
    (certs / "coglink-center-ca.crt").write_text(CA_PEM, encoding="utf-8")
    _write_package_metadata(pkg, arch=arch)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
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
        "      exec)\n"
        "        shift\n"
        '        case "$*" in\n'
        "          *create-admin-token*--from-stdin*)\n"
        '            cmp -s "$COGLINK_TEST_ADMIN_TOKEN_FILE" - || exit 1\n'
        '            exit "${COGLINK_TEST_ADMIN_IMPORT_STATUS:-0}" ;;\n'
        "          *create-admin-token*)\n"
        f"            printf '%s\\n' '{{\"token\":\"{ADMIN_TOKEN}\"}}'\n"
        "            exit 0\n"
        "            ;;\n"
        "          *)\n"
        "            printf '管理员已创建\\n'\n"
        "            exit 0\n"
        "            ;;\n"
        "        esac\n"
        "        ;;\n"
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
        "  ps|inspect) exit 0 ;;\n"
        "esac\n"
        "exit 0\n"
    )
    if standalone_compose:
        _write_exec(bin_dir / "docker-with-compose", docker_stub)
        _write_exec(
            bin_dir / "docker-compose",
            '#!/usr/bin/env bash\nexec "$(dirname "$0")/docker-with-compose" compose "$@"\n',
        )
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
    skip_secrets: bool = True,
    edge_token: str | None = None,
    host_port: str | None = None,
    trace: bool = False,
    preset_file: Path | None = None,
    preset_via_env: bool = False,
    preset_import_status: int = 0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("ADMIN_TOKEN_FILE", None)
    env.pop("CENTER_CA_FILE", None)
    env.pop("ROTATE_CREDENTIALS", None)
    env.pop("SKIP_SECRETS", None)
    env.pop("COGLINK_EDGE_ENROLL_TOKEN", None)
    env.pop("COGLINK_CENTER_HOST_PORT", None)
    env.pop("COGLINK_ADMIN_TOKEN_FILE", None)
    args: list[str] = []
    if preset_file is not None:
        env["COGLINK_TEST_ADMIN_TOKEN_FILE"] = str(preset_file)
        env["COGLINK_TEST_ADMIN_IMPORT_STATUS"] = str(preset_import_status)
        if preset_via_env:
            env["COGLINK_ADMIN_TOKEN_FILE"] = str(preset_file)
        else:
            args = ["--admin-token-file", preset_file.name]
    if edge_token is not None:
        env["COGLINK_EDGE_ENROLL_TOKEN"] = edge_token
    if host_port is not None:
        env["COGLINK_CENTER_HOST_PORT"] = host_port
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    if skip_secrets:
        env["SKIP_SECRETS"] = "1"
    env["WAIT_SECONDS"] = "5"
    env["COGLINK_DOCKER_LOG"] = str(bin_dir / "docker.log")
    return subprocess.run(
        ["bash", *(["-x"] if trace else []), str(pkg / "install.sh"), *args],
        cwd=preset_file.parent if preset_file else None,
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
    admin_file: Path,
    *extra: object,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "data" / "center-info.yaml"
    ca_args = ("--ca-file", ca_file) if ca_file is not None else ()
    result = _run(
        "--center-yaml",
        center_yaml,
        *ca_args,
        "--admin-token-file",
        admin_file,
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
        ("chained-leaf", "intermediate", "server", "subjectAltName=DNS:center.example\n"),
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
    center_yaml, _, admin_file = _stage(tmp_path)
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
    result, out = _generate(tmp_path, center_yaml, selected_ca, admin_file, *extra)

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
    center_yaml, _, admin_file = _stage(tmp_path)
    leaf = tls_certificates / "chained-leaf.crt"
    intermediate = tls_certificates / "intermediate.crt"
    site_chain = tmp_path / "proxy.pem"
    site_chain.write_bytes(leaf.read_bytes() + intermediate.read_bytes())
    ca_file = tls_certificates / f"{anchor}.crt"
    if anchor == "leaf-in-bundle":
        ca_file = tmp_path / "ca-bundle.pem"
        ca_file.write_bytes(intermediate.read_bytes() + leaf.read_bytes())

    result, out = _generate(
        tmp_path, center_yaml, ca_file, admin_file, "--server-cert-file", site_chain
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


def test_generates_contract_v1_and_reuses_center_tokens(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)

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
    assert data["tokens"] == {
        "client_id": CLIENT_ID,
        "client_token": CLIENT_TOKEN,
        "edge_enroll_token": EDGE_TOKEN,
        "admin_token": ADMIN_TOKEN,
    }


def test_existing_center_info_is_not_overwritten(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr
    before = out.read_bytes()

    again = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--admin-token-file",
        admin_file,
        "--version",
        VERSION,
        "--out",
        out,
    )
    assert again.returncode != 0
    assert "已存在" in again.stderr
    assert out.read_bytes() == before


def test_verify_accepts_same_inputs_and_rejects_token_change(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr

    ok = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert ok.returncode == 0, ok.stderr

    _write_center_yaml(center_yaml, client_token="client-" + "d" * 32)
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "client_token" in changed.stderr


def test_verify_rejects_ca_change(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr

    ca_file.write_text(OTHER_CA_PEM, encoding="utf-8")
    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ca_pem" in changed.stderr


def test_verify_refresh_version_keeps_identity_and_tokens(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    out = tmp_path / "data" / "center-info.yaml"
    first = _run(
        "--center-yaml",
        center_yaml,
        "--ca-file",
        ca_file,
        "--admin-token-file",
        admin_file,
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
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode == 0, result.stderr
    out.write_text(
        out.read_text(encoding="utf-8").replace(CENTER_ID, "not-a-ulid"),
        encoding="utf-8",
    )

    changed = _run("--verify", "--center-yaml", center_yaml, "--ca-file", ca_file, "--out", out)
    assert changed.returncode != 0
    assert "ULID" in changed.stderr


def test_validate_needs_no_admin_token_and_writes_nothing(tmp_path: Path) -> None:
    center_yaml, ca_file, _admin_file = _stage(tmp_path)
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
    center_yaml, ca_file, _admin_file = _stage(tmp_path)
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
    assert "center-info 输入校验通过" in result.stdout
    assert not (tmp_path / "data" / "center-info.yaml").exists()


def test_legacy_center_yaml_without_client_id_uses_config_client(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    _write_center_yaml(center_yaml, client_id=None)
    before = center_yaml.read_bytes()

    result, out = _generate(tmp_path, center_yaml, ca_file, admin_file)

    assert result.returncode == 0, result.stderr
    assert "config-client" in result.stderr
    assert "不打印任何令牌" in result.stderr
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert data["tokens"] == {
        "client_id": "config-client",
        "client_token": CLIENT_TOKEN,
        "edge_enroll_token": EDGE_TOKEN,
        "admin_token": ADMIN_TOKEN,
    }
    assert center_yaml.read_bytes() == before
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr


def test_rejects_http_public_url(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    result, _out = _generate(
        tmp_path, center_yaml, ca_file, admin_file, "--public-url", "http://center.example"
    )
    assert result.returncode != 0
    assert "https" in result.stderr


def test_rejects_private_key_in_ca_file(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    ca_file.write_text(
        "-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n"
        "-----BEGIN " + "PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    result, _out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode != 0
    assert "私钥" in result.stderr


def test_admin_token_file_must_contain_one_line(tmp_path: Path) -> None:
    center_yaml, ca_file, admin_file = _stage(tmp_path)
    admin_file.write_text(f"{ADMIN_TOKEN}\n{ADMIN_TOKEN}\n", encoding="utf-8")
    result, _out = _generate(tmp_path, center_yaml, ca_file, admin_file)
    assert result.returncode != 0
    assert "一行" in result.stderr


def test_http_public_url_skips_center_info_without_failing_install(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)

    result = _run_install(pkg, bin_dir)

    assert result.returncode == 0, result.stderr
    assert "跳过 center-info.yaml 生成" in result.stderr
    assert "HTTPS" in result.stderr
    assert not (pkg / "data" / "center-info.yaml").exists()
    # SKIP_SECRETS 仍然生效：没有签发凭据文件。
    assert not (pkg / "data" / "credentials.txt").exists()
    assert "== [9/9] 完成" in result.stdout
    assert "http://127.0.0.1:8080/admin/login" in result.stdout
    assert (bin_dir / "docker.log.compose").read_bytes() == (pkg / "compose.yaml").read_bytes()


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
            (pkg / ".compose.runtime.yaml").unlink()
        result = _run_install(pkg, bin_dir, host_port=explicit_port)

        assert result.returncode == 0, result.stderr
        assert f"http://127.0.0.1:{expected}/admin/login" in result.stdout
        runtime = yaml.safe_load((bin_dir / "docker.log.compose").read_text(encoding="utf-8"))
        assert runtime["services"]["center"]["ports"] == [f"{expected}:8080"]
        assert (pkg / "data" / ".install-state").read_text(encoding="utf-8") == f"{expected}\n"
        assert [path.read_bytes() for path in release_files] == original


def test_install_rejects_tampered_compose_before_applying_host_port(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    compose = pkg / "compose.yaml"
    with compose.open("a", encoding="utf-8") as handle:
        handle.write("# modified after packaging\n")

    result = _run_install(pkg, bin_dir, host_port="18080")

    assert result.returncode != 0
    assert "SHA256SUMS 校验失败" in result.stderr
    assert not (pkg / ".compose.runtime.yaml").exists()
    assert not (pkg / "data" / ".install-state").exists()
    assert "load " not in (bin_dir / "docker.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("port", ["", "0", "65536", "18080:8081"])
def test_install_rejects_invalid_host_port(tmp_path: Path, port: str) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)

    result = _run_install(pkg, bin_dir, host_port=port)

    assert result.returncode != 0
    assert "必须为 1–65535" in result.stderr
    assert not (pkg / ".compose.runtime.yaml").exists()
    assert "load " not in (bin_dir / "docker.log").read_text(encoding="utf-8")


def test_fresh_https_install_reaches_center_info_generation(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)

    result = _run_install(pkg, bin_dir, skip_secrets=False)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "center-info 输入校验通过" in result.stdout
    assert "已生成 data/center-info.yaml" in result.stdout
    assert "未校验证书链，正在使用交付包内 CA" in result.stderr

    info = pkg / "data" / "center-info.yaml"
    assert info.exists()
    center_yaml = yaml.safe_load((pkg / "center.yaml").read_text(encoding="utf-8"))
    data = yaml.safe_load(info.read_text(encoding="utf-8"))
    assert "client" not in center_yaml["tokens"]
    assert data["tokens"] == {
        "client_id": "config-client",
        "edge_enroll_token": center_yaml["tokens"]["edge_enroll"],
        "admin_token": ADMIN_TOKEN,
    }
    assert "/admin/clients" in result.stdout
    assert (pkg / "center.yaml").stat().st_mode & 0o777 == 0o600
    assert info.stat().st_mode & 0o777 == 0o600
    for secret in (center_yaml["tokens"]["edge_enroll"], ADMIN_TOKEN):
        assert secret not in result.stdout
        assert secret not in result.stderr

    calls = (bin_dir / "docker.log").read_text(encoding="utf-8").splitlines()
    assert sum("create-admin-token" in line for line in calls) == 1
    assert not any("--from-stdin" in line for line in calls)
    assert sum("coglink-center create-admin " in line for line in calls) == 1


@pytest.mark.parametrize("prebuilt", [False, True])
def test_install_preset_admin_token(tmp_path: Path, prebuilt: bool) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config = pkg / "center.yaml"
    _write_center_yaml(config)
    token_file = tmp_path / "admin.token"
    token = secrets.token_hex(32)
    token_file.write_text(f"{token}\n", encoding="utf-8")
    info = pkg / "data" / "center-info.yaml"
    if prebuilt:
        ca = pkg / "certs" / "coglink-center-ca.crt"
        args = (
            "--center-yaml", config, "--admin-token-file", token_file, "--ca-file", ca,
            "--center-id", CENTER_ID, "--version", "2.0.0", "--out", info,
        )
        assert _run(*args, "--validate").returncode == 0
        assert not info.exists()
        offline = _run(*args)
        assert offline.returncode == 0, offline.stderr
        assert token not in offline.stdout + offline.stderr
        assert not (bin_dir / "docker.log").exists()
        assert _load_center_info(info, "2.0.0").center_id == CENTER_ID
        assert set(yaml.safe_load(info.read_text())["tokens"]) == {
            "client_id", "client_token", "edge_enroll_token", "admin_token",
        }
        packages = tmp_path / "packages"
        commands = (
            ["export_skills_v2.py", "--center-info", str(info), "--center-version", "2.0.0",
             "--version", "2.0.0", "--out", str(packages)],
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

    for _ in range(2):
        result = _run_install(
            pkg, bin_dir, skip_secrets=False, trace=True, preset_file=token_file,
            preset_via_env=prebuilt,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        assert token not in result.stdout + result.stderr
        assert _load_center_info(info, VERSION).admin_token == token
        assert stat.S_IMODE(info.stat().st_mode) == 0o600
        assert list(info.parent.glob(".center-info.*")) == []
    calls = (bin_dir / "docker.log").read_text(encoding="utf-8")
    assert token not in calls
    assert calls.count("create-admin-token") == calls.count("--from-stdin") == 2
    assert token not in (pkg / "manifest.json").read_text()
    assert token not in (pkg / "SHA256SUMS").read_text()

    before = info.read_bytes()
    token_file.write_text(secrets.token_hex(32), encoding="utf-8")
    conflict = _run_install(pkg, bin_dir, preset_file=token_file)
    assert conflict.returncode != 0
    assert "与 data/center-info.yaml 不一致" in conflict.stderr
    assert info.read_bytes() == before
    assert (bin_dir / "docker.log").read_text().count("--from-stdin") == 2


def test_install_preserves_old_center_info_when_preset_admin_token_import_fails(
    tmp_path: Path,
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    config, _, token_file = _stage(tmp_path)
    shutil.copy2(config, pkg / "center.yaml")
    generated, old_info = _generate(
        pkg, config, pkg / "certs" / "coglink-center-ca.crt", token_file, "--version", "2.0.0"
    )
    assert generated.returncode == 0, generated.stderr
    before = old_info.read_bytes()
    assert _load_center_info(old_info, "2.0.0").admin_token == ADMIN_TOKEN

    result = _run_install(pkg, bin_dir, preset_file=token_file, preset_import_status=1)

    assert result.returncode != 0
    assert "预置 admin token 导入失败" in result.stderr
    assert old_info.read_bytes() == before
    assert list(old_info.parent.glob(".center-info.*")) == []
    assert ADMIN_TOKEN not in result.stdout + result.stderr


def test_install_rejects_multiline_preset_admin_token_before_docker(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    token = secrets.token_hex(32)
    token_file = tmp_path / "admin.token"
    token_file.write_text(f"{token}\n{token}\n", encoding="utf-8")

    result = _run_install(pkg, bin_dir, trace=True, preset_file=token_file)

    assert result.returncode != 0
    assert "必须包含单行" in result.stderr
    assert token not in result.stdout + result.stderr
    assert not (bin_dir / "docker.log").exists()


@pytest.mark.parametrize("empty_yaml", ['""', "null", " # 未预设"])
def test_install_accepts_explicitly_empty_client_token(tmp_path: Path, empty_yaml: str) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "center.yaml"
    config.write_text(
        (pkg / "center.yaml.example").read_text(encoding="utf-8") + f"  client: {empty_yaml}\n",
        encoding="utf-8",
    )

    result = _run_install(pkg, bin_dir, skip_secrets=False)

    assert result.returncode == 0, result.stderr
    parsed = CenterConfig.model_validate(yaml.safe_load(config.read_text(encoding="utf-8")))
    assert parsed.tokens is not None and parsed.tokens.client is None
    info = yaml.safe_load((pkg / "data" / "center-info.yaml").read_text(encoding="utf-8"))
    assert "client_token" not in info["tokens"]


def test_injected_edge_token_is_private_and_reinstall_preserves_it(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL, standalone_compose=True)

    result = _run_install(pkg, bin_dir, skip_secrets=False, edge_token=EDGE_TOKEN, trace=True)

    assert result.returncode == 0, result.stderr
    assert "compose: docker-compose " in result.stdout
    config = pkg / "center.yaml"
    info = pkg / "data" / "center-info.yaml"
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["tokens"]["edge_enroll"] == EDGE_TOKEN
    assert yaml.safe_load(info.read_text(encoding="utf-8"))["tokens"]["edge_enroll_token"] == (
        EDGE_TOKEN
    )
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

    prior = (config.read_bytes(), info.read_bytes())
    result = _run_install(pkg, bin_dir, skip_secrets=False)
    assert result.returncode == 0, result.stderr
    assert (config.read_bytes(), info.read_bytes()) == prior
    result = _run_install(pkg, bin_dir, skip_secrets=False, edge_token="edge_enroll-" + "d" * 32)
    assert result.returncode != 0
    assert "同步更换 edge 登记令牌与导出清单" in result.stderr
    assert (config.read_bytes(), info.read_bytes()) == prior


def test_concurrent_install_rejects_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    gate = tmp_path / "first-install-in-compose-up"
    monkeypatch.setenv("COGLINK_TEST_INSTALL_GATE", str(gate))

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(
            _run_install, pkg, bin_dir, skip_secrets=False, edge_token=EDGE_TOKEN
        )
        deadline = time.monotonic() + 5
        while not gate.is_dir() and not first.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            assert gate.is_dir(), "首次安装应到达 Compose up"
            second = _run_install(
                pkg, bin_dir, skip_secrets=False, edge_token="edge_enroll-" + "d" * 32
            )
            assert second.returncode != 0
            assert "此部署目录已有安装正在进行" in second.stderr
        finally:
            gate.mkdir(exist_ok=True)
            (gate / "release").touch()
        result = first.result()

    assert result.returncode == 0, result.stderr
    config = yaml.safe_load((pkg / "center.yaml").read_text(encoding="utf-8"))
    info = yaml.safe_load((pkg / "data" / "center-info.yaml").read_text(encoding="utf-8"))
    assert config["tokens"]["edge_enroll"] == info["tokens"]["edge_enroll_token"] == EDGE_TOKEN
    assert _run_install(pkg, bin_dir, skip_secrets=False, edge_token=EDGE_TOKEN).returncode == 0


def test_same_version_reinstall_removes_stale_client_token(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    config = pkg / "center.yaml"
    info = pkg / "data" / "center-info.yaml"
    config.write_text(
        (pkg / "center.yaml.example").read_text(encoding="utf-8") + f'  client: "{CLIENT_TOKEN}"\n',
        encoding="utf-8",
    )
    first = _run_install(pkg, bin_dir, skip_secrets=False, edge_token=EDGE_TOKEN)
    assert first.returncode == 0, first.stderr
    before = yaml.safe_load(info.read_text(encoding="utf-8"))
    assert before["tokens"]["client_token"] == CLIENT_TOKEN
    config.write_text(
        config.read_text(encoding="utf-8").replace(f'  client: "{CLIENT_TOKEN}"', '  client: ""'),
        encoding="utf-8",
    )

    second = _run_install(pkg, bin_dir, skip_secrets=False)

    assert second.returncode == 0, second.stderr
    after = yaml.safe_load(info.read_text(encoding="utf-8"))
    assert after["version"] == before["version"]
    assert after["center_id"] == before["center_id"]
    assert after["tokens"] == {k: v for k, v in before["tokens"].items() if k != "client_token"}
    assert stat.S_IMODE(info.stat().st_mode) == 0o600
    calls = (bin_dir / "docker.log").read_text(encoding="utf-8").splitlines()
    assert sum("create-admin-token" in line for line in calls) == 1


def test_install_passes_admin_password_on_stdin_without_logging_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    password = r"FakeAdmin!\password with spaces"
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    script = pkg / "gen-secrets.sh"
    script.rename(pkg / "real-gen-secrets.sh")
    _write_exec(
        script,
        '#!/usr/bin/env bash\n'
        '[ -z "${ADMIN_PASSWORD+x}" ] || exit 23\n'
        'printf "%s\\n" "$@" >"$COGLINK_DOCKER_LOG.gen-secrets"\n'
        'exec bash "$(dirname "$0")/real-gen-secrets.sh" "$@"\n',
    )
    arch = "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "amd64"
    _write_package_metadata(pkg, arch=arch)

    result = _run_install(pkg, bin_dir, skip_secrets=False, trace=True)

    assert result.returncode == 0, result.stderr
    assert password not in result.stdout + result.stderr
    arguments = (bin_dir / "docker.log.gen-secrets").read_text(encoding="utf-8")
    assert "--admin-password" not in arguments
    assert password not in arguments
    credentials = (pkg / "data" / "credentials.txt").read_text(encoding="utf-8")
    assert f"admin_password={password}" in credentials.splitlines()


def test_malformed_edge_token_fails_without_exposing_it(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path, public_url=PUBLIC_URL)
    malformed = "example-invalid-edge-enrollment-secret"

    result = _run_install(pkg, bin_dir, skip_secrets=False, edge_token=malformed, trace=True)

    assert result.returncode != 0
    assert "edge 登记令牌格式不合法" in result.stderr
    assert malformed not in result.stdout + result.stderr
    assert not (pkg / "data" / "center-info.yaml").exists()


def test_http_public_url_with_existing_center_info_fails_and_preserves_file(
    tmp_path: Path,
) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    info = pkg / "data" / "center-info.yaml"
    info.parent.mkdir()
    stale = (
        'schema: "coglink.center-info/v1"\n'
        f'center_id: "{CENTER_ID}"\n'
        'server:\n'
        '  public_url: "https://old.example"\n'
    )
    info.write_text(stale, encoding="utf-8")
    info.chmod(0o600)

    result = _run_install(pkg, bin_dir)

    assert result.returncode != 0
    assert "不是 https" in result.stderr
    assert "center-info.yaml" in result.stderr
    assert info.read_text(encoding="utf-8") == stale


def test_corrupted_image_is_rejected_before_docker_load(tmp_path: Path) -> None:
    pkg, bin_dir = _fake_install_package(tmp_path)
    image = next((pkg / "images").glob("*.tar"))
    image.write_bytes(b"corrupted-image")

    result = _run_install(pkg, bin_dir)

    assert result.returncode != 0
    assert "SHA256SUMS 校验失败" in result.stderr
    calls = (bin_dir / "docker.log").read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("load ") for line in calls), calls


def test_install_script_wires_generator_without_printing_tokens() -> None:
    text = INSTALL.read_text(encoding="utf-8")
    assert "gen-center-info.sh" in text
    assert "create-admin-token" in text
    assert "--json" in text
    assert "--verify" in text
    assert "SKIP_SECRETS" in text
    assert "client_token:" not in text
    assert "edge_token:" not in text
    assert "ADMIN_TOKEN_FILE" in text


def test_install_script_points_v2_exports_at_center_info() -> None:
    text = INSTALL.read_text(encoding="utf-8")

    assert "client.yaml" not in text
    assert "edge.yaml" not in text
    assert "data/center-info.yaml" in text
    assert "在源码仓库按 CI/CD 交付手册执行导出工具" in text
