"""R20：包内 yaml 必须**逐字**来自 `ops/packaging/*.yaml`，编译不碰 token。

编译链里不再有 token 参数、token 文件、占位校验或地址注入——`ops/packaging/*.yaml`
里写什么，包里就是什么（edge 的 token 行在**展示副本**上脱敏，二进制里仍是 yaml 原文）。
"""

from __future__ import annotations

import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from tools import assemble
from tools import make_bundle as mb

from coglink.client import __main__ as entry

EDGE_YAML = """\
version: 1
agent:
  name: "edge-site-a"
  state_dir: "./state"
center:
  ws_url: "wss://10.0.0.9:10083/ws/v1/edge"
  enroll_url: "https://10.0.0.9:10083/api/v1/edge/enroll"
tokens:
  # 现场构建前替换成 center 部署脚本生成的值
  edge_token: "edge_enroll-aaaabbbbccccddddeeeeffff00001111"
"""

CLIENT_YAML = """\
version: 1
client:
  id: "01M84H0000000000000000000A"
  name: "office-pc"
center:
  ws_url: "wss://10.0.0.9:10083/ws/v1/client"
  api_url: "https://10.0.0.9:10083/api/v1"
credentials:
  token_store: "inline"
  token: "client-aaaabbbbccccddddeeeeffff00001111"
knowledge:
  node_id: "01M84H0000000000000000000A"
"""


def _fake_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, text: str) -> Path:
    packaging = tmp_path / "ops" / "packaging"
    packaging.mkdir(parents=True, exist_ok=True)
    (packaging / f"{kind}.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mb, "ROOT", tmp_path)
    monkeypatch.setattr(mb, "PACKAGING", packaging)
    return tmp_path


def test_client_yaml_is_verbatim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_root(tmp_path, monkeypatch, "client", CLIENT_YAML)

    assert mb._client_yaml() == CLIENT_YAML


def test_edge_yaml_keeps_everything_but_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_root(tmp_path, monkeypatch, "edge", EDGE_YAML)

    out = mb._edge_yaml()

    assert 'name: "edge-site-a"' in out
    assert 'ws_url: "wss://10.0.0.9:10083/ws/v1/edge"' in out
    assert 'enroll_url: "https://10.0.0.9:10083/api/v1/edge/enroll"' in out
    # 注释与结构不动，只有 token 行脱敏
    assert "现场构建前替换成 center 部署脚本生成的值" in out
    assert "edge_enroll-aaaabbbb" not in out
    assert 'edge_token: ""' in out
    assert out.count("edge_token:") == 1


def test_placeholder_values_are_not_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """占位地址与占位 token 都不再让编译失败：编译不解释 token。"""
    text = EDGE_YAML.replace("10.0.0.9:10083", "coglink.example.com").replace(
        "edge_enroll-aaaabbbbccccddddeeeeffff00001111",
        "edge_enroll-0123456789abcdef0123456789abcdef",
    )
    _fake_root(tmp_path, monkeypatch, "edge", text)

    out = mb._edge_yaml()

    assert "coglink.example.com" in out
    assert 'edge_token: ""' in out


def test_no_token_reader_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_read_token` 必须消失——它曾是「编译要 token」的入口。"""
    _fake_root(tmp_path, monkeypatch, "edge", EDGE_YAML)

    assert not hasattr(mb, "_read_token")
    assert not hasattr(mb, "_TOKEN_FILE")
    assert not hasattr(mb, "_TOKEN_ENV")


@pytest.mark.parametrize("kind", ["client", "edge"])
def test_macos_development_bundle_skip_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    fake_packaging = tmp_path / "packaging"
    fake_packaging.mkdir()
    (fake_packaging / "client.yaml").write_text("version: 1\n", encoding="utf-8")
    (fake_packaging / "edge.yaml").write_text(
        'tokens:\n  edge_token: "edge_test-token"\n', encoding="utf-8",
    )
    monkeypatch.setattr(mb, "PACKAGING", fake_packaging)

    dist = tmp_path / "dist"
    dist.mkdir()
    packs = tmp_path / "packs"
    monkeypatch.setattr(mb, "DIST", dist)
    monkeypatch.setattr(mb, "PACKS", packs)
    binary = dist / f"coglink-{kind}"
    binary.write_bytes(b"\xcf\xfa\xed\xfefixture")

    def assemble_only(label: str, command: list[str], env: dict[str, str]) -> None:
        assert label == "assemble"
        assert command[-3:] == ["tools/assemble.py", "--only", kind]
        assert env["COGLINK_BUILD_PLATFORM"] == "macos-arm64"
        monkeypatch.setenv("COGLINK_TARGET_PLATFORM", env["COGLINK_TARGET_PLATFORM"])
        assemble.assemble_pack(kind, binary=binary, output_root=packs)

    monkeypatch.setattr(mb, "_run", assemble_only)
    assert mb.main(["--kind", kind, "--platform", "macos-arm64", "--skip-build"]) == 0

    [archive] = dist.glob("*-macos-arm64.tar.gz")
    folder = archive.name.removesuffix(".tar.gz")
    with tarfile.open(archive) as bundle:
        assert bundle.getmember(f"{folder}/bin/coglink-{kind}").mode == 0o755
        assert f"{folder}/README-MACOS.txt" in bundle.getnames()
        for name in ("install.sh", "install.ps1", "uninstall.sh", "uninstall.ps1"):
            assert f"{folder}/{name}" not in bundle.getnames()


def test_doctor_reports_config_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "config" / "client.yaml"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("version: 1\n", encoding="utf-8")
    monkeypatch.setattr(entry, "_bundled_config", lambda: bundled)
    monkeypatch.delenv("COGLINK_CONFIG", raising=False)

    assert entry._config_origin(None, bundled) == "包内 config/client.yaml"
    monkeypatch.setenv("COGLINK_CONFIG", str(bundled))
    assert entry._config_origin(None, bundled) == "$COGLINK_CONFIG"
    assert entry._config_origin(Path("x.yaml"), bundled) == "--config"
    assert sys.version_info >= (3, 12)


@pytest.mark.parametrize("skip", [False, True])
def test_windows_v1_ssh_payload_archive_and_assertions(tmp_path, monkeypatch, capsys, skip):
    _fake_root(tmp_path, monkeypatch, "edge", EDGE_YAML)
    monkeypatch.setattr(mb, "DIST", tmp_path / "dist")
    openssh = tmp_path / "build" / "openssh" / "win64"
    openssh.mkdir(parents=True)
    binary = tmp_path / "coglink-edge.exe"
    binary.write_bytes(b"MZedge")
    files = ("ssh.exe", "libcrypto.dll", "LICENSE.txt", "NOTICE.txt")
    for name in files:
        (openssh / name).write_bytes(name.encode())
    helper = tmp_path / "build" / "askpass" / "win64" / "coglink-askpass.exe"
    helper.parent.mkdir(parents=True)
    helper.write_bytes(helper.name.encode())
    if skip:
        (tmp_path / "openssh-skipped.txt").write_text("dev skip", encoding="ascii")
    platform = "windows-x86_64"
    package = mb._populate("edge", platform, "1.0", binary)
    archive = tmp_path / "edge.zip"
    mb._write_zip(package, archive)
    mb._verify(archive, package.name, "edge", platform)
    paths = {f"bin/ssh/{name}" for name in (*files, helper.name)}
    with zipfile.ZipFile(archive) as bundle:
        included = {name.removeprefix(f"{package.name}/") for name in bundle.namelist()}
        assert included & paths == (set() if skip else paths)
    assert set(mb._required("edge", platform)) & paths == (set() if skip else paths)
    if skip:
        assert "warning" in capsys.readouterr().err
    else:
        (package / "bin/ssh/NOTICE.txt").unlink()
        mb._write_zip(package, archive)
        with pytest.raises(SystemExit, match="bin/ssh/NOTICE.txt"):
            mb._verify(archive, package.name, "edge", platform)
