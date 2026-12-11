"""Bump the v2 delivery versions and the shared Python distribution version."""

from __future__ import annotations

import argparse
import re
import shutil
import tomllib
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    "center": "center",
    "client-mcp": "client",
    "client-skill": "client",
    "admin": "client",
    "edge": "edge",
}
TARGETS = {
    "center": "center",
    "client": "client",
    "edge": "edge",
    "admin": "client",
    "skill": "client",
}
IMPACTS = {"patch": 2, "minor": 1, "major": 0}
SEMVER = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def _mapping(node: Node | None, label: str) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        raise ValueError(f"{label} must be a mapping")
    fields = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value in fields:
            raise ValueError(f"{label} contains an invalid or duplicate key")
        fields[key.value] = value
    return fields


def _version(node: Node | None, label: str) -> ScalarNode:
    if not isinstance(node, ScalarNode) or SEMVER.fullmatch(node.value) is None:
        raise ValueError(f"{label} must be a three-part numeric version")
    return node


def _bump(value: str, digit: int) -> str:
    parts = [int(part) for part in value.split(".")]
    parts[digit] += 1
    parts[digit + 1 :] = [0] * (2 - digit)
    return ".".join(map(str, parts))


def _update_release(text: str, target: str, impact: str) -> tuple[str, dict[str, str], str]:
    release = _mapping(yaml.compose(text, Loader=yaml.SafeLoader), "release.yaml")
    schema = release.get("schema")
    if not isinstance(schema, ScalarNode) or schema.value != "coglink.release/v2":
        raise ValueError("release.yaml must be a v2 delivery manifest")
    top = _version(release.get("version"), "release.version")
    components = _mapping(release.get("components"), "release.components")
    versions: dict[str, str] = {}
    entries: list[tuple[str, ScalarNode]] = []
    for key, item in components.items():
        fields = _mapping(item, key)
        component = fields.get("component")
        if not isinstance(component, ScalarNode) or component.value not in GROUPS:
            raise ValueError(f"{key} has an unknown component type")
        group = GROUPS[component.value]
        version = _version(fields.get("version"), f"{key}.version")
        if versions.setdefault(group, version.value) != version.value:
            raise ValueError(f"{group} entries must use the same version")
        entries.append((group, version))

    if versions.keys() != {"center", "client", "edge"} or top.value != versions["center"]:
        raise ValueError("release must contain all three groups and derive version from center")
    if len({value.rsplit(".", 1)[0] for value in versions.values()}) != 1:
        raise ValueError("center, client and edge must share major and minor versions")
    updated = {
        group: _bump(value, IMPACTS[impact]) if impact != "patch" or group == target else value
        for group, value in versions.items()
    }
    entries.append(("center", top))
    spans = {}
    for group, node in entries:
        span = (node.start_mark.index, node.end_mark.index)
        previous = spans.setdefault(span, updated[group])
        if previous != updated[group]:
            raise ValueError("component groups cannot share a YAML alias for their version")
    for (start, end), value in sorted(spans.items(), reverse=True):
        if text[start:end] not in (f'"{value}"', f"'{value}'", value):
            text = text[:start] + f'"{value}"' + text[end:]
    return text, updated, versions["center"]


def _update_toml(text: str, section: str, old: str, new: str) -> str:
    body = re.search(section, text, flags=re.MULTILINE)
    if body is None:
        raise ValueError("could not locate the CogLink project version in TOML")
    assignment = re.compile(rf"^(version\s*=\s*)([\"']){re.escape(old)}\2", re.MULTILINE)
    updated, count = assignment.subn(lambda match: f'{match[1]}"{new}"', body[0])
    if count != 1:
        raise ValueError("expected one matching CogLink version in TOML")
    return text[: body.start()] + updated + text[body.end() :]


def bump(root: Path, component: str, impact: str) -> dict[str, str]:
    if component not in TARGETS or impact not in IMPACTS:
        raise ValueError("unknown component or impact")

    staging = root / ".version-bump.lock"
    staging.mkdir()
    try:
        paths = [root / name for name in ("release.yaml", "pyproject.toml", "uv.lock")]
        release, project, lock = [path.read_bytes().decode("utf-8") for path in paths]
        new_release, versions, old_center = _update_release(release, TARGETS[component], impact)
        center = versions["center"]
        metadata = tomllib.loads(project).get("project", {})
        package = [entry for entry in tomllib.loads(lock)["package"] if entry["name"] == "coglink"]
        if (
            metadata.get("name") != "coglink"
            or metadata.get("version") != old_center
            or len(package) != 1
            or package[0].get("source") != {"editable": "."}
            or package[0].get("version") != old_center
        ):
            raise ValueError("the v2 manifest and Python metadata must agree on center version")

        replacements = {paths[0]: (release, new_release)}
        if center != old_center:
            new_project = _update_toml(project, r"^\[project\][^\[]*", old_center, center)
            new_lock = _update_toml(
                lock, r'^\[\[package\]\]\s+name = "coglink"[^\[]*', old_center, center
            )
            replacements[paths[1]] = (project, new_project)
            replacements[paths[2]] = (lock, new_lock)

        for path, (original, updated) in replacements.items():
            for suffix, content in (("old", original), ("new", updated)):
                staged = staging / f"{path.name}.{suffix}"
                staged.write_bytes(content.encode("utf-8"))
                shutil.copymode(path, staged)
        written = []
        try:
            for path in replacements:
                (staging / f"{path.name}.new").replace(path)
                written.append(path)
        except OSError:
            for path in reversed(written):
                (staging / f"{path.name}.old").replace(path)
            raise
    finally:
        shutil.rmtree(staging)
    return versions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", choices=TARGETS, required=True)
    parser.add_argument("--impact", choices=IMPACTS, required=True)
    args = parser.parse_args(argv)
    try:
        versions = bump(ROOT, args.component, args.impact)
    except (KeyError, OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    print(" ".join(f"{group}={version}" for group, version in versions.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
