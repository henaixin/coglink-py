from __future__ import annotations

import hashlib
import shutil

import pytest
from tools import build_askpass


def test_missing_mingw_is_a_readable_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert build_askpass.main(["--out", str(tmp_path)]) == 1
    error = capsys.readouterr().err
    assert "MinGW" in error and build_askpass.COMPILER in error
    assert not (tmp_path / build_askpass.NAME).exists()


@pytest.mark.skipif(not shutil.which(build_askpass.COMPILER), reason="MinGW x64 not installed")
def test_cross_compiles_pe32_plus_console(tmp_path, capsys):
    assert build_askpass.main(["--out", str(tmp_path)]) == 0
    binary = tmp_path / build_askpass.NAME
    contents = binary.read_bytes()
    assert contents[:2] == b"MZ"
    pe = int.from_bytes(contents[0x3C:0x40], "little")
    assert contents[pe:pe + 4] == b"PE\0\0"
    assert int.from_bytes(contents[pe + 4:pe + 6], "little") == 0x8664
    optional = pe + 24
    assert int.from_bytes(contents[optional:optional + 2], "little") == 0x20B
    assert int.from_bytes(contents[optional + 68:optional + 70], "little") == 3
    assert hashlib.sha256(contents).hexdigest() in capsys.readouterr().out
