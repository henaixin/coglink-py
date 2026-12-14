import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest
from tools.check_placeholders import main


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def _track(repo: Path, name: str, text: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "--", name], cwd=repo, check=True)


@pytest.mark.parametrize(
    "line",
    [
        'export COGLINK_CENTER="https://center.example.com:10083"',
        '"url": "https://example.com"',
        '"url": "https://Sub.Example.NET.:443/api"',
        '"url": "wss://edge.example.org/ws"',
        '"url": "wss://center.example.invalid/ws/v1/client"',
        '"base_url": "http://192.0.2.10:8081"',
        '"base_url": "http://198.51.100.20:8081"',
        '"base_url": "http://203.0.113.30:8081"',
        'url = "http://127.0.0.1:8080/health"',
        'url = "https://<HOST>:8080/health"',
        'url = "https://${PUBLIC_HOST}"',
        'help="https://host[:port]，不带路径"',
        'user_agent = "Chrome/123.0.0.0 Safari/537.36"',
        "PUBLIC_URL=${PUBLIC_URL}",
        "https://docs.astral.sh/uv/",
        "https://pypi.org/simple/",
        "https://dashscope.aliyuncs.com/api/",
        "https://dashscope-intl.aliyuncs.com/api/",
        "http://localhost:8080/health",
        "bind: 0.0.0.0",
        "http://127.0.0.1:{port}",
        "http://127.0.0.1:${HOST_PORT}/health",
        "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/",
        "https://<center>:<端口>/health",
        'authority="${actual_url#https://}"',
        '[[ "$actual_url" == https://?* ]]',
        'url="wss://$authority/ws/v1/client"',
        "`host:port`",
        "`user@host:C:/data/a.log`",
    ],
)
def test_accepts_placeholders(repo, capsys, line):
    _track(repo, "ops/packaging/skills/demo.md", line + "\n")
    assert main(["--root", str(repo)]) == 0
    assert "0 violations" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "line", "expected"),
    [
        ("ops/packaging/client.yaml", 'host: "10.0.0.20"', "real IPv4 10.0.0.20"),
        ("ops/packaging/admin/README.md", "invalid 1.2.3.400", "real IPv4 1.2.3.400"),
        ("ops/packaging/skills/demo.md", "https://pypi.org.site.internal", "real URL host"),
        ("ops/packaging/skills/demo.md", "https://{WorkspaceId}.site.internal", "real URL host"),
        ("ops/packaging/skills/demo.md", "https://site.internal:{port}", "real URL host"),
        ("ops/packaging/skills/demo.md", "https://example.com.internal", "real URL host"),
        ("ops/packaging/skills/demo.md", "https://example.test", "real URL host"),
        (
            "ops/packaging/skills/demo.md",
            "wss://site.internal/socket",
            "real URL host site.internal",
        ),
        ("ops/packaging/skills/demo.md", "https://example.com@site.internal", "real URL host"),
        (
            "ops/packaging/skills/demo.md",
            "https://site.internal?contact=@example.org",
            "real URL host",
        ),
    ],
)
def test_rejects_real_endpoints(repo, capsys, path, line, expected):
    _track(repo, path, line + "\n")
    assert main(["--root", str(repo)]) == 1
    assert f"{path}:1: {expected}" in capsys.readouterr().out


def test_ignores_untracked_and_out_of_scope_paths(repo, capsys):
    for directory in (
        "src",
        "tools",
        "tests",
        "docs/delivery",
        "ops/examples",
        "ops/packaging/center-skill",
    ):
        _track(repo, f"{directory}/demo.py", 'endpoint = "http://172.19.11.152:8081"\n')
    _track(repo, "ops/packaging/notes.bin", "\x00\x01binary")
    (repo / "ops/packaging/admin").mkdir()
    (repo / "ops/packaging/admin/untracked.md").write_text("172.19.11.152\n", encoding="utf-8")
    assert main(["--root", str(repo)]) == 0
    assert "0 violations" in capsys.readouterr().out


@pytest.mark.parametrize("component", ["Center", "Client", "Admin", "Edge"])
@pytest.mark.parametrize("packed", [True, False], ids=["zip", "unpacked"])
def test_scans_packages_and_applies_edge_exemption(repo, capsys, component, packed):
    package = repo / "dist" / "2.1.0" / f"CogLink-{component}-2.1.0"
    package.parent.mkdir(parents=True)
    token = "edge_enroll-" + "a" * 32
    config = (
        f"url: https://site.internal\nhostname: server.internal\nedge_token: {token}\n"
        f"admin_token: {'Q' * 43}\n"
    )
    if packed:
        package = package.with_name(package.name + ".zip")
        with ZipFile(package, "w") as bundle:
            bundle.writestr("config.yaml", config)
    else:
        package.mkdir()
        (package / "config.yaml").write_text(config, encoding="utf-8")

    edge = component == "Edge"
    assert main(["--root", str(repo)]) == (0 if edge else 1)
    out = capsys.readouterr().out
    assert f"Scanning package: {package}" in out
    assert ("real URL host site.internal" in out) is not edge
    assert ("real host server.internal" in out) is not edge
    assert out.count("real release token") == (0 if edge else 2)
    assert token not in out


def test_edge_package_still_rejects_real_ipv4(repo, capsys):
    output = repo / "output"
    output.mkdir()
    with ZipFile(output / "CogLink-Edge-2.1.0.zip", "w") as bundle:
        bundle.writestr("config.yaml", "url: https://10.3.2.1\n")
    assert main(["--root", str(repo), "--packages", "output"]) == 1
    assert "real IPv4 10.3.2.1" in capsys.readouterr().out


def test_explicit_package_directory_must_have_packages(repo, capsys):
    (repo / "output").mkdir()
    assert main(["--root", str(repo), "--packages", "output"]) == 1
    assert "no CogLink packages found" in capsys.readouterr().out


def test_unreadable_zip_fails_gate(repo, capsys):
    (repo / "dist").mkdir()
    (repo / "dist" / "CogLink-Client-2.1.0.zip").write_bytes(b"not a zip")
    assert main(["--root", str(repo)]) == 1
    assert "unable to scan package" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("component", "member", "token_char", "expected"),
    [
        ("Admin", "admin.yaml", "0", 0),
        ("Admin", "admin.yaml", "a", 1),
        ("Admin", "other/admin.yaml", "0", 1),
        ("Client", "admin.yaml", "0", 1),
    ],
)
def test_admin_token_placeholder_is_specific_to_admin_config(
    repo, capsys, component, member, token_char, expected
):
    output = repo / "dist"
    output.mkdir()
    stem = f"CogLink-{component}-2.1.0"
    with ZipFile(output / f"{stem}.zip", "w") as bundle:
        bundle.writestr(
            f"{stem}/{member}", f"credentials:\n  admin_token: admin-{token_char * 32}\n"
        )
    assert main(["--root", str(repo)]) == expected
    assert ("real release token" in capsys.readouterr().out) == bool(expected)
