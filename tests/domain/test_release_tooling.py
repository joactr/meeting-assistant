from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLING = ROOT / "tooling"
WORKERS = ROOT / "workers"
for directory in (str(TOOLING), str(WORKERS)):
    if directory not in sys.path:
        sys.path.insert(0, directory)

import build as worker_build  # noqa: E402
import publish  # noqa: E402
import release  # noqa: E402
import release_local  # noqa: E402
import run as tooling_run  # noqa: E402


def _fake_sig() -> str:
    return base64.b64encode(b"untrusted comment: fake sig\nAAAA\n").decode("ascii")


def test_canonical_asset_name_normalizes_spaces_and_darwin_targets() -> None:
    assert (
        release.canonical_asset_name("Meeting Assistant_1.0.0-beta.15_x64-setup.exe")
        == "Meeting.Assistant_1.0.0-beta.15_x64-setup.exe"
    )
    assert (
        release.canonical_asset_name("Meeting Assistant.app.tar.gz", target="darwin-aarch64")
        == "Meeting.Assistant-darwin-aarch64.app.tar.gz"
    )
    assert (
        release.canonical_asset_name("Meeting Assistant.app.tar.gz.sig", target="darwin-aarch64")
        == "Meeting.Assistant-darwin-aarch64.app.tar.gz.sig"
    )
    assert (
        release.canonical_asset_name("Meeting Assistant.app.tar.gz", target="darwin-x86_64")
        == "Meeting.Assistant-darwin-x86_64.app.tar.gz"
    )
    # Idempotent when already suffixed.
    assert (
        release.canonical_asset_name(
            "Meeting.Assistant-darwin-aarch64.app.tar.gz", target="darwin-aarch64"
        )
        == "Meeting.Assistant-darwin-aarch64.app.tar.gz"
    )


def test_staged_macos_arm64_and_x86_64_inventories_stay_distinct_through_manifest_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "release.toml").write_text(
        'version = "1.0.0-beta.15"\n[publisher]\nrepository = "owner/repo"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "OUTPUT", tmp_path / "artifacts" / "release")

    merged = tmp_path / "target" / "release" / "bundle"
    merged.mkdir(parents=True)

    # Simulate two macOS native jobs producing identically named Tauri updater archives.
    for target, payload_bytes in (
        ("darwin-aarch64", b"arm64-archive"),
        ("darwin-x86_64", b"x86_64-archive"),
    ):
        job_bundle = tmp_path / f"job-{target}"
        job_bundle.mkdir()
        app_tar = job_bundle / "Meeting Assistant.app.tar.gz"
        app_tar.write_bytes(payload_bytes)
        app_sig = job_bundle / "Meeting Assistant.app.tar.gz.sig"
        app_sig.write_text(_fake_sig(), encoding="utf-8")

        monkeypatch.setattr(release, "packaged_files", lambda files=[app_tar]: list(files))
        release.stage(target, merged)

    # Also stage Windows installer with spaces in its product name.
    win_bundle = tmp_path / "job-win"
    win_bundle.mkdir()
    win_exe = win_bundle / "Meeting Assistant_1.0.0-beta.15_x64-setup.exe"
    win_exe.write_bytes(b"win-exe")
    win_sig = win_bundle / "Meeting Assistant_1.0.0-beta.15_x64-setup.exe.sig"
    win_sig.write_text(_fake_sig(), encoding="utf-8")
    monkeypatch.setattr(release, "packaged_files", lambda files=[win_exe]: list(files))
    release.stage("windows-x86_64", merged)

    # Assembly generates manifest from merged staged inventory and publisher resolves every URL.
    release.manifest()
    latest = json.loads((release.OUTPUT / "latest.json").read_text(encoding="utf-8"))
    platforms = latest["platforms"]
    assert platforms["darwin-aarch64"]["url"].endswith(
        "/v1.0.0-beta.15/Meeting.Assistant-darwin-aarch64.app.tar.gz"
    )
    assert platforms["darwin-x86_64"]["url"].endswith(
        "/v1.0.0-beta.15/Meeting.Assistant-darwin-x86_64.app.tar.gz"
    )
    assert platforms["windows-x86_64"]["url"].endswith(
        "/v1.0.0-beta.15/Meeting.Assistant_1.0.0-beta.15_x64-setup.exe"
    )

    assets = publish.collect_release_assets()
    for entry in platforms.values():
        asset_name = entry["url"].rsplit("/", 1)[-1]
        assert asset_name in assets
        assert assets[asset_name].is_file()


def test_split_archive_streams_bounded_parts_and_preserves_bytes(tmp_path: Path) -> None:
    payload = b"0123456789" * 100 + b"XYZ"
    archive = tmp_path / "sample.zip"
    archive.write_bytes(payload)

    parts = worker_build.split_archive(archive, tmp_path, "sample", part_limit=350, chunk_size=64)
    assert not archive.exists()
    assert [p.name for p in parts] == [
        "sample.part1.zip",
        "sample.part2.zip",
        "sample.part3.zip",
    ]
    assert [p.stat().st_size for p in parts] == [350, 350, 303]
    assert b"".join(p.read_bytes() for p in parts) == payload


def _setup_release_local_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, version: str = "1.0.0-beta.1"
) -> dict[str, object]:
    keys = tmp_path / "keys"
    audits = keys / "reviews"
    runtimes = tmp_path / "engine" / "catalog" / "runtimes"
    stage = tmp_path / "artifacts" / "release-local"
    release_output = tmp_path / "artifacts" / "release"
    keys.mkdir(parents=True)
    audits.mkdir(parents=True)
    runtimes.mkdir(parents=True)
    release_output.mkdir(parents=True)
    (keys / "catalog-signing-key.pem").write_text("fake-key", encoding="utf-8")
    (keys / "updater.key").write_text("fake-updater-key", encoding="utf-8")
    (release_output / "latest.json").write_text(
        json.dumps({"version": "1.0.0-beta.2"}) + "\n", encoding="utf-8"
    )
    (release_output / "THIRD_PARTY_NOTICES.txt").write_text("notices\n", encoding="utf-8")

    installer = (
        tmp_path / "target" / "release" / "bundle" / "Meeting Assistant_1.0.0-beta.2_x64-setup.exe"
    )

    state: dict[str, object] = {
        "current_version": version,
        "dirty": False,
        "branch": "main",
        "build_calls": [],
        "finalize_calls": [],
        "bump_calls": [],
        "git_calls": [],
        "uploaded": [],
        "build_payload": b"first-build-archive-bytes",
    }

    monkeypatch.setattr(release_local, "ROOT", tmp_path)
    monkeypatch.setattr(release_local, "KEYS", keys)
    monkeypatch.setattr(release_local, "AUDITS", audits)
    monkeypatch.setattr(release_local, "RUNTIMES", runtimes)
    monkeypatch.setattr(release_local, "STAGE", stage)
    monkeypatch.setattr(release, "OUTPUT", release_output)
    monkeypatch.setattr(release, "packaged_files", lambda: [installer])

    monkeypatch.setattr(
        release_local,
        "release_config",
        lambda: {
            "version": state["current_version"],
            "publisher": {"repository": "owner/repo"},
        },
    )
    monkeypatch.setattr(release_local, "github_token", lambda: "fake-token")
    monkeypatch.setattr(release_local, "changed_families", lambda: ["stt"])
    monkeypatch.setattr(release_local, "_worker_python_version", lambda family: "3.11.9")
    monkeypatch.setattr(
        release_local,
        "build_inputs",
        lambda family, worker_python=None: {
            "worker_lock_sha256": "lock-digest",
            "python": worker_python or "3.11.9",
        },
    )

    def fake_git(*args: str) -> str:
        cast_calls = state["git_calls"]
        assert isinstance(cast_calls, list)
        cast_calls.append(args)
        if args == ("status", "--porcelain"):
            return " M release.toml" if state["dirty"] else ""
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return str(state["branch"])
        if args[:3] == ("ls-remote", "--tags", "origin"):
            return ""
        return ""

    def fake_bump(old: str, new: str) -> None:
        bump_calls = state["bump_calls"]
        assert isinstance(bump_calls, list)
        bump_calls.append((old, new))
        state["current_version"] = new
        state["dirty"] = True

    def fake_py(*args: str) -> None:
        script = Path(args[0]).name
        if script == "build.py":
            family = args[1]
            out_dir = Path(args[args.index("--output") + 1])
            ver = args[args.index("--version") + 1]
            build_calls = state["build_calls"]
            assert isinstance(build_calls, list)
            build_calls.append((family, ver))
            folder = out_dir / f"{family}-{ver}-{release_local.PLATFORM}"
            folder.mkdir(parents=True)
            payload = state["build_payload"]
            assert isinstance(payload, bytes)
            (folder / f"{folder.name}.zip").write_bytes(payload)
            (folder / f"{folder.name}.catalog.json").write_text(
                json.dumps({"revision": ver, "signature": None}) + "\n", encoding="utf-8"
            )
        elif script == "finalize.py":
            finalize_calls = state["finalize_calls"]
            assert isinstance(finalize_calls, list)
            finalize_calls.append(args)
            catalog = Path(args[1])
            catalog.write_text(json.dumps({"signed": True}) + "\n", encoding="utf-8")
        elif script == "release.py":
            return

    class FakeGitHub:
        def __init__(self, repository: str, token: str) -> None:
            self.repository = repository
            self.token = token

        def json(self, path: str, method: str = "GET", value: object = None) -> dict[str, object]:
            return {"id": 42}

        def upload(self, release_id: int, asset: Path) -> None:
            uploaded = state["uploaded"]
            assert isinstance(uploaded, list)
            uploaded.append(asset.name)

    class FakeResponse(io.BytesIO):
        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *exc: object) -> None:
            self.close()

    def fake_package() -> None:
        installer.parent.mkdir(parents=True, exist_ok=True)
        installer.write_bytes(b"fake-exe")
        installer.with_name(installer.name + ".sig").write_text(_fake_sig(), encoding="utf-8")

    monkeypatch.setattr(release_local, "git", fake_git)
    monkeypatch.setattr(release_local, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(release_local, "bump", fake_bump)
    monkeypatch.setattr(release_local, "py", fake_py)
    monkeypatch.setattr(release_local, "package", fake_package)
    monkeypatch.setattr(release_local.publish, "GitHub", FakeGitHub)
    monkeypatch.setattr(
        release_local.urllib.request,
        "urlopen",
        lambda url, timeout=60: FakeResponse(
            json.dumps({"version": state["current_version"]}).encode("utf-8")
        ),
    )
    return state


def test_release_local_resumes_with_staged_archive_after_adding_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _setup_release_local_env(tmp_path, monkeypatch)
    target_version = "1.0.0-beta.2"
    expected_sha = hashlib.sha256(b"first-build-archive-bytes").hexdigest()

    # First run builds the runtime pack, persists resume state, and stops before bumping versions.
    with pytest.raises(tooling_run.GateError, match=expected_sha):
        release_local.main(target_version)

    assert state["bump_calls"] == []
    assert state["current_version"] == "1.0.0-beta.1"
    assert state["dirty"] is False
    assert state["build_calls"] == [("stt", target_version)]
    assert state["finalize_calls"] == []
    assert (release_local.STAGE / release_local.STATE_FILE).is_file()

    # Maintainer inspects the staged archive and writes an artifact-bound review.
    # Change build_payload so any unintended rebuild would produce a different digest.
    state["build_payload"] = b"different-bytes-if-rebuilt"
    review_path = (
        release_local.AUDITS
        / f"stt-{target_version}-{release_local.PLATFORM}.catalog.json.review.json"
    )
    review_path.write_text(
        json.dumps(
            {
                "approved": True,
                "artifact_sha256": expected_sha,
                "reviewer": "maintainer",
                "evidence": "checked notices and manifest",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Rerun with the same version succeeds, reuses the staged archive without rebuilding,
    # bumps versions once, finalizes, publishes, and clears resume state.
    release_local.main(target_version)

    assert state["build_calls"] == [("stt", target_version)]
    assert state["bump_calls"] == [("1.0.0-beta.1", target_version)]
    finalize_calls = state["finalize_calls"]
    assert isinstance(finalize_calls, list)
    assert len(finalize_calls) == 1
    assert not (release_local.STAGE / release_local.STATE_FILE).exists()
    assert (release_local.RUNTIMES / f"stt-{release_local.PLATFORM}.json").is_file()


def test_release_local_rebuilds_if_staged_archive_digest_mismatches_resume_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _setup_release_local_env(tmp_path, monkeypatch)
    target_version = "1.0.0-beta.2"
    first_sha = hashlib.sha256(b"first-build-archive-bytes").hexdigest()

    with pytest.raises(tooling_run.GateError, match=first_sha):
        release_local.main(target_version)

    # Corrupt the staged archive so it no longer matches the persisted resume-state sha256.
    staged_zip = (
        release_local.STAGE
        / "runtimes"
        / f"stt-{target_version}-{release_local.PLATFORM}"
        / f"stt-{target_version}-{release_local.PLATFORM}.zip"
    )
    staged_zip.write_bytes(b"corrupted-bytes")

    # Second run detects the mismatch and rebuilds instead of trusting the tampered archive.
    state["build_payload"] = b"rebuilt-clean-bytes"
    rebuilt_sha = hashlib.sha256(b"rebuilt-clean-bytes").hexdigest()
    with pytest.raises(tooling_run.GateError, match=rebuilt_sha):
        release_local.main(target_version)

    assert state["build_calls"] == [("stt", target_version), ("stt", target_version)]
    assert state["bump_calls"] == []


def test_release_local_preserves_fresh_run_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _setup_release_local_env(tmp_path, monkeypatch)

    with pytest.raises(tooling_run.GateError, match="already 1.0.0-beta.1"):
        release_local.main("1.0.0-beta.1")

    state["dirty"] = True
    with pytest.raises(tooling_run.GateError, match="clean main checkout"):
        release_local.main("1.0.0-beta.2")
