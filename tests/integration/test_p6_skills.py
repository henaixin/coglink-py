"""R6 P6-06：四个 Skill、专有 LICENSE 与安装器 Skill 落点。

判据来自 `specs/R6-P6.md` §1/§2（注 5、注 8）与 `12` §8：

- 四包解压前（包目录）都带 `LICENSE`；
- `coglink`/`ask`/`crip`/`remote`/`sync-data` 与 `_shared/` **只进 client 包**，
  `coglink/SKILL.md` 含「验证流程」；
- admin 只带自己的 `skills/coglink-admin`；edge（被控端）与 center 不带任何 `skills/`；
- 每个 `SKILL.md` 的 frontmatter 可解析，`name` 与目录名一致、`description` 非空；
- `install.sh --skills-dir <tmp>` 落四个 Skill；同名目录旧内容先备份（路径带 `.bak`）。

全部用假 onefile 二进制装配包，不跑 PyInstaller、不联网。
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from tools import assemble as assemble_mod

FAKE_BINARY = '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.0.0; exit 0; fi\nexit 0\n'
SKILLS = ("coglink", "ask", "crip", "remote", "sync-data")
SHARED_DOCS = ("knowledge-flow.md", "remote-flow.md", "sync-flow.md")


@pytest.fixture()
def fake_binary(tmp_path: Path) -> Path:
    path = tmp_path / "fake-coglink"
    path.write_text(FAKE_BINARY, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def assemble(kind: str, fake_binary: Path, tmp_path: Path) -> Path:
    binary = fake_binary if kind in {"client", "edge"} else None
    return assemble_mod.assemble_pack(kind, binary=binary, output_root=tmp_path / "packs")


def frontmatter(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.DOTALL)
    assert match is not None, f"{path} 没有 YAML frontmatter"
    loaded = yaml.safe_load(match.group(1))
    assert isinstance(loaded, dict), f"{path} 的 frontmatter 不是对象"
    return {str(key): value for key, value in loaded.items()}


@pytest.mark.parametrize("kind", ["client", "edge", "center", "admin"])
def test_license_ships_in_every_pack(kind: str, fake_binary: Path, tmp_path: Path) -> None:
    package = assemble(kind, fake_binary, tmp_path)
    license_file = package / "LICENSE"
    assert license_file.is_file(), f"{kind} 包缺 LICENSE"
    text = license_file.read_text(encoding="utf-8")
    assert "Proprietary" in text or "专有" in text
    assert "All rights reserved" in text or "保留所有权利" in text
    assert "reverse engineer" in text.lower() or "反向工程" in text


def test_client_ships_four_skills_and_verify_flow(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("client", fake_binary, tmp_path)
    skills = package / "skills"
    assert skills.is_dir(), "client 包缺 skills/"
    for name in SKILLS:
        assert (skills / name / "SKILL.md").is_file(), f"client 缺 skills/{name}/SKILL.md"
    for doc in SHARED_DOCS:
        assert (skills / "_shared" / doc).is_file(), f"client 缺 skills/_shared/{doc}"

    entry = (skills / "coglink" / "SKILL.md").read_text(encoding="utf-8")
    # R7：入口 Skill 从「五步验证流程」改为「强制四步编排流程」，断言随之更新。
    assert "强制四步" in entry or "第 1 步" in entry
    for step in ("kb_search", "sync_download", "ljb_call", "sync_submit"):
        assert step in entry, f"coglink/SKILL.md 的验证流程缺 {step}"


@pytest.mark.parametrize("kind", ["edge", "center"])
def test_edge_and_center_ship_no_skills(kind: str, fake_binary: Path, tmp_path: Path) -> None:
    package = assemble(kind, fake_binary, tmp_path)
    assert not (package / "skills").exists(), f"{kind} 不该带 skills/"
    hits = [
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if "skills" in path.relative_to(package).parts
    ]
    assert not hits, f"{kind} 包内有 skills 痕迹：{hits}"


def test_admin_ships_only_its_own_skill(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("admin", fake_binary, tmp_path)
    skills = package / "skills"
    assert skills.is_dir(), "admin 包缺 skills/"
    assert sorted(path.name for path in skills.iterdir() if path.is_dir()) == ["coglink-admin"]
    assert (skills / "coglink-admin" / "SKILL.md").is_file()


def test_client_skill_frontmatter_is_parseable(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("client", fake_binary, tmp_path)
    for name in SKILLS:
        path = package / "skills" / name / "SKILL.md"
        meta = frontmatter(path)
        assert meta.get("name") == name, f"{path} 的 name 与目录名不一致"
        description = meta.get("description")
        assert isinstance(description, str) and description.strip(), f"{path} 缺 description"


def test_crip_skill_has_four_rules(fake_binary: Path, tmp_path: Path) -> None:
    """P10-025：`crip` Skill 必须讲清设备码、`last_seen`、SPA 与两个 CRIP action。"""
    package = assemble("client", fake_binary, tmp_path)
    path = package / "skills" / "crip" / "SKILL.md"
    assert path.is_file(), "client 包缺 skills/crip/SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "设备码" in text or "device_code" in text, "crip/SKILL.md 未说明设备码"
    assert "last_seen" in text, "crip/SKILL.md 未说明 last_seen"
    assert "index.html" in text or "SPA" in text, "crip/SKILL.md 未说明 index.html/SPA"
    assert "crip_scan" in text, "crip/SKILL.md 未提到 crip_scan"
    assert "crip_call" in text, "crip/SKILL.md 未提到 crip_call"


def run_installer(package: Path, *args: str, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": "",
            "XDG_STATE_HOME": "",
            "COGLINK_SKILLS_DIR": "",
            "http_proxy": "http://127.0.0.1:1",
            "https_proxy": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
    )
    return subprocess.run(
        ["sh", str(package / "install.sh"), *args],
        cwd=package,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def receipt_of(stdout: str) -> dict[str, object]:
    marker = stdout.rfind("\n{")
    text = stdout[marker + 1 :] if marker >= 0 else stdout[stdout.find("{") :]
    assert text.startswith("{"), stdout
    return json.loads(text)


def test_install_skills_dir_lands_four_skills(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("client", fake_binary, tmp_path)
    home = tmp_path / "home"
    skills_dir = tmp_path / "custom-skills"

    result = run_installer(
        package,
        "--no-service",
        "--prefix",
        str(tmp_path / "install"),
        "--skills-dir",
        str(skills_dir),
        home=home,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in SKILLS:
        assert (skills_dir / name / "SKILL.md").is_file(), name
    assert (skills_dir / "_shared" / "knowledge-flow.md").is_file()

    receipt = receipt_of(result.stdout)
    assert receipt["skills_targets"] == [str(skills_dir)]
    installed = {item["name"] for item in receipt["skills"]}
    assert set(SKILLS) <= installed


def test_install_skills_dir_backs_up_existing(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("client", fake_binary, tmp_path)
    home = tmp_path / "home"
    skills_dir = tmp_path / "custom-skills"
    (skills_dir / "coglink").mkdir(parents=True)
    (skills_dir / "coglink" / "SKILL.md").write_text("旧内容\n", encoding="utf-8")
    (skills_dir / "coglink" / "notes.md").write_text("旧笔记\n", encoding="utf-8")

    result = run_installer(
        package,
        "--no-service",
        "--prefix",
        str(tmp_path / "install"),
        "--skills-dir",
        str(skills_dir),
        home=home,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    installed = (skills_dir / "coglink" / "SKILL.md").read_text(encoding="utf-8")
    assert "旧内容" not in installed
    backups = [path for path in (skills_dir / ".backup").rglob("*") if path.is_file()]
    assert backups, "旧 Skill 目录没有备份"
    assert any(".bak" in path.as_posix() for path in backups), backups
    assert any(path.read_text(encoding="utf-8") == "旧内容\n" for path in backups)


def test_install_rejects_bad_frontmatter(fake_binary: Path, tmp_path: Path) -> None:
    package = assemble("client", fake_binary, tmp_path)
    broken = package / "skills" / "ask" / "SKILL.md"
    broken.write_text("---\nname: wrong-name\ndescription: x\n---\n", encoding="utf-8")

    result = run_installer(
        package,
        "--no-service",
        "--prefix",
        str(tmp_path / "install"),
        "--skills-dir",
        str(tmp_path / "custom-skills"),
        home=tmp_path / "home",
    )
    assert result.returncode != 0
    assert not (tmp_path / "custom-skills" / "ask").exists()


CRIP_SKILL_DIR = Path(__file__).resolve().parents[2] / "ops" / "packaging" / "skills" / "crip"


def _read_crip(name: str) -> str:
    return (CRIP_SKILL_DIR / name).read_text(encoding="utf-8")


def _sections(text: str) -> dict[str, str]:
    """按 `## ` 二级标题切分，返回 {标题: 正文}。"""
    sections: dict[str, str] = {}
    title = ""
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title:
                sections[title] = "\n".join(body)
            title = line[3:].strip()
            body = []
        elif title:
            body.append(line)
    if title:
        sections[title] = "\n".join(body)
    return sections


def test_crip_fields_dict() -> None:
    """P11-016：fields.md 覆盖四类对象并有接口映射与置信度分级。"""
    text = _read_crip("references/fields.md")
    headings = [line for line in text.splitlines() if line.startswith("## ")]
    for topic in ("算法包", "摄像头", "任务", "阈值"):
        assert any(topic in heading for heading in headings), topic
    assert "接口映射表" in text
    assert "置信度" in text
    header = "| 字段 | 类型 | 来源 | 置信度 |"
    anchors = {
        "算法包": "| `chip_platform` | string | merge 解析 | 高 |",
        "摄像头": "| `camera_type` | int（枚举） | bundle（×2） | 待现场确认 |",
        "任务": "| `roi` | object（多边形） | bundle（×536） | 高 |",
        "阈值": "| `iou` | number（0–1） | bundle（×1228） | 高 |",
    }
    sections = _sections(text)
    for topic, anchor in anchors.items():
        body = next((value for title, value in sections.items() if topic in title), None)
        assert body is not None, topic
        assert header in body, topic
        assert anchor in body, topic


def test_crip_skill_not_readonly() -> None:
    """M11: crip Skill 必须描述变更流程，不能退化成只读说明。"""
    skill = _read_crip("SKILL.md")
    assert "只读" not in skill
    assert "不支持变更" not in skill


def test_crip_low_confidence_guard() -> None:
    """P11-017：低置信字段必须标注待现场确认，并要求 acknowledge_unverified。"""
    fields = _read_crip("references/fields.md")
    skill = _read_crip("SKILL.md")
    assert "待现场确认" in fields
    assert "待现场确认" in skill
    assert "acknowledge_unverified" in skill


def test_crip_playbooks_present() -> None:
    """P11-018：摄像头/任务/阈值三个 playbook 都写清了回读步骤。"""
    sections = _sections(_read_crip("references/playbooks.md"))
    for topic in ("摄像头", "任务", "阈值"):
        matched = [body for title, body in sections.items() if topic in title]
        assert matched, topic
        assert any("回读" in body for body in matched), topic


def test_crip_confirmation_tiers() -> None:
    """P11-019：SKILL.md 定义 R0/R1/R2 三档与 confirm_token。"""
    skill = _read_crip("SKILL.md")
    for tier in ("R0", "R1", "R2"):
        assert f"**{tier}**" in skill, tier
    assert "confirm_token" in skill


SERIAL_SKILL_DIR = Path(__file__).resolve().parents[2] / "ops" / "packaging" / "skills" / "remote"
PACKAGING_DIR = Path(__file__).resolve().parents[2] / "ops" / "packaging"


def test_remote_skill_has_serial_playbook() -> None:
    """P12-022：`/remote` 技能含串口 playbook（白名单、一次性、写需确认）。"""
    skill = (SERIAL_SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "serial_exec" in skill
    assert "references/serial.md" in skill

    doc = (SERIAL_SKILL_DIR / "references" / "serial.md").read_text(encoding="utf-8")
    for needle in ("白名单", "一次性", "confirmed=true", "read_timeout_ms"):
        assert needle in doc, needle


def test_serial_whitelisted_in_packaging() -> None:
    """P12-023：`remote/references/serial.md` 进入打包白名单，且 edge 样例含 serial 段。"""
    from tools.release_common import _SKILL_FILES

    assert "skills/remote/references/serial.md" in _SKILL_FILES

    sample = (PACKAGING_DIR / "edge.example.yaml").read_text(encoding="utf-8")
    assert "serial:" in sample and "allow:" in sample


def test_crip_scenarios_present() -> None:
    """P13-009：`references/scenarios.md` 含 5 个场景，每个都有"验证"与"回退"。"""
    doc = (CRIP_SKILL_DIR / "references" / "scenarios.md").read_text(encoding="utf-8")
    headings = [line for line in doc.splitlines() if line.startswith("## 场景")]
    assert len(headings) == 5, headings
    for block in doc.split("## 场景")[1:]:
        assert "**验证**" in block, block[:40]
        assert "失败回退" in block, block[:40]


def test_crip_skill_batch_note() -> None:
    """P13-010：Skill 明确 `batch` 只允许 R0/R1，R2 必须单条。"""
    doc = (CRIP_SKILL_DIR / "references" / "scenarios.md").read_text(encoding="utf-8")
    assert "只适合**一串 R0/R1**" in doc
    assert "批量只允许 R0/R1" in doc
    assert "R2 一律拒绝" in doc
    assert "两阶段" in doc


def test_site_checklist_shape() -> None:
    """P13-011：每条数据行的「命令」与「期望」都必须有内容。"""
    path = Path(__file__).resolve().parents[2] / "docs" / "delivery" / "v1.1.0-现场验收清单.md"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    rows: list[list[str]] = []
    for index, line in enumerate(lines):
        if not line.strip().startswith("| # | 命令 | 期望 |"):
            continue
        cursor = index + 2  # 跳过 `|---|` 分隔行
        while cursor < len(lines) and lines[cursor].startswith("|"):
            cells = [cell.strip() for cell in lines[cursor].strip().strip("|").split("|")]
            if cells and cells[0] and set(cells[0]) - set("-: "):
                rows.append(cells)
            cursor += 1
    assert len(rows) >= 15, rows
    for cells in rows:
        assert len(cells) >= 3, cells
        command, expectation = cells[1], cells[2]
        assert len(command) >= 2, cells
        assert len(expectation) >= 2, cells
    assert any("ljb_" in cells[1] for cells in rows)
