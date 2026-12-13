import subprocess
from pathlib import Path

import pytest
from tools.check_placeholders import main


def _commit(tmp_path: Path, files: dict[str, str]) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "--", *files], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    "line",
    [
        'export COGLINK_CENTER="https://center.example.com:10083"',
        '"base_url": "http://192.0.2.10:8081"',
        'ljb_call(action="tcp_probe", args={"host": "<TARGET_HOST>", "port": 8080})',
        'url = "http://localhost:8080/health"',
        'help="https://host[:port]，不带路径"',
        'user_agent = "Chrome/123.0.0.0 Safari/537.36"',
        'image = "docker.1ms.run/library/python:3.12"',
        "PUBLIC_URL=${PUBLIC_URL}",
    ],
)
def test_accepts_placeholders(tmp_path, capsys, line):
    _commit(tmp_path, {"ops/packaging/skills/demo.md": line + "\n"})
    assert main(["--root", str(tmp_path)]) == 0
    assert "0 violations" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "line", "expected"),
    [
        ("ops/examples/edge.yaml", 'host: "10.0.0.20"', "real IPv4 10.0.0.20"),
        ("src/demo.py", 'hint = "192.168.11.88"', "real IPv4 192.168.11.88"),
        ("tools/demo.py", 'base = "172.19.11.152"', "real IPv4 172.19.11.152"),
        ("ops/README.md", "invalid address 1.2.3.400", "real IPv4 1.2.3.400"),
        (
            "ops/packaging/skills/demo.md",
            'export COGLINK_CENTER="https://coglink.internal:10083"',
            "real URL host coglink.internal:10083",
        ),
    ],
)
def test_rejects_real_endpoints(tmp_path, capsys, path, line, expected):
    _commit(tmp_path, {path: line + "\n"})
    assert main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert f"{path}:1: {expected}" in out


def test_ignores_untracked_and_out_of_scope_paths(tmp_path, capsys):
    _commit(
        tmp_path,
        {
            "docs/delivery/report.md": "真机 172.19.11.152\n",
            "ops/packaging/notes.bin": "\x00\x01binary",
        },
    )
    (tmp_path / "ops/untracked.md").write_text("172.19.11.152\n", encoding="utf-8")
    assert main(["--root", str(tmp_path)]) == 0
    assert "0 violations" in capsys.readouterr().out
