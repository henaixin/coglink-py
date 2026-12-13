"""Build a release template using only a CA and site identity from CI input."""

from __future__ import annotations

import argparse
import hashlib
import os
import ssl
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.build_center_info import build_center_info, package_template  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--from-env", action="store_true", help="Read CONFIG YAML and CA_CRT PEM")
    parser.add_argument("--ca-sha256")
    parser.add_argument("--version", required=True)
    parser.add_argument("--center-id", required=True)
    parser.add_argument("--public-url")
    args = parser.parse_args()

    if args.ca_sha256 is None and not args.from_env:
        parser.error("--ca-sha256 is required for a file input")

    if args.from_env:
        config_yaml = os.environ.pop("CONFIG", "")
        ca_pem = os.environ.pop("CA_CRT", "")
        if not config_yaml.strip() or not ca_pem.strip():
            raise SystemExit("CONFIG and CA_CRT are required")
    try:
        if args.from_env:
            info = yaml.safe_load(config_yaml)
        else:
            info = yaml.safe_load(args.path.read_text(encoding="utf-8"))
            ca_pem = info["tls"]["ca_pem"]
        pem = ca_pem.strip() + "\n"
        if (
            pem.count("-----BEGIN CERTIFICATE-----") != 1
            or pem.count("-----END CERTIFICATE-----") != 1
        ):
            raise ValueError
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    except (KeyError, OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        raise SystemExit("Could not read a single PEM CA from site metadata") from None
    print("Site CA SHA-256: " + bytes.fromhex(fingerprint).hex(":").upper(), flush=True)
    if args.ca_sha256 is not None and fingerprint != args.ca_sha256.replace(":", "").lower():
        raise SystemExit("Site CA fingerprint does not match the dispatch")
    try:
        public_url = info["server"]["public_url"]
        if info["center_id"].upper() != args.center_id.upper():
            raise ValueError
        if args.public_url and public_url.rstrip("/") != args.public_url.rstrip("/"):
            raise ValueError
        with tempfile.TemporaryDirectory(dir=args.path.parent) as directory:
            root = Path(directory)
            config = root / "center.yaml"
            config.write_text("{}\n", encoding="utf-8")
            ca = root / "ca.crt"
            ca.write_text(pem, encoding="utf-8")
            template = build_center_info(
                center_yaml=config,
                public_url=public_url,
                ca_file=ca,
                out=root / args.path.name,
                version=args.version,
                center_id=args.center_id.upper(),
            )
            package_template(yaml.safe_load(template.read_text(encoding="utf-8")))
            os.replace(template, args.path)
    except Exception:
        raise SystemExit("Site metadata does not match the dispatch") from None
    print("Site template placeholders, version, center ID and public URL validated")


if __name__ == "__main__":
    main()
