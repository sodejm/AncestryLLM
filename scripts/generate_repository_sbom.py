"""Generate a deterministic CycloneDX inventory of the repository's locked packages."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from scripts.generate_sbom import SbomError, _publish_atomically, serialize_sbom

OUTPUT_PATH = "repository.cdx.json"
PYTHON_LOCKS = ("uv.lock", "scripts/run_pinned_semgrep.py.lock")
PNPM_LOCK = "desktop/pnpm-lock.yaml"
NPM_LOCK = "desktop/toolchain/pnpm/package-lock.json"
INPUT_PATHS = (
    *PYTHON_LOCKS,
    PNPM_LOCK,
    NPM_LOCK,
    "pyproject.toml",
    "desktop/package.json",
    "desktop/pnpm-workspace.yaml",
    "desktop/toolchain/pnpm/package.json",
)
PYPI_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
NPM_NAME = re.compile(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+", re.IGNORECASE)
NPM_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9a-z.-]+)?(?:\+[0-9a-z.-]+)?", re.IGNORECASE
)


class RepositorySbomError(ValueError):
    """Identify an input that cannot be reliably inventoried."""


def _read_inputs(root: Path) -> dict[str, bytes]:
    inputs = {}
    for source in INPUT_PATHS:
        try:
            inputs[source] = (root / source).read_bytes()
        except OSError as error:
            raise RepositorySbomError(f"Cannot read {source}: {error.strerror}") from error
    return inputs


def _python_packages(content: bytes, source: str, project: dict[str, Any]) -> list[tuple[str, str]]:
    lock = tomllib.loads(content.decode("utf-8"))
    if lock.get("version") != 1 or not isinstance(lock.get("package"), list):
        raise RepositorySbomError(f"{source}: unsupported uv lockfile version or package table")
    packages = []
    for entry in lock["package"]:
        name = entry["name"]
        version = entry["version"]
        if (
            source == "uv.lock"
            and name == project["name"]
            and version == project["version"]
            and entry.get("source") == {"editable": "."}
        ):
            continue
        if entry.get("source") != {"registry": "https://pypi.org/simple"}:
            raise RepositorySbomError(
                f"{source}: unsupported registry or package source for {name}"
            )
        normalized_name = re.sub(r"[-_.]+", "-", name).lower()
        if not PYPI_NAME.fullmatch(normalized_name) or not isinstance(version, str) or not version:
            raise RepositorySbomError(f"{source}: invalid Python package identity for {name}")
        packages.append((normalized_name, version))
    return packages


def _npm_identity(name: str, version: str, source: str) -> tuple[str, str]:
    if not NPM_NAME.fullmatch(name) or not NPM_VERSION.fullmatch(version):
        raise RepositorySbomError(
            f"{source}: unsupported npm package identity for {name}@{version}"
        )
    return name, version


def _pnpm_packages(content: bytes) -> list[tuple[str, str]]:
    locks = list(yaml.safe_load_all(content))
    if not locks:
        raise RepositorySbomError(f"{PNPM_LOCK}: no lockfile documents")
    packages = []
    for lock in locks:
        if not isinstance(lock, dict) or str(lock.get("lockfileVersion")) != "9.0":
            raise RepositorySbomError(f"{PNPM_LOCK}: unsupported pnpm lockfile version")
        records = lock.get("packages")
        if not isinstance(records, dict):
            raise RepositorySbomError(f"{PNPM_LOCK}: invalid pnpm package table")
        for label, record in records.items():
            name, _, version = label.rpartition("@")
            resolution = record.get("resolution", {})
            if set(resolution) != {"integrity"} or not resolution["integrity"]:
                raise RepositorySbomError(f"{PNPM_LOCK}: unsupported package source for {label}")
            packages.append(_npm_identity(name, version, PNPM_LOCK))
    return packages


def _npm_packages(content: bytes) -> list[tuple[str, str]]:
    lock = json.loads(content)
    if lock.get("lockfileVersion") != 3 or not isinstance(lock.get("packages"), dict):
        raise RepositorySbomError(f"{NPM_LOCK}: unsupported npm lockfile version or package table")
    packages = []
    for location, entry in lock["packages"].items():
        if not location:
            continue
        if not location.startswith("node_modules/") or not entry.get("resolved", "").startswith(
            "https://registry.npmjs.org/"
        ):
            raise RepositorySbomError(f"{NPM_LOCK}: unsupported npm package source for {location}")
        installed_name = location.rsplit("node_modules/", 1)[-1]
        packages.append(
            _npm_identity(entry.get("name", installed_name), entry["version"], NPM_LOCK)
        )
    return packages


def _components(inputs: dict[str, bytes], project: dict[str, Any]) -> list[dict[str, Any]]:
    sources: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for source in PYTHON_LOCKS:
        for name, version in _python_packages(inputs[source], source, project):
            sources["pypi", name, version].add(source)
    for source, packages in (
        (PNPM_LOCK, _pnpm_packages(inputs[PNPM_LOCK])),
        (NPM_LOCK, _npm_packages(inputs[NPM_LOCK])),
    ):
        for name, version in packages:
            sources["npm", name, version].add(source)

    components = []
    for (ecosystem, full_name, version), paths in sorted(sources.items()):
        group, _, name = full_name.rpartition("/")
        purl = f"pkg:{ecosystem}/{quote(full_name)}@{quote(version, safe='')}"
        component = {
            "type": "library",
            "bom-ref": purl,
            "name": name,
            "version": version,
            "purl": purl,
            "properties": [
                {"name": "ancestryllm:lockfile", "value": source} for source in sorted(paths)
            ],
        }
        if group:
            component["group"] = group
        components.append(component)
    return components


def _render(root: Path) -> str:
    inputs = _read_inputs(root)
    project = tomllib.loads(inputs["pyproject.toml"].decode("utf-8"))["project"]
    document = {
        "$schema": "http://cyclonedx.org/schema/bom-1.6.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": project["name"],
                "version": project["version"],
            },
            "properties": [
                {
                    "name": f"ancestryllm:sha256:{path}",
                    "value": hashlib.sha256(content).hexdigest(),
                }
                for path, content in sorted(inputs.items())
            ],
        },
        "components": _components(inputs, project),
    }
    return serialize_sbom(document)


def main() -> int:
    """Write the SBOM or check the tracked file without modifying it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root")
    parser.add_argument("--check", action="store_true", help="check without writing")
    options = parser.parse_args()
    output = options.root / OUTPUT_PATH
    try:
        rendered = _render(options.root)
        if options.check:
            if not output.is_file():
                raise RepositorySbomError(f"{OUTPUT_PATH} is missing. Run make repository-sbom.")
            if output.read_bytes() != rendered.encode("utf-8"):
                raise RepositorySbomError(f"{OUTPUT_PATH} is stale. Run make repository-sbom.")
        else:
            _publish_atomically(output, rendered)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        yaml.YAMLError,
        SbomError,
    ) as error:
        print(f"Repository SBOM check or generation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
