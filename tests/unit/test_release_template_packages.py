"""The site template survives the v2 release matrix without embedding credentials."""

from __future__ import annotations

import hashlib
import ssl
import zipfile
from pathlib import Path

import yaml
from tools import (
    build_center_info,
    build_center_package,
    export_client_mcp_v2,
    export_edge_v2,
    export_skills_v2,
    verify_v2_packages,
)

CENTER_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def test_release_workflow_exporters_with_center_info_template(tmp_path: Path) -> None:
    release = verify_v2_packages.load_release(verify_v2_packages.DEFAULT_RELEASE)
    version = release.version
    ca_file = build_center_package.CA_SOURCE
    ca_pem = ca_file.read_text(encoding="utf-8")
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca_pem)).hexdigest()
    config = tmp_path / "center.yaml"
    config.write_text("{}", encoding="utf-8")
    template = build_center_info.build_center_info(
        center_yaml=config,
        public_url="https://center.example.com:8083",
        ca_file=ca_file,
        out=tmp_path / build_center_info.TEMPLATE_FILENAME,
        version=version,
        center_id=CENTER_ID,
    )
    packages = tmp_path / "packages"
    image_tar = tmp_path / "image.tar"
    image_tar.write_bytes(b"fixture image")
    for arch in ("amd64", "arm64"):
        build_center_package.build_center_package(
            arch=arch, version=version, out=packages, image_tar=image_tar, center_info=template,
        )

    linux_binary = tmp_path / "binary"
    linux_binary.write_bytes(b"\x7fELFfixture")
    arm_binary = tmp_path / "binary-arm"
    arm_binary.write_bytes(b"\x7fELF" + bytes(14) + b"\xb7\x00" + bytes(44))
    windows_binary = tmp_path / "binary.exe"
    windows_binary.write_bytes(b"MZfixture")
    for platform, binary in (("linux-x86_64", linux_binary), ("windows-x86_64", windows_binary)):
        export_client_mcp_v2.export_client_mcp(
            center_info=template, version=version, platform=platform, binary=binary,
            out=packages, enrollment_template=True, require_token_free=True,
        )
    putty = tmp_path / "putty"
    putty.mkdir()
    for name in ("plink.exe", "pscp.exe", "puttygen.exe"):
        (putty / name).write_bytes(windows_binary.read_bytes())
    (putty / "LICENSE.txt").write_text("fixture license", encoding="utf-8")
    for platform, binary, variant in (
        ("linux-x86_64", linux_binary, None),
        ("linux-arm64", arm_binary, None),
        ("windows-x86_64", windows_binary, "gui"),
        ("windows-x86_64", windows_binary, "console"),
    ):
        export_edge_v2.export_edge(
            center_info=template, version=version, platform=platform, binary=binary,
            windows_variant=variant, putty_dir=putty if variant else None, out=packages,
            edge_token_placeholder=True, require_token_free=True,
        )

    for step in ("client-skill", "admin"):
        args = ["--center-info", str(template), "--version", version, "--out", str(packages)]
        assert export_skills_v2.main([
            *args, "--step", step, *(["--require-token-free"] if step == "client-skill" else []),
        ]) == 0
    admin = packages / f"CogLink-Admin-{version}.zip"
    with zipfile.ZipFile(admin) as bundle:
        config = yaml.safe_load(bundle.read(f"{admin.stem}/admin.yaml"))
        assert config["credentials"] == {"admin_token": "__ADMIN_TOKEN__"}

    verify_args = ["--packages", str(packages), "--expect-center-id", CENTER_ID]
    assert verify_v2_packages.main([*verify_args, "--expect-ca-sha256", fingerprint]) == 0
    assert verify_v2_packages.main([*verify_args, "--expect-ca-sha256", "0" * 64]) == 1
