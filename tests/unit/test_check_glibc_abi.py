from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PyInstaller.archive.writers import CArchiveWriter
from tools import check_glibc_abi as abi


@pytest.fixture
def readelf(monkeypatch):
    def run(command, **kwargs):
        assert command[:4] == ["readelf", "--wide", "--version-info", "--"]
        assert kwargs["env"]["LC_ALL"] == "C"
        text = Path(command[-1]).read_bytes()[len(abi.ELF_MAGIC) :].split(b"\0", 1)[0]
        stdout = '''Version definition section '.gnu.version_d' contains 1 entry:
  0x001c: Rev: 1  Flags: none  Index: 2  Cnt: 1  Name: GLIBC_2.99
Version needs section '.gnu.version_r' contains 1 entry:
'''
        stdout += "".join(
            f"  0x0030: Name: {version}  Flags: none  Version: 5\n"
            for version in text.decode().split()
        )
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(abi.subprocess, "run", run)


@pytest.mark.parametrize(
    ("requirements", "options", "expected", "status"),
    [
        (b"GLIBC_2.9 GLIBC_2.28 GLIBCXX_3.4.30", [], "GLIBC_2.28", 0),
        (b"GLIBC_2.29 GLIBC_2.9", [], "GLIBC_2.29", 1),
        (b"GLIBC_2.28.1", [], "GLIBC_2.28.1", 1),
        (b"GLIBC_2.30", ["--baseline", "2.30"], "GLIBC_2.30", 0),
        (b"GLIBCXX_3.4.30", [], "none", 0),
    ],
)
def test_compares_only_numeric_glibc_requirements(
    tmp_path, capsys, readelf, requirements, options, expected, status
):
    artifact = tmp_path / "coglink-client"
    artifact.write_bytes(abi.ELF_MAGIC + requirements)
    assert abi.main([*options, str(artifact)]) == status
    output = capsys.readouterr().out
    assert f"coglink-client: actual={expected}" in output
    assert "baseline=GLIBC_" in output


def test_onefile_rejects_incompatible_compressed_library(tmp_path, capsys, readelf):
    library = tmp_path / "libexample.so"
    library.write_bytes(abi.ELF_MAGIC + b"GLIBC_2.38")
    data = tmp_path / "config.yaml"
    data.write_bytes(b"GLIBC_2.99")
    archive = tmp_path / "payload.pkg"
    CArchiveWriter(
        str(archive),
        [("nested/libexample.so", str(library), True, "b"), (data.name, str(data), True, "x")],
        "libpython3.12.so.1.0",
    )
    artifact = tmp_path / "coglink-edge"
    artifact.write_bytes(abi.ELF_MAGIC + b"GLIBC_2.14\0" + archive.read_bytes())

    assert abi.main(["--onefile", str(artifact)]) == 1
    assert "actual=GLIBC_2.38 (nested/libexample.so) baseline=GLIBC_2.28 FAIL" in (
        capsys.readouterr().out
    )


def test_required_onefile_rejects_missing_archive(tmp_path, capsys, readelf):
    artifact = tmp_path / "coglink-edge"
    artifact.write_bytes(abi.ELF_MAGIC + b"GLIBC_2.14")
    assert abi.main(["--onefile", str(artifact)]) == 1
    assert "cannot open PyInstaller archive" in capsys.readouterr().err


def test_invalid_artifact_and_missing_readelf_fail(tmp_path, capsys, monkeypatch):
    invalid = tmp_path / "not-an-elf"
    invalid.write_bytes(b"not an ELF")
    artifact = tmp_path / "coglink-client"
    artifact.write_bytes(abi.ELF_MAGIC)

    def missing_tool(*args, **kwargs):
        raise FileNotFoundError("readelf")

    monkeypatch.setattr(abi.subprocess, "run", missing_tool)
    assert abi.main([str(invalid), str(artifact)]) == 1
    errors = capsys.readouterr().err
    assert "expected a Linux ELF file" in errors
    assert "readelf" in errors
