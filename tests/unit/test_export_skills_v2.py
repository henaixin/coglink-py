"""v2 client-skill and admin zip exporter."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import runpy
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from coglink.center.admin.audit import AdminAudit
from coglink.center.admin.auth import AdminPrincipal, AdminRole
from coglink.center.admin.tokens import AdminTokenService
from coglink.common.config import ADMIN_TOKEN_PLACEHOLDER
from coglink.common.db import Database, SingleWriter, default_migrations_dir

ROOT = Path(__file__).resolve().parents[2]
VERSION = "9.9.9"
CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CLIENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CLIENT_TOKEN = "client-" + "a" * 32
EDGE_TOKEN = "edge_enroll-" + "b" * 32
ADMIN_TOKEN = "admin-" + "c" * 32
PUBLIC_URL = "https://center.example:10083"
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBszCCAVmgAwIBAgIUQ2VudGVySW5mb1Rlc3RDQTAwDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""
CLIENT_SKILL_SOURCE = ROOT / "ops" / "packaging" / "skills"
ADMIN_SKILL_SOURCE = ROOT / "ops" / "packaging" / "admin-skill"
EXPECTED_CLIENT_SKILL_FILES = frozenset(
    {
        "_shared/knowledge-flow.md",
        "_shared/remote-flow.md",
        "_shared/routing.md",
        "_shared/sync-flow.md",
        "_shared/tool-contract.md",
        "ask/SKILL.md",
        "ask/references/errors.md",
        "ask/references/tools.md",
        "coglink/SKILL.md",
        "coglink/references/crip-handoff.md",
        "coglink/references/errors.md",
        "coglink/references/flow.md",
        "crip/SKILL.md",
        "crip/flows/README.md",
        "crip/flows/_template.json",
        "crip/flows/camera-add.json",
        "crip/flows/camera-job-configure.json",
        "crip/flows/job-enable.json",
        "crip/flows/threshold-adjust.json",
        "crip/references/endpoints.md",
        "crip/references/fields.md",
        "crip/references/flows.md",
        "crip/references/index.md",
        "crip/references/playbooks.md",
        "crip/references/scenarios.md",
        "crip/references/troubleshooting.md",
        "remote/SKILL.md",
        "remote/references/actions.md",
        "remote/references/errors.md",
        "remote/references/serial.md",
        "sync-data/SKILL.md",
        "sync-data/references/errors.md",
        "sync-data/references/tools.md",
    }
)


def _load_exporter() -> ModuleType:
    path = ROOT / "tools" / "export_skills_v2.py"
    spec = importlib.util.spec_from_file_location("coglink_tools_export_skills_v2", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def exporter() -> ModuleType:
    return _load_exporter()


def _center_info_payload() -> dict[str, object]:
    return {
        "schema": "coglink.center-info/v1",
        "center_id": CENTER_ID,
        "version": VERSION,
        "api_version": "v1",
        "generated_at": "2026-11-24T00:00:00.000Z",
        "server": {
            "public_url": PUBLIC_URL,
            "client_ws_url": "wss://center.example:10083/ws/v1/client",
            "edge_ws_url": "wss://center.example:10083/ws/v1/edge",
            "api_url": "https://center.example:10083/api/v1",
            "edge_enroll_url": "https://center.example:10083/api/v1/edge/enroll",
        },
        "tls": {"verify": True, "ca_pem": CA_PEM},
        "tokens": {
            "client_id": CLIENT_ID,
            "client_token": CLIENT_TOKEN,
            "edge_enroll_token": EDGE_TOKEN,
            "admin_token": ADMIN_TOKEN,
        },
    }


def _write_center_info(path: Path, payload: dict[str, object] | None = None) -> Path:
    path.write_text(
        yaml.safe_dump(payload if payload is not None else _center_info_payload(), sort_keys=False),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@pytest.fixture()
def center_info(tmp_path: Path) -> Path:
    return _write_center_info(tmp_path / "center-info.yaml")


def _export(
    exporter: ModuleType, center_info: Path, out: Path, **overrides: object
) -> tuple[Path, Path]:
    kwargs: dict[str, object] = {
        "center_info": center_info,
        "version": VERSION,
        "out": out,
    }
    kwargs.update(overrides)
    return exporter.export_skills(**kwargs)


def _source_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def test_skills_export_at_client_version(exporter: ModuleType, center_info: Path, tmp_path: Path):
    before = center_info.read_bytes()
    archives = _export(
        exporter,
        center_info,
        tmp_path / "out",
        version="2.0.1",
        center_version=VERSION,
    )
    assert {p.name for p in archives} == {
        "CogLink-Client-Skill-2.0.1.zip",
        "CogLink-Admin-2.0.1.zip",
    }
    for archive in archives:
        assert json.loads(_zip_read(archive, f"{archive.stem}/manifest.json"))["version"] == "2.0.1"
    assert center_info.read_bytes() == before


def _zip_entries(archive: Path) -> set[str]:
    with zipfile.ZipFile(archive) as bundle:
        return {name for name in bundle.namelist() if not name.endswith("/")}


def _zip_modes(archive: Path) -> dict[str, int]:
    with zipfile.ZipFile(archive) as bundle:
        return {
            info.filename: (info.external_attr >> 16) & 0o777
            for info in bundle.infolist()
            if not info.is_dir()
        }


def _zip_read(archive: Path, name: str) -> bytes:
    with zipfile.ZipFile(archive) as bundle:
        return bundle.read(name)


def _assert_zip_shape(archive: Path) -> None:
    stem = archive.stem
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
    assert names
    assert all(name.startswith(f"{stem}/") for name in names)
    assert len(names) == len(set(names))
    assert names.count(f"{stem}/manifest.json") == 1
    assert names.count(f"{stem}/SHA256SUMS") == 1


@pytest.mark.parametrize(("step", "artifact", "unused"), [
    ("admin", "CogLink-Admin", "--client-skills-source"),
    ("client-skill", "CogLink-Client-Skill", "--admin-skill-source"),
])
def test_step_exports_without_the_other_skill_source(
    exporter: ModuleType, center_info: Path, tmp_path: Path, step: str, artifact: str, unused: str,
) -> None:
    out = tmp_path / "out"
    assert exporter.main([
        "--center-info", str(center_info), "--version", VERSION, "--out", str(out),
        "--step", step, unused, str(tmp_path / "missing"),
    ]) == 0
    assert {path.name for path in out.iterdir()} == {f"{artifact}-{VERSION}.zip"}


def test_client_skill_exact_zip_tree(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")

    assert client.name == f"CogLink-Client-Skill-{VERSION}.zip"
    assert admin.name == f"CogLink-Admin-{VERSION}.zip"
    assert client.is_file() and admin.is_file()
    assert stat.S_IMODE(client.stat().st_mode) == 0o644
    _assert_zip_shape(client)
    _assert_zip_shape(admin)

    prefix = f"{client.stem}/"
    expected = {f"{prefix}manifest.json", f"{prefix}SHA256SUMS"}
    assert _source_files(CLIENT_SKILL_SOURCE) == EXPECTED_CLIENT_SKILL_FILES
    expected.update(
        f"{prefix}skills/{relative}" for relative in EXPECTED_CLIENT_SKILL_FILES
    )
    assert _zip_entries(client) == expected
    assert f"{prefix}skills/_shared/tool-contract.md" in expected
    skill_files = [
        name.removeprefix(f"{prefix}skills/")
        for name in _zip_entries(client)
        if name.startswith(f"{prefix}skills/")
    ]
    assert all(relative.endswith((".md", ".json")) for relative in skill_files)


def test_client_skill_contains_no_secrets(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client, _ = _export(exporter, center_info, tmp_path / "out")
    prefix = f"{client.stem}/"
    with zipfile.ZipFile(client) as bundle:
        texts = [
            bundle.read(name).decode("utf-8")
            for name in bundle.namelist()
            if name.startswith(f"{prefix}skills/") and not name.endswith("/")
        ]
        texts.append(bundle.read(f"{prefix}manifest.json").decode("utf-8"))
    joined = "\n".join(texts)

    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in joined
    assert "-----BEGIN CERTIFICATE-----" not in joined


@pytest.mark.parametrize("strict", [True, False])
def test_client_skill_cli_accepts_token_free_metadata(
    exporter: ModuleType, tmp_path: Path, strict: bool
) -> None:
    payload = _center_info_payload()
    payload["tokens"] = {"client_id": CLIENT_ID}
    if strict:
        payload.pop("server")
        payload.pop("tls")
    info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "out"
    args = ["--center-info", str(info), "--version", VERSION, "--out", str(out),
            "--step", "client-skill"]
    if strict:
        args.append("--require-token-free")

    assert exporter.main(args) == 0
    archive = out / f"CogLink-Client-Skill-{VERSION}.zip"
    _assert_zip_shape(archive)
    if strict:
        with zipfile.ZipFile(archive) as bundle:
            for name in bundle.namelist():
                content = bundle.read(name)
                assert CLIENT_ID.encode("ascii") not in content
                assert not re.search(
                    rb"edge_enroll-|admin-[0-9a-f]{32}|client_token|BEGIN .*PRIVATE KEY",
                    content,
                ), name
            docs = bundle.read(f"{archive.stem}/skills/remote/references/actions.md")
            assert "客户端令牌 无效".encode() in docs


@pytest.mark.parametrize("strict", [True, False])
def test_client_skill_export_accepts_metadata_without_tokens(
    exporter: ModuleType, tmp_path: Path, strict: bool
) -> None:
    """CORE-75: 省略 tokens 的站点元数据也必须能导出 client-skill。

    回归场景：CI 复用同一份 CENTER_INFO_PUBLIC_B64 且未传 --ca-sha256 时，
    center-info 可能整块没有 tokens，导出不得因必填校验中止整批发布。
    """
    payload = _center_info_payload()
    payload.pop("tokens")
    info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "out"

    args = [
        "--center-info", str(info), "--version", VERSION, "--out", str(out),
        "--step", "client-skill",
    ]
    if strict:
        args.append("--require-token-free")
    assert exporter.main(args) == 0
    archive = out / f"CogLink-Client-Skill-{VERSION}.zip"
    _assert_zip_shape(archive)
    with zipfile.ZipFile(archive) as bundle:
        for name in bundle.namelist():
            content = bundle.read(name)
            assert CLIENT_ID.encode("ascii") not in content, name
            assert not re.search(
                rb"edge_enroll-|admin-[0-9a-f]{32}|client(?:_enroll)?-[0-9a-f]{32}",
                content,
            ), name
            if strict:
                assert b"client_token" not in content, name


@pytest.mark.parametrize("tokens", [None, False, [], "", 0])
def test_client_skill_rejects_explicit_non_mapping_tokens(
    exporter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], tokens: object
) -> None:
    payload = _center_info_payload()
    payload["tokens"] = tokens
    info = _write_center_info(tmp_path / "input.yaml", payload)
    out = tmp_path / "out"

    assert (
        exporter.main(
            [
                "--center-info",
                str(info),
                "--version",
                VERSION,
                "--out",
                str(out),
                "--step",
                "client-skill",
                "--require-token-free",
            ]
        )
        == 1
    )
    assert "center-info.tokens必须是映射" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("tokens", [None, {}, {"client_id": CLIENT_ID}])
def test_admin_export_accepts_public_metadata(exporter, tmp_path, tokens) -> None:
    payload = _center_info_payload()
    if tokens is None:
        payload.pop("tokens")
    else:
        payload["tokens"] = tokens
    info = _write_center_info(tmp_path / "input.yaml", payload)
    out = tmp_path / "out"
    assert (
        exporter.main(
            [
                "--center-info",
                str(info),
                "--version",
                VERSION,
                "--out",
                str(out),
                "--step",
                "admin",
            ]
        )
        == 0
    )
    _assert_zip_shape(out / f"CogLink-Admin-{VERSION}.zip")


@pytest.mark.parametrize("key", ["client_token", "edge_enroll_token", "admin_token", "extra_key"])
def test_strict_client_skill_rejects_extra_token_keys(
    exporter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    payload = _center_info_payload()
    payload["tokens"] = {"client_id": CLIENT_ID, key: None}
    info = _write_center_info(tmp_path / "center-info.yaml", payload)
    out = tmp_path / "out"
    assert (
        exporter.main(
            [
                "--center-info",
                str(info),
                "--version",
                VERSION,
                "--out",
                str(out),
                "--step",
                "client-skill",
                "--require-token-free",
            ]
        )
        == 1
    )
    assert re.search("CENTER_INFO_PUBLIC_B64.*EDGE_ENROLL_B64", capsys.readouterr().err)
    assert not list(out.glob("*.zip"))


def test_strict_client_skill_rejects_embedded_token(exporter: ModuleType, tmp_path: Path) -> None:
    payload = _center_info_payload()
    payload["tokens"] = {"client_id": CLIENT_ID}
    info = _write_center_info(tmp_path / "center-info.yaml", payload)
    source = tmp_path / "skills"
    source.mkdir()
    (source / "SKILL.md").write_text(f"# Skill\n\n{ADMIN_TOKEN}\n", encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(exporter.ExportError, match="包内不得包含令牌或私钥"):
        exporter._export_selected(
            center_info=info,
            out=out,
            version=VERSION,
            client_skills_source=source,
            steps=("client-skill",),
            require_token_free=True,
        )
    assert not list(out.glob("*.zip"))


def test_admin_exact_zip_tree_and_yaml(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    _, admin = _export(exporter, center_info, tmp_path / "out")
    prefix = f"{admin.stem}/"

    expected = {f"{prefix}admin.yaml", f"{prefix}manifest.json", f"{prefix}SHA256SUMS"}
    expected.update(
        f"{prefix}skills/coglink-admin/{relative}" for relative in _source_files(ADMIN_SKILL_SOURCE)
    )
    assert _zip_entries(admin) == expected

    modes = _zip_modes(admin)
    assert modes[f"{prefix}admin.yaml"] == 0o600
    for name in expected - {f"{prefix}admin.yaml"}:
        assert modes[name] == (0o755 if "/scripts/" in name else 0o644)

    assert yaml.safe_load(_zip_read(admin, f"{prefix}admin.yaml")) == {
        "version": 1,
        "center": {
            "api_base": PUBLIC_URL,
            "api_version": "v1",
            "tls_verify": True,
            "ca_pem": CA_PEM,
        },
        "credentials": {"admin_token": ADMIN_TOKEN_PLACEHOLDER},
    }

    with zipfile.ZipFile(admin) as bundle:
        assert {
            name: matches
            for name in bundle.namelist()
            if (matches := re.findall(rb"admin-[0-9a-f]{32}", bundle.read(name)))
        } == {f"{prefix}admin.yaml": [ADMIN_TOKEN_PLACEHOLDER.encode()]}


@pytest.mark.parametrize(("token", "message"), [
    (None, "缺少 Admin 配置"),
    (ADMIN_TOKEN_PLACEHOLDER, "占位符"),
    ("invalid-token", "无法识别"),
])
def test_packaged_admin_rejects_missing_or_invalid_credentials(
    exporter,
    center_info,
    tmp_path,
    monkeypatch,
    token,
    message,
) -> None:
    _, archive = _export(exporter, center_info, tmp_path / "out")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    package = tmp_path / archive.stem
    external = tmp_path / "external" / "admin.yaml"
    if token is not None:
        external.parent.mkdir()
        config = yaml.safe_load((package / "admin.yaml").read_bytes())
        if token != ADMIN_TOKEN_PLACEHOLDER:
            config["credentials"]["admin_token"] = token
        external.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setenv("COGLINK_ADMIN_CONFIG", str(external))
    result = subprocess.run(
        [
            sys.executable,
            str(package / "skills/coglink-admin/scripts/admin.py"),
            "GET",
            "/admin/overview",
        ],
        cwd=package,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 1
    assert str(external) in result.stderr
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("issued", [False, True], ids=["bootstrap", "center-issued"])
async def test_packaged_admin_uses_external_config(
    exporter, center_info, tmp_path, monkeypatch, capsys, issued,
):
    from tools.build_center_package import CA_SOURCE

    _, archive = _export(exporter, center_info, tmp_path / "out")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    package = tmp_path / archive.stem
    external = tmp_path / "admin.yaml"
    config = yaml.safe_load((package / "admin.yaml").read_bytes())
    token = ADMIN_TOKEN
    if issued:
        db = Database(tmp_path / "admin.db", default_migrations_dir("center_admin"))
        db.migrate()
        writer = SingleWriter(db)
        await writer.start()
        try:
            service = AdminTokenService(writer, audit=AdminAudit(writer), default_ttl_days=90)
            result = await service.create(
                name="admin-package-test", role="admin", ttl_days=None,
                actor=AdminPrincipal(CENTER_ID, AdminRole.ADMIN), request_id=CENTER_ID, ip=None,
            )
            token = result["token"]
        finally:
            await writer.close()
    config["credentials"]["admin_token"] = token
    config["center"]["ca_pem"] = CA_SOURCE.read_text(encoding="utf-8")
    external.write_text(yaml.safe_dump(config), encoding="utf-8")

    class Connection:
        def __init__(self, host, port, *, context, timeout):
            assert (host, port, timeout) == ("center.example", 10083, 30)
            assert context.check_hostname

        def request(self, method, path, *, body, headers):
            assert (method, path, body) == ("GET", "/api/v1/admin/overview", None)
            assert headers == {"Authorization": f"Bearer {token}"}

        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda: b'{"ok":true}')

        def close(self):
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", Connection)
    monkeypatch.setenv("COGLINK_ADMIN_CONFIG", str(tmp_path / "missing.yaml"))
    script = package / "skills/coglink-admin/scripts/admin.py"
    monkeypatch.setattr(
        sys, "argv", [str(script), "--config", str(external), "GET", "/admin/overview"]
    )
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(script), run_name="__main__")
    assert exited.value.code == 0
    assert capsys.readouterr().out == '{"ok":true}'


def test_manifest_fields(exporter: ModuleType, center_info: Path, tmp_path: Path) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")

    client_manifest = json.loads(_zip_read(client, f"{client.stem}/manifest.json").decode("utf-8"))
    assert client_manifest["schema"] == "coglink.package/v2"
    assert client_manifest["component"] == "client-skill"
    assert client_manifest["platform"] == "any"
    assert client_manifest["center_id"] == CENTER_ID
    assert client_manifest["version"] == VERSION
    assert client_manifest["api_version"] == "v1"
    assert client_manifest["secrets"] == {"embedded": False, "rotation": "none"}
    assert client_manifest["reproducible"] is False

    admin_manifest = json.loads(_zip_read(admin, f"{admin.stem}/manifest.json").decode("utf-8"))
    assert admin_manifest["component"] == "admin"
    assert admin_manifest["platform"] == "any"
    assert admin_manifest["center_id"] == CENTER_ID
    assert admin_manifest["secrets"] == {"embedded": False, "rotation": "edit-yaml"}


@pytest.mark.parametrize("component", ["client", "admin"])
def test_manifest_files_and_checksums(
    exporter: ModuleType, center_info: Path, tmp_path: Path, component: str
) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")
    archive = client if component == "client" else admin
    prefix = f"{archive.stem}/"

    manifest = json.loads(_zip_read(archive, f"{prefix}manifest.json").decode("utf-8"))
    entries = _zip_entries(archive)
    payload_files = sorted(
        name.removeprefix(prefix)
        for name in entries
        if name not in {f"{prefix}manifest.json", f"{prefix}SHA256SUMS"}
    )
    listed = {entry["path"]: entry for entry in manifest["files"]}
    assert sorted(listed) == payload_files
    modes = _zip_modes(archive)
    for relative, entry in listed.items():
        data = _zip_read(archive, f"{prefix}{relative}")
        assert entry["size"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
        expected_mode = "0600" if relative == "admin.yaml" else "0644"
        if relative.startswith("skills/coglink-admin/scripts/"):
            expected_mode = "0755"
        assert entry["mode"] == expected_mode
        assert modes[f"{prefix}{relative}"] == int(expected_mode, 8)

    lines = _zip_read(archive, f"{prefix}SHA256SUMS").decode("utf-8").splitlines()
    assert lines
    checksums: dict[str, str] = {}
    for line in lines:
        digest, relative = line.split("  ", 1)
        assert len(digest) == 64 and digest == digest.lower()
        assert not Path(relative).is_absolute()
        data = _zip_read(archive, f"{prefix}{relative}")
        assert hashlib.sha256(data).hexdigest() == digest
        checksums[relative] = digest
    assert set(checksums) == set(payload_files) | {"manifest.json"}
    assert "manifest.json" in checksums
    if component == "admin":
        assert "admin.yaml" in checksums


def test_zip_modes_are_normalized_from_package_paths(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client_source = tmp_path / "client-skills"
    (client_source / "coglink").mkdir(parents=True)
    (client_source / "coglink" / "SKILL.md").write_text("# client\n", encoding="utf-8")
    (client_source / "coglink" / "reference.json").write_text(
        '{"ok": true}\n', encoding="utf-8"
    )

    admin_source = tmp_path / "admin-skill"
    (admin_source / "reference").mkdir(parents=True)
    (admin_source / "scripts").mkdir()
    (admin_source / "SKILL.md").write_text(
        "# Admin\n\nSee ../../admin.yaml.\n", encoding="utf-8"
    )
    (admin_source / "reference" / "api.md").write_text("# API\n", encoding="utf-8")
    (admin_source / "scripts" / "helper.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    (admin_source / "scripts" / "helper.ps1").write_text(
        "Write-Output ok\n", encoding="utf-8"
    )
    for path in [*client_source.rglob("*"), *admin_source.rglob("*")]:
        if path.is_file():
            path.chmod(0o666)

    client, admin = _export(
        exporter,
        center_info,
        tmp_path / "out",
        client_skills_source=client_source,
        admin_skill_source=admin_source,
    )

    client_prefix = f"{client.stem}/"
    client_modes = _zip_modes(client)
    assert client_modes[f"{client_prefix}skills/coglink/SKILL.md"] == 0o644
    assert client_modes[f"{client_prefix}skills/coglink/reference.json"] == 0o644
    assert client_modes[f"{client_prefix}manifest.json"] == 0o644
    assert client_modes[f"{client_prefix}SHA256SUMS"] == 0o644

    admin_prefix = f"{admin.stem}/"
    admin_modes = _zip_modes(admin)
    assert admin_modes[f"{admin_prefix}admin.yaml"] == 0o600
    assert admin_modes[f"{admin_prefix}skills/coglink-admin/SKILL.md"] == 0o644
    assert admin_modes[f"{admin_prefix}skills/coglink-admin/reference/api.md"] == 0o644
    assert admin_modes[f"{admin_prefix}skills/coglink-admin/scripts/helper.sh"] == 0o755
    assert admin_modes[f"{admin_prefix}skills/coglink-admin/scripts/helper.ps1"] == 0o755
    assert admin_modes[f"{admin_prefix}manifest.json"] == 0o644
    assert admin_modes[f"{admin_prefix}SHA256SUMS"] == 0o644

    manifest = json.loads(
        _zip_read(admin, f"{admin_prefix}manifest.json").decode("utf-8")
    )
    manifest_modes = {entry["path"]: entry["mode"] for entry in manifest["files"]}
    assert manifest_modes["admin.yaml"] == "0600"
    assert manifest_modes["skills/coglink-admin/SKILL.md"] == "0644"
    assert manifest_modes["skills/coglink-admin/scripts/helper.sh"] == "0755"
    assert manifest_modes["skills/coglink-admin/scripts/helper.ps1"] == "0755"


def test_admin_skill_source_has_no_hardcoded_center_or_env() -> None:
    skill = (ADMIN_SKILL_SOURCE / "SKILL.md").read_text(encoding="utf-8")
    assert "../../admin.yaml" in skill
    assert "COGLINK_ADMIN_CONFIG" in skill
    for field in ("api_base", "api_version", "ca_pem", "admin_token"):
        assert field in skill
    for text in [skill] + [
        path.read_text(encoding="utf-8")
        for path in ADMIN_SKILL_SOURCE.rglob("*.md")
        if path.name != "SKILL.md"
    ]:
        assert "COGLINK_" not in text.replace("COGLINK_ADMIN_CONFIG", "")
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
        assert not re.search(r"https?://", text, re.IGNORECASE)


def test_no_install_scripts_binaries_or_forbidden_files(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    client, admin = _export(exporter, center_info, tmp_path / "out")
    forbidden_names = {
        "center-info.yaml",
        "client.yaml",
        "edge.yaml",
        "install.sh",
        "install.ps1",
        "start.sh",
        "start.cmd",
        "credentials.txt",
    }
    forbidden_dirs = {"openapi", "connect", "prompts", "mcp"}
    forbidden_suffixes = {".exe", ".bin", ".pem", ".key", ".crt", ".dll", ".so"}

    for archive in (client, admin):
        prefix = f"{archive.stem}/"
        for name in _zip_entries(archive):
            relative = Path(name.removeprefix(prefix))
            assert not (set(relative.parts[:-1]) & forbidden_dirs)
            assert relative.name not in forbidden_names
            assert relative.suffix.lower() not in forbidden_suffixes
    assert f"{client.stem}/admin.yaml" not in _zip_entries(client)
    assert f"{admin.stem}/admin.yaml" in _zip_entries(admin)


@pytest.mark.parametrize(
    "mutate",
    [
        "schema",
        "center_id",
        "version",
        "public_url",
        "ca_pem",
    ],
)
def test_bad_center_info_fails(
    exporter: ModuleType, tmp_path: Path, mutate: str
) -> None:
    payload = _center_info_payload()
    if mutate == "schema":
        payload["schema"] = "wrong"
    elif mutate == "center_id":
        payload["center_id"] = "not-a-ulid"
    elif mutate == "version":
        payload["version"] = "1.0.0"
    elif mutate == "public_url":
        payload["server"]["public_url"] = "/relative"
    elif mutate == "ca_pem":
        payload["tls"]["ca_pem"] = "not a certificate"

    info = _write_center_info(tmp_path / f"bad-{mutate}.yaml", payload)
    with pytest.raises(exporter.ExportError):
        _export(exporter, info, tmp_path / "out")


def test_missing_center_info_fails(exporter: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(exporter.ExportError):
        _export(exporter, tmp_path / "missing.yaml", tmp_path / "out")


def test_install_script_in_client_source_is_rejected(
    exporter: ModuleType, center_info: Path, tmp_path: Path
) -> None:
    source = tmp_path / "skills"
    (source / "coglink").mkdir(parents=True)
    (source / "coglink" / "SKILL.md").write_text("# ok\n", encoding="utf-8")
    (source / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    with pytest.raises(exporter.ExportError):
        _export(exporter, center_info, tmp_path / "out", client_skills_source=source)


def test_cli_prints_zip_paths_only_and_does_not_leak_secrets(
    exporter: ModuleType,
    center_info: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "cli-out"
    code = exporter.main(
        [
            "--center-info",
            str(center_info),
            "--version",
            VERSION,
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    client_zip = out / f"CogLink-Client-Skill-{VERSION}.zip"
    admin_zip = out / f"CogLink-Admin-{VERSION}.zip"
    assert code == 0
    assert str(client_zip) in captured.out
    assert str(admin_zip) in captured.out
    assert client_zip.is_file() and admin_zip.is_file()
    for secret in (CLIENT_TOKEN, EDGE_TOKEN, ADMIN_TOKEN, CA_PEM.strip()):
        assert secret not in captured.out
        assert secret not in captured.err
