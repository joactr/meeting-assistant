"""One-command local Windows release: `python tooling/run.py release-local 1.0.0-beta.2`.

Bumps the app version, rebuilds and signs only runtime packs whose worker source,
lock, protocol or packaging inputs changed (unchanged packs keep pointing at their
earlier release), packages the updater-signed installer, writes latest.json,
commits, tags, pushes and publishes the runtime packs before the app. Release
candidates stay off the default releases/latest/download/latest.json feed.

Keys live outside the repo in MEETING_RELEASE_KEYS (default ~/.meeting-assistant-release):
catalog-signing-key.pem (runtime catalogs) and updater.key (Tauri updater, no password).
Artifact-bound runtime reviews live in MEETING_RUNTIME_LICENSE_AUDIT_DIRECTORY
(default MEETING_RELEASE_KEYS/reviews) as `<catalog filename>.review.json`.
The GitHub token comes from `git credential fill`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import publish
import release
from run import ROOT, GateError, executable, npm, package, py, release_config, run, uv

KEYS = Path(os.environ.get("MEETING_RELEASE_KEYS", Path.home() / ".meeting-assistant-release"))
AUDITS = Path(os.environ.get("MEETING_RUNTIME_LICENSE_AUDIT_DIRECTORY", KEYS / "reviews"))
PLATFORM = "windows-x86_64"
RUNTIMES = ROOT / "engine" / "catalog" / "runtimes"
STAGE = ROOT / "artifacts" / "release-local"
STATE_FILE = "resume-state.json"


def pep440(version: str) -> str:
    return re.sub(
        r"-(alpha|beta|rc)\.(\d+)$",
        lambda m: {"alpha": "a", "beta": "b", "rc": "rc"}[m[1]] + m[2],
        version,
    )


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def github_token() -> str:
    output = subprocess.run(
        ["git", "credential", "fill"],
        # Older Git for Windows rejects the CRLF inserted by text-mode stdin.
        input=b"protocol=https\nhost=github.com\n\n",
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if not fields.get("password"):
        raise GateError("No GitHub credential available from git credential fill")
    return fields["password"]


def _worker_python_version(family: str) -> str:
    output = subprocess.run(
        [
            executable("uv"),
            "run",
            "--project",
            str(ROOT / "workers" / family),
            "--frozen",
            "--group",
            "build",
            "python",
            "-c",
            "import platform; print(platform.python_version())",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
    return output


# (signed, current) digests of workers/build.py whose difference cannot reach the packs of
# existing families, reviewed by hand. Any later edit of the builder voids the entry.
EQUIVALENT_BUILDERS = {
    # Adds the tinyasr family only.
    (
        "cad2b97fa37325c77479c1d1dcce1df14fcc9743853b4f2b776428b076e172aa",
        "f04c099beb0beaff19508aa3f85ddf53339d3581d599ca768d89a218e0d62809",
    ),
}


def build_inputs(family: str, *, worker_python: str | None = None) -> dict[str, str]:
    """Digest every packaging input that determines a runtime pack's bytes."""
    inputs = {
        "worker_lock_sha256": release.digest(ROOT / "workers" / family / "uv.lock"),
        "source_sha256": release.digest(
            ROOT / "workers" / family.removesuffix("-cuda") / "worker.py"
        ),
        "protocol_source_sha256": release.digest(
            ROOT / "engine/meeting_assistant/infrastructure/workers/runtime.py"
        ),
        "builder_sha256": release.digest(ROOT / "workers/build.py"),
        "notices_sha256": release.digest(ROOT / "workers/notices.py"),
        "descriptor_sha256": release.digest(RUNTIMES / f"{family}.json"),
    }
    if worker_python is not None:
        inputs["python"] = worker_python
    return inputs


def changed_families() -> list[str]:
    """Families whose signed descriptor was built from different worker/packaging inputs,
    plus families with a source descriptor but no signed build yet (new packs)."""
    signed = {
        descriptor.name.removesuffix(f"-{PLATFORM}.json")
        for descriptor in RUNTIMES.glob(f"*-{PLATFORM}.json")
    }
    changed = [
        descriptor.name.removesuffix(".json")
        for descriptor in sorted(RUNTIMES.glob("*.json"))
        if not descriptor.name.endswith(f"-{PLATFORM}.json")
        and descriptor.name.removesuffix(".json") not in signed
    ]
    for family in sorted(signed):
        descriptor = RUNTIMES / f"{family}-{PLATFORM}.json"
        built = json.loads(descriptor.read_text(encoding="utf-8"))["runtime_manifest"]["build"]
        current = build_inputs(family, worker_python=_worker_python_version(family))
        if (built.get("builder_sha256"), current["builder_sha256"]) in EQUIVALENT_BUILDERS:
            current["builder_sha256"] = built["builder_sha256"]
        if any(built.get(key) != value for key, value in current.items()):
            changed.append(family)
    return changed


def bump(old: str, new: str) -> None:
    edits = [
        ("release.toml", 'version = "{}"', old, new),
        ("Cargo.toml", 'version = "{}"', old, new),
        ("apps/desktop/src-tauri/tauri.conf.json", '"version": "{}"', old, new),
        ("engine/pyproject.toml", 'version = "{}"', pep440(old), pep440(new)),
        ("engine/meeting_assistant/__init__.py", '__version__ = "{}"', pep440(old), pep440(new)),
    ]
    for name, pattern, a, b in edits:
        path = ROOT / name
        data = path.read_bytes()  # bytes keep the file's line endings intact
        before, after = pattern.format(a).encode(), pattern.format(b).encode()
        if before not in data:
            raise GateError(f"{name} does not contain {before.decode()}")
        path.write_bytes(data.replace(before, after, 1))
    npm("version", new, "--no-git-tag-version", "--allow-same-version")
    run(executable("cargo"), "update", "--workspace")
    uv("lock")


def _archive_sha256(folder: Path) -> str:
    # Oversized archives are split into ordered parts; the reviewed
    # artifact digest is the SHA256 of their concatenation.
    def part_order(path: Path) -> int:
        return (
            int(path.name.removesuffix(".zip").rsplit(".part", 1)[-1])
            if ".part" in path.name
            else 0
        )

    parts = sorted(folder.glob("*.zip"), key=part_order)
    if not parts:
        raise GateError(f"No runtime archive parts found in {folder}")
    combined = hashlib.sha256()
    for part in parts:
        with part.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                combined.update(chunk)
    return combined.hexdigest()


def _load_resume_state(version: str, runtime_repo: str) -> dict[str, object] | None:
    state_path = STAGE / STATE_FILE
    if not state_path.is_file():
        return None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(state, dict)
        or state.get("version") != version
        or state.get("runtime_repository") != runtime_repo
    ):
        return None
    return state


def _save_resume_state(
    version: str,
    runtime_repo: str,
    families: list[str],
    packs: dict[str, dict[str, str]],
    inputs: dict[str, dict[str, str]],
) -> None:
    STAGE.mkdir(parents=True, exist_ok=True)
    state_path = STAGE / STATE_FILE
    payload = {
        "schema_version": 1,
        "version": version,
        "runtime_repository": runtime_repo,
        "families": families,
        "inputs": inputs,
        "packs": packs,
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _clear_resume_state() -> None:
    state_path = STAGE / STATE_FILE
    if state_path.is_file():
        state_path.unlink()


def _reusable_pack(
    family: str,
    version: str,
    expected_sha256: str | None,
    expected_inputs: dict[str, str] | None,
    current_inputs: dict[str, str],
) -> Path | None:
    if not expected_sha256 or expected_inputs != current_inputs:
        return None
    folder = STAGE / "runtimes" / f"{family}-{version}-{PLATFORM}"
    catalog = folder / f"{folder.name}.catalog.json"
    if not folder.is_dir() or not catalog.is_file():
        return None
    try:
        actual_sha256 = _archive_sha256(folder)
    except GateError:
        return None
    if actual_sha256 != expected_sha256:
        return None
    return folder


def _remove_staged_tree(folder: Path) -> None:
    if not folder.exists():
        return
    # Collecting Torch with extended paths also requires them during cleanup.
    if os.name == "nt" and not str(folder).startswith("\\\\?\\"):
        path = str(folder.absolute())
        folder = Path("\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path)

    def writable(remove, name, _error) -> None:  # git marks its objects read-only
        os.chmod(name, 0o700)
        remove(name)

    shutil.rmtree(folder, onexc=writable)


def _ensure_built_pack(
    family: str,
    version: str,
    *,
    runtime_repo: str,
    resume_state: dict[str, object] | None,
    current_inputs: dict[str, str],
) -> tuple[Path, str]:
    packs_meta = resume_state.get("packs") if isinstance(resume_state, dict) else None
    inputs_meta = resume_state.get("inputs") if isinstance(resume_state, dict) else None
    expected_sha256: str | None = None
    expected_inputs: dict[str, str] | None = None
    if isinstance(packs_meta, dict):
        entry = packs_meta.get(family)
        if isinstance(entry, dict) and isinstance(entry.get("sha256"), str):
            expected_sha256 = entry["sha256"]
    if isinstance(inputs_meta, dict):
        entry = inputs_meta.get(family)
        if isinstance(entry, dict):
            expected_inputs = {str(k): str(v) for k, v in entry.items()}

    reused = _reusable_pack(family, version, expected_sha256, expected_inputs, current_inputs)
    if reused is not None:
        assert expected_sha256 is not None
        print(f"Reusing staged runtime pack {reused.name} ({expected_sha256})", flush=True)
        return reused, expected_sha256

    output = STAGE / "runtimes"
    folder = output / f"{family}-{version}-{PLATFORM}"
    _remove_staged_tree(folder)
    py(
        str(ROOT / "workers/build.py"),
        family,
        "--accept-runtime-license",
        "--output",
        str(output),
        "--version",
        version,
        "--repository",
        runtime_repo,
    )
    actual_sha256 = _archive_sha256(folder)
    return folder, actual_sha256


def _validate_review(review: Path, folder_name: str, actual_sha256: str) -> None:
    if not review.is_file():
        raise GateError(
            f"Missing artifact-bound license review {review} for {folder_name} "
            f"(archive sha256: {actual_sha256}). Inspect the built archive's "
            "third-party-notices.json and runtime-manifest.json, then write a signed-off "
            "review file bound to that exact digest before rerunning."
        )
    try:
        audit = json.loads(review.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"Invalid artifact-bound license review {review}: {exc}") from exc
    if not (
        isinstance(audit, dict)
        and audit.get("approved") is True
        and audit.get("artifact_sha256") == actual_sha256
        and audit.get("reviewer")
        and audit.get("evidence")
    ):
        raise GateError(
            f"Artifact-bound license review {review} does not approve {folder_name} "
            f"with exact archive sha256 {actual_sha256}; update the review before rerunning."
        )


def build_pack(family: str, version: str, *, runtime_repo: str | None = None) -> Path:
    repo = runtime_repo or release.runtime_repository(release_config())
    current_inputs = build_inputs(family, worker_python=_worker_python_version(family))
    folder, actual_sha256 = _ensure_built_pack(
        family, version, runtime_repo=repo, resume_state=None, current_inputs=current_inputs
    )
    catalog = folder / f"{folder.name}.catalog.json"
    review = AUDITS / f"{catalog.name}.review.json"
    _validate_review(review, folder.name, actual_sha256)
    finalize_pack(family, folder, review)
    return folder


def finalize_pack(family: str, folder: Path, review: Path) -> None:
    catalog = folder / f"{folder.name}.catalog.json"
    py(
        str(ROOT / "workers/finalize.py"),
        str(catalog),
        "--license-audit",
        str(review),
        "--signing-key",
        str(KEYS / "catalog-signing-key.pem"),
    )
    shutil.copyfile(catalog, RUNTIMES / f"{family}-{PLATFORM}.json")


def _collect_pack_assets(packs: list[Path]) -> dict[str, Path]:
    by_name: dict[str, Path] = {}
    for folder in packs:
        for source in sorted(folder.iterdir()):
            if not source.is_file():
                continue
            if source.suffix == ".zip" or source.name.endswith("catalog.json"):
                name = release.canonical_asset_name(source.name)
                if name in by_name:
                    raise GateError(f"Duplicate runtime asset name: {name}")
                by_name[name] = source
    return by_name


def main(version: str | None) -> None:
    config = release_config()
    old = config["version"]
    repository = config["publisher"]["repository"]
    runtime_repo = release.runtime_repository(config)
    if not re.fullmatch(release.REPO_PATTERN, repository):
        raise GateError("publisher.repository must be a valid GitHub owner/repository")
    if not re.fullmatch(release.REPO_PATTERN, runtime_repo):
        raise GateError("publisher.runtime_repository must be a valid GitHub owner/repository")
    if runtime_repo == repository:
        raise GateError("publisher.runtime_repository must be separate from publisher.repository")
    if not version or not re.fullmatch(r"\d+\.\d+\.\d+(-(alpha|beta|rc)\.\d+)?", version):
        raise GateError("Usage: run.py release-local X.Y.Z[-beta.N|-rc.N]")
    for key in ("catalog-signing-key.pem", "updater.key"):
        if not (KEYS / key).is_file():
            raise GateError(f"Missing release key {KEYS / key}")
    if git("status", "--porcelain") or git("rev-parse", "--abbrev-ref", "HEAD") != "main":
        raise GateError("Release from a clean main checkout")
    if git("ls-remote", "--tags", "origin", f"v{version}"):
        raise GateError(f"Tag v{version} already exists on origin")
    if git("tag", "--list", f"v{version}"):
        raise GateError(f"Local tag v{version} already exists")
    token = github_token()
    runtime_token = os.environ.get("GH_RUNTIME_RELEASE_TOKEN") or token
    families = changed_families()
    print(f"Runtime packs to rebuild: {families or 'none'}", flush=True)

    resume_state = _load_resume_state(version, runtime_repo)
    if resume_state is None:
        _remove_staged_tree(STAGE)

    current_inputs = {
        family: build_inputs(family, worker_python=_worker_python_version(family))
        for family in families
    }
    built_packs: list[tuple[str, Path, str, Path]] = []
    persisted_packs: dict[str, dict[str, str]] = {}
    missing_reviews: list[str] = []
    for family in families:
        folder, actual_sha256 = _ensure_built_pack(
            family,
            version,
            runtime_repo=runtime_repo,
            resume_state=resume_state,
            current_inputs=current_inputs[family],
        )
        persisted_packs[family] = {"folder": folder.name, "sha256": actual_sha256}
        _save_resume_state(version, runtime_repo, families, persisted_packs, current_inputs)
        catalog = folder / f"{folder.name}.catalog.json"
        review = AUDITS / f"{catalog.name}.review.json"
        try:
            _validate_review(review, folder.name, actual_sha256)
        except GateError as exc:
            missing_reviews.append(str(exc))
        built_packs.append((family, folder, actual_sha256, review))

    if missing_reviews:
        raise GateError("\n".join(missing_reviews))

    # Re-verify archive digests against staged bytes before mutating tracked files.
    for _family, folder, expected_sha256, _review in built_packs:
        if _archive_sha256(folder) != expected_sha256:
            raise GateError(
                f"Staged runtime archive {folder.name} changed unexpectedly; "
                "remove artifacts/release-local and rerun."
            )

    if version != old:
        bump(old, version)
    packs: list[Path] = []
    for family, folder, _expected_sha256, review in built_packs:
        finalize_pack(family, folder, review)
        packs.append(folder)
    _clear_resume_state()
    shutil.rmtree(ROOT / "target/release/bundle", ignore_errors=True)
    os.environ["TAURI_SIGNING_PRIVATE_KEY"] = str(KEYS / "updater.key")
    os.environ.setdefault("TAURI_SIGNING_PRIVATE_KEY_PASSWORD", "")
    package()
    py(str(ROOT / "tooling/release.py"), "manifest")

    assets = publish.collect_release_assets(write_checksums=True)
    if set(assets) != {release.WINDOWS_INSTALLER_ASSET, "latest.json", "SHA256SUMS.txt"}:
        raise GateError("Expected exactly one Windows installer, the updater feed and checksums")
    runtime_assets = _collect_pack_assets(packs)

    if git("status", "--porcelain"):
        git("add", "-A")
        git("commit", "-m", f"Release {version}")
    git("tag", f"v{version}")
    run("git", "push", "origin", "main", f"v{version}")

    try:
        publish.distribute(
            publish.GitHub(repository, token),
            publish.GitHub(runtime_repo, runtime_token),
            version,
            assets,
            runtime_assets,
            publish=True,
        )
    except RuntimeError as exc:
        raise GateError(str(exc)) from exc

    if release.is_rc_version(version):
        print(f"Published prerelease v{version} (not marked latest; beta installs stay on beta)")
        return

    feed = f"https://github.com/{repository}/releases/latest/download/latest.json"
    for _ in range(10):  # the latest redirect can lag publication briefly
        with urllib.request.urlopen(feed, timeout=60) as response:
            served = json.load(response)["version"]
        if served == version:
            break
        time.sleep(6)
    else:
        raise GateError(f"{feed} still serves {served}")
    print(f"Published v{version}; updater feed serves {served}")
