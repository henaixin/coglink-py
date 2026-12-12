import subprocess
from pathlib import Path

import pytest
from tools.check_repo_secrets import main


@pytest.mark.parametrize(
    "filename",
    ["nested/fake.key", "nested/FAKE.PEM", "deploy/config", "nested/secrets/token"],
)
def test_rejects_tracked_credentials(tmp_path, capsys, filename):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    path = tmp_path / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fake fixture", encoding="utf-8")
    assert main(["--root", str(tmp_path)]) == 0
    subprocess.run(["git", "add", "--", filename], cwd=tmp_path, check=True)
    assert main(["--root", str(tmp_path)]) == 1
    assert f"file={filename},line=1" in capsys.readouterr().out


def test_allowed_tracked_paths(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    paths = ["docs/deployment/README.md", "site-b-runbook.md", "ops/public.crt", "site-b.pass"]
    for filename in paths:
        path = Path(tmp_path, filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    subprocess.run(["git", "add", "--", *paths], cwd=tmp_path, check=True)
    assert main(["--root", str(tmp_path)]) == 0
