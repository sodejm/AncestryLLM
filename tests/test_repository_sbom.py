"""Exercise the repository SBOM command against the committed dependency inputs."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from scripts.generate_repository_sbom import INPUT_PATHS, OUTPUT_PATH


def _copy_inputs(destination: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    for relative_path in INPUT_PATHS:
        target = destination / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative_path, target)


def _run_command(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.generate_repository_sbom",
            "--root",
            str(root),
            *arguments,
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
    )


def test_repository_sbom_covers_each_committed_lockfile(tmp_path: Path) -> None:
    """Generate a deterministic CycloneDX inventory with coverage from each lock."""
    _copy_inputs(tmp_path)
    generated = _run_command(tmp_path)
    assert generated.returncode == 0, generated.stderr
    payload = (tmp_path / OUTPUT_PATH).read_bytes()
    document = json.loads(payload)
    assert document["bomFormat"] == "CycloneDX"
    assert document["specVersion"] == "1.6"
    components = {item["purl"]: item for item in document["components"]}
    assert len(components) == len(document["components"])
    assert all(purl == item["bom-ref"] for purl, item in components.items())
    assert {source["name"] for source in document["metadata"]["properties"]} == {
        f"ancestryllm:sha256:{path}" for path in INPUT_PATHS
    }

    def source_contains(source: str, purl_start: str) -> bool:
        return any(
            purl.startswith(purl_start)
            and {"name": "ancestryllm:lockfile", "value": source} in component["properties"]
            for purl, component in components.items()
        )

    assert source_contains("uv.lock", "pkg:pypi/fastapi@")
    assert source_contains("scripts/run_pinned_semgrep.py.lock", "pkg:pypi/semgrep@")
    assert source_contains("desktop/pnpm-lock.yaml", "pkg:npm/%40vitejs/plugin-react@")
    assert source_contains("desktop/pnpm-lock.yaml", "pkg:npm/pnpm@")
    assert source_contains("desktop/toolchain/pnpm/package-lock.json", "pkg:npm/pnpm@")
    assert _run_command(tmp_path, "--check").returncode == 0
    assert _run_command(tmp_path).returncode == 0
    assert (tmp_path / OUTPUT_PATH).read_bytes() == payload
    root = Path(__file__).resolve().parents[1]
    tracked_check = _run_command(root, "--check")
    assert tracked_check.returncode == 0, tracked_check.stderr


def test_repository_sbom_rejects_missing_and_stale_inventories(tmp_path: Path) -> None:
    """Fail a check for absent output or a drifted input and leave output untouched."""
    _copy_inputs(tmp_path)
    output_path = tmp_path / OUTPUT_PATH
    result = _run_command(tmp_path, "--check")
    assert result.returncode == 1
    assert "missing" in result.stderr
    assert not output_path.exists()
    assert _run_command(tmp_path).returncode == 0
    previous = output_path.read_bytes()

    lock_path = tmp_path / "desktop" / "toolchain" / "pnpm" / "package-lock.json"
    lock_path.write_bytes(lock_path.read_bytes() + b"\n")
    result = _run_command(tmp_path, "--check")
    assert result.returncode == 1
    assert "stale" in result.stderr
    assert output_path.read_bytes() == previous
    assert _run_command(tmp_path).returncode == 0
    assert output_path.read_bytes() != previous
    assert _run_command(tmp_path, "--check").returncode == 0


def test_repository_sbom_rejects_unsupported_lock_format(tmp_path: Path) -> None:
    """Fail explicitly and retain the previous SBOM when lock coverage is uncertain."""
    _copy_inputs(tmp_path)
    assert _run_command(tmp_path).returncode == 0
    output_path = tmp_path / OUTPUT_PATH
    previous = output_path.read_bytes()
    lock_path = tmp_path / "desktop" / "pnpm-lock.yaml"
    lock_path.write_bytes(
        lock_path.read_bytes().replace(b"lockfileVersion: '9.0'", b"lockfileVersion: '10.0'")
    )
    result = _run_command(tmp_path)
    assert result.returncode == 1
    assert "desktop/pnpm-lock.yaml" in result.stderr
    assert "version" in result.stderr
    assert output_path.read_bytes() == previous
