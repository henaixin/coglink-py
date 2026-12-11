"""Compare the GitHub Actions delivery outputs against release.yaml."""

import argparse
import json
import re
from itertools import product
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ("release-center.yml", "client.yml", "edge.yml")
V1_WORKFLOW = ".github/workflows/export-center-bundles.yml"
V1_FILES = (V1_WORKFLOW, "release-v1.yaml", "tools/build_center_arm64.sh")
MAP = "tools/release_matrix_map.yaml"


class UniqueKeysLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.MarkedYAMLError(problem="duplicate YAML key", problem_mark=node.start_mark)
        return mapping


# GitHub Actions uses YAML 1.2 semantics for the key `on`.
UniqueKeysLoader.yaml_implicit_resolvers = {
    initial: [(tag, regex) for tag, regex in resolvers if tag != "tag:yaml.org,2002:bool"]
    for initial, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
UniqueKeysLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf")
)


def load_yaml(path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeysLoader)


def render(expression, namespace):
    return re.sub(r"\$\{\{\s*([\w.]+)\s*\}\}", lambda match: namespace[match[1]], expression)


def workflow_outputs(workflow, jobs, inputs):
    """Enumerate ZIP outputs using the upload step and its dispatch or matrix values."""
    for job_id, job in jobs.items():
        uploads = []
        for step in job.get("steps", []):
            action = step.get("uses", "")
            if action.startswith("actions/upload-artifact@"):
                paths = step["with"]["path"]
            elif action.startswith("softprops/action-gh-release@"):
                paths = step["with"]["files"]
            else:
                continue
            uploads.extend(
                (step.get("id"), path) for path in paths.splitlines() if path.endswith(".zip")
            )
        if not uploads:
            continue

        matrix = job.get("strategy", {}).get("matrix", {})
        if matrix:
            if set(matrix) != {"include"}:
                raise ValueError(f"{job_id}: expected a static strategy.matrix.include")
            selectors = [
                ({"target": row["target"]}, {f"matrix.{key}": val for key, val in row.items()})
                for row in matrix["include"]
            ]
        elif workflow == "release-center.yml":
            arch_options = inputs["arch"]["options"]
            if job_id == "build-skills":
                condition = re.fullmatch(r"inputs\.arch == '([^']+)'", job.get("if", ""))
                if condition is None or condition[1] not in arch_options:
                    raise ValueError(f"{job_id}: expected a single valid dispatch architecture")
                arch_options = [condition[1]]
            selectors = [({"arch": arch}, {"inputs.arch": arch}) for arch in arch_options]
        else:
            selectors = [({}, {})]

        for (selector, namespace), (step_id, path) in product(selectors, uploads):
            namespace = {**namespace, "inputs.version": "<version>"}
            if len(uploads) > 1 or (workflow == "client.yml" and job_id == "build-skills"):
                if not step_id:
                    raise ValueError(f"{job_id}: ZIP upload requires an id")
                selector = {**selector, "step": step_id}
            platform = (
                f"linux-{selector['arch']}"
                if workflow == "release-center.yml" and job_id == "release-center"
                else render(job.get("env", {}).get("TARGET", "any"), namespace)
            )
            yield (
                (workflow, job_id, tuple(sorted(selector.items()))),
                (platform, render(Path(path).name, namespace)),
            )


def check(root):
    errors = []
    rows = []
    outputs = {}

    def fail(code, file, message, line=1):
        errors.append({"file": str(file), "line": line, "message": f"{code} {message}"})

    def read(file):
        try:
            return load_yaml(root / file)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            fail(
                "YAML",
                file,
                getattr(exc, "problem", None) or "invalid YAML",
                mark.line + 1 if mark else 1,
            )
        except OSError as exc:
            fail("C2", file, exc.strerror)
        return {}

    manifest = read("release.yaml").get("components", {})
    if not manifest:
        fail("C1", "release.yaml", "missing release components")
    mapping = read(MAP).get("map", {})
    for component in sorted(manifest.keys() ^ mapping.keys()):
        missing = "mapping" if component in manifest else "release.yaml"
        fail("C1", MAP, f"{component}: missing from {missing}")

    known_jobs = {}
    for workflow in WORKFLOWS:
        file = Path(".github/workflows") / workflow
        document = read(file)
        jobs = document.get("jobs", {})
        known_jobs[workflow] = jobs
        triggers = document.get("on", {})
        inputs = (
            (triggers.get("workflow_dispatch") or {}).get("inputs", {})
            if isinstance(triggers, dict)
            else {}
        )
        version = inputs.get("version", {})
        if (
            set(triggers) != {"workflow_dispatch"}
            or version.get("type") != "string"
            or version.get("required") is not True
        ):
            fail("C6", file, "expected only workflow_dispatch with required string version")
        if "site" in inputs:
            fail("C6", file, "site input is not supported")
        if workflow == "release-center.yml":
            arch = inputs.get("arch", {})
            if arch.get("type") != "choice" or sorted(arch.get("options", [])) != [
                "amd64",
                "arm64",
            ]:
                fail("C6", file, "expected arch choice with amd64 and arm64")
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            for dependency in set(needs) - jobs.keys():
                fail("C7", file, f"{name}: needs unknown local job {dependency}")
        try:
            for key, specification in workflow_outputs(workflow, jobs, inputs):
                if key in outputs:
                    fail("C1", file, f"duplicate workflow output {key[1:]}")
                outputs[key] = specification
        except (TypeError, KeyError, ValueError) as exc:
            fail("C3", file, f"cannot enumerate ZIP outputs: {exc}")

    used = set()
    for component, reference in mapping.items():
        if not isinstance(reference, dict) or set(reference) != {"workflow", "job", "value"}:
            fail("C2", MAP, f"{component}: expected only workflow/job/value references")
            continue
        workflow, job, selector = reference["workflow"], reference["job"], reference["value"]
        if job not in known_jobs.get(workflow, {}):
            fail("C2", MAP, f"{component}: {workflow} has no release job {job}")
            continue
        if not isinstance(selector, dict) or set(selector) - {"arch", "target", "step"}:
            fail("C3", MAP, f"{component}: invalid selector {selector!r}")
            continue
        key = workflow, job, tuple(sorted(selector.items()))
        if key in used:
            fail("C1", MAP, f"{component}: duplicate reference to {workflow}:{job} {selector}")
        used.add(key)
        if key not in outputs:
            fail("C3", MAP, f"{component}: {workflow}:{job} has no ZIP output for {selector}")
            continue
        if component not in manifest:
            continue
        platform, artifact = outputs[key]
        spec = manifest[component]
        if artifact != spec["artifact"]:
            fail("C4", MAP, f"{component}: {artifact!r} != {spec['artifact']!r}")
        if platform != spec["platform"] or (
            platform != "any" and not artifact.endswith(f"-{platform}.zip")
        ):
            fail(
                "C5",
                MAP,
                f"{component}: workflow platform {platform!r}, "
                f"manifest {spec['platform']!r}, ZIP {artifact!r}",
            )
        rows.append((component, f"{workflow}:{job}", platform, artifact))
    for workflow, job, selector in sorted(outputs.keys() - used):
        fail("C1", MAP, f"unmapped ZIP output {workflow}:{job} {dict(selector)}")

    publish = re.compile(
        r"\bgh\s+release\s+(?:upload|create)\b|uses:\s*(?:softprops/action-gh-release|actions/(?:create-release|upload-release-asset))@"
    )
    for file in sorted((root / ".github/workflows").iterdir()):
        if file.suffix not in {".yml", ".yaml"} or file.name in {
            *WORKFLOWS,
            Path(V1_WORKFLOW).name,
        }:
            continue
        for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            if publish.search(line) and not line.lstrip().startswith("#"):
                fail("C8", file.relative_to(root), "unexpected release publisher", number)

    if set(read(V1_WORKFLOW).get("on", {})) != {"workflow_dispatch"}:
        fail("C9", V1_WORKFLOW, "deprecated workflow must be manual-only")
    for file in V1_FILES:
        path = root / file
        if not path.is_file() or "已弃用" not in "\n".join(
            path.read_text(encoding="utf-8").splitlines()[:3]
        ):
            fail("C9", file, "missing deprecation header")
    return rows, errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rows, errors = check(args.root)
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False))
    elif errors:
        for item in errors:
            print(f"::error file={item['file']},line={item['line']}::{item['message']}")
    else:
        for row in rows:
            print(" → ".join(row))
        print(f"OK: {len(rows)} release components")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
