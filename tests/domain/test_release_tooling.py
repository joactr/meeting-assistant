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
for directory in (str(TOOLING), str(ROOT)):
    if directory not in sys.path:
        sys.path.insert(0, directory)

import publish  # noqa: E402
import release  # noqa: E402
import release_local  # noqa: E402
import run as tooling_run  # noqa: E402

from workers import build as worker_build  # noqa: E402


def _fake_sig() -> str:
    return base64.b64encode(b"untrusted comment: fake sig\nAAAA\n").decode("ascii")


def test_canonical_asset_name_normalizes_windows_stable_name_and_darwin_targets() -> None:
    assert (
        release.canonical_asset_name("Meeting Assistant_1.0.0-beta.15_x64-setup.exe")
        == "Meeting-Assistant-Setup.exe"
    )
    assert (
        release.canonical_asset_name(
            "Meeting Assistant_1.0.0-rc.1_x64-setup.exe", target="windows-x86_64"
        )
        == "Meeting-Assistant-Setup.exe"
    )
    assert (
        release.canonical_asset_name("Meeting Assistant_1.0.0-rc.1_x64-setup.exe.sig")
        == "Meeting-Assistant-Setup.exe.sig"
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
        'version = "1.0.0-rc.1"\n'
        "[publisher]\n"
        'repository = "owner/repo"\n'
        'runtime_repository = "owner/repo-runtimes"\n',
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

    # Also stage Windows installer with spaces in its product name and a local THIRD_PARTY_NOTICES.
    release.OUTPUT.mkdir(parents=True, exist_ok=True)
    (release.OUTPUT / "THIRD_PARTY_NOTICES.txt").write_text("notices\n", encoding="utf-8")
    win_bundle = tmp_path / "job-win"
    win_bundle.mkdir()
    win_exe = win_bundle / "Meeting Assistant_1.0.0-rc.1_x64-setup.exe"
    win_exe.write_bytes(b"win-exe")
    win_sig = win_bundle / "Meeting Assistant_1.0.0-rc.1_x64-setup.exe.sig"
    win_sig.write_text(_fake_sig(), encoding="utf-8")
    monkeypatch.setattr(release, "packaged_files", lambda files=[win_exe]: list(files))
    release.stage("windows-x86_64", merged)

    # Assembly generates manifest from merged staged inventory and publisher resolves every URL.
    release.manifest()
    latest = json.loads((release.OUTPUT / "latest.json").read_text(encoding="utf-8"))
    platforms = latest["platforms"]
    assert platforms["darwin-aarch64"]["url"].endswith(
        "/v1.0.0-rc.1/Meeting.Assistant-darwin-aarch64.app.tar.gz"
    )
    assert platforms["darwin-x86_64"]["url"].endswith(
        "/v1.0.0-rc.1/Meeting.Assistant-darwin-x86_64.app.tar.gz"
    )
    assert platforms["windows-x86_64"]["url"].endswith("/v1.0.0-rc.1/Meeting-Assistant-Setup.exe")

    assets = publish.collect_release_assets(write_checksums=True)
    for entry in platforms.values():
        asset_name = entry["url"].rsplit("/", 1)[-1]
        assert asset_name in assets
        assert assets[asset_name].is_file()
    assert "latest.json" in assets
    assert "SHA256SUMS.txt" in assets
    assert not any(name.endswith(".sig") for name in assets)
    assert "THIRD_PARTY_NOTICES.txt" not in assets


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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str = "1.0.0-beta.1",
    runtime_repository: str = "owner/repo-runtimes",
    changed: list[str] | None = None,
    existing_tags: set[str] | None = None,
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
    tags = set(existing_tags or ())

    state: dict[str, object] = {
        "current_version": version,
        "dirty": False,
        "branch": "main",
        "build_calls": [],
        "finalize_calls": [],
        "bump_calls": [],
        "git_calls": [],
        "github_calls": [],
        "uploaded": [],
        "uploaded_by_repo": {},
        "urlopen_calls": [],
        "build_payload": b"first-build-archive-bytes",
        "existing_tags": tags,
    }

    monkeypatch.setattr(release_local, "ROOT", tmp_path)
    monkeypatch.setattr(release_local, "KEYS", keys)
    monkeypatch.setattr(release_local, "AUDITS", audits)
    monkeypatch.setattr(release_local, "RUNTIMES", runtimes)
    monkeypatch.setattr(release_local, "STAGE", stage)
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "OUTPUT", release_output)
    monkeypatch.setattr(release, "packaged_files", lambda: [installer])

    monkeypatch.setattr(
        release_local,
        "release_config",
        lambda: {
            "version": state["current_version"],
            "publisher": {
                "repository": "owner/repo",
                "runtime_repository": runtime_repository,
            },
        },
    )
    monkeypatch.setattr(release_local, "github_token", lambda: "fake-token")
    monkeypatch.setattr(
        release_local, "changed_families", lambda: ["stt"] if changed is None else list(changed)
    )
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
            return "sha\trefs/tags/" + args[3] if args[3] in tags else ""
        if args[:2] == ("tag", "--list"):
            return args[2] if args[2] in tags else ""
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
            repo = args[args.index("--repository") + 1] if "--repository" in args else None
            build_calls = state["build_calls"]
            assert isinstance(build_calls, list)
            build_calls.append((family, ver, repo))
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
            state["dirty"] = True
        elif script == "release.py":
            return

    class FakeGitHub:
        def __init__(self, repository: str, token: str) -> None:
            self.repository = repository
            self.token = token

        def request(self, url: str, *, method: str = "GET", **_kwargs: object) -> bytes:
            calls = state["github_calls"]
            assert isinstance(calls, list)
            calls.append((self.repository, method, url, None))
            return b"[]"

        def json(self, path: str, method: str = "GET", value: object = None) -> dict[str, object]:
            calls = state["github_calls"]
            assert isinstance(calls, list)
            calls.append((self.repository, method, path, value))
            if method == "PATCH":
                return {"id": 42, "draft": False}
            return {"id": 42}

        def upload(
            self, release_id: int, asset: Path, *, asset_name: str | None = None
        ) -> dict[str, object]:
            name = asset_name or asset.name
            uploaded = state["uploaded"]
            assert isinstance(uploaded, list)
            uploaded.append(name)
            by_repo = state["uploaded_by_repo"]
            assert isinstance(by_repo, dict)
            by_repo.setdefault(self.repository, []).append(name)
            return {"id": 1, "sha256": "sha256:fake", "bytes": asset.stat().st_size}

    class FakeResponse(io.BytesIO):
        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *exc: object) -> None:
            self.close()

    def fake_package() -> None:
        installer.parent.mkdir(parents=True, exist_ok=True)
        installer.write_bytes(b"fake-exe")
        installer.with_name(installer.name + ".sig").write_text(_fake_sig(), encoding="utf-8")

    def fake_urlopen(url: str, timeout: int = 60) -> FakeResponse:
        urlopen_calls = state["urlopen_calls"]
        assert isinstance(urlopen_calls, list)
        urlopen_calls.append(url)
        return FakeResponse(json.dumps({"version": state["current_version"]}).encode("utf-8"))

    monkeypatch.setattr(release_local, "git", fake_git)
    monkeypatch.setattr(release_local, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(release_local, "bump", fake_bump)
    monkeypatch.setattr(release_local, "py", fake_py)
    monkeypatch.setattr(release_local, "package", fake_package)
    monkeypatch.setattr(release_local.publish, "GitHub", FakeGitHub)
    monkeypatch.setattr(release_local.urllib.request, "urlopen", fake_urlopen)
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
    assert state["build_calls"] == [("stt", target_version, "owner/repo-runtimes")]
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

    assert state["build_calls"] == [("stt", target_version, "owner/repo-runtimes")]
    assert state["bump_calls"] == [("1.0.0-beta.1", target_version)]
    finalize_calls = state["finalize_calls"]
    assert isinstance(finalize_calls, list)
    assert len(finalize_calls) == 1
    assert not (release_local.STAGE / release_local.STATE_FILE).exists()
    assert (release_local.RUNTIMES / f"stt-{release_local.PLATFORM}.json").is_file()
    by_repo = state["uploaded_by_repo"]
    assert isinstance(by_repo, dict)
    assert sorted(by_repo["owner/repo"]) == [
        "Meeting-Assistant-Setup.exe",
        "SHA256SUMS.txt",
        "latest.json",
    ]
    assert sorted(by_repo["owner/repo-runtimes"]) == [
        f"stt-{target_version}-{release_local.PLATFORM}.catalog.json",
        f"stt-{target_version}-{release_local.PLATFORM}.zip",
    ]
    # Runtime packs are published before the app release.
    github_calls = state["github_calls"]
    assert isinstance(github_calls, list)
    repo_order = [
        repo for repo, method, path, _val in github_calls if method == "POST" and path == "releases"
    ]
    assert repo_order == ["owner/repo-runtimes", "owner/repo"]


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
    # A failed Torch build can leave license directories beyond Windows MAX_PATH.
    if sys.platform == "win32":
        package = Path("\\\\?\\" + str(staged_zip.parent)) / "package"
        license_file = package.joinpath(*(["third_party", "composable_kernel"] * 8), "LICENSE")
        license_file.parent.mkdir(parents=True)
        license_file.write_text("previous build", encoding="utf-8")

    # Second run detects the mismatch and rebuilds instead of trusting the tampered archive.
    state["build_payload"] = b"rebuilt-clean-bytes"
    rebuilt_sha = hashlib.sha256(b"rebuilt-clean-bytes").hexdigest()
    with pytest.raises(tooling_run.GateError, match=rebuilt_sha):
        release_local.main(target_version)
    assert not (staged_zip.parent / "package").exists()

    assert state["build_calls"] == [
        ("stt", target_version, "owner/repo-runtimes"),
        ("stt", target_version, "owner/repo-runtimes"),
    ]
    assert state["bump_calls"] == []


def test_release_local_preserves_fresh_run_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _setup_release_local_env(tmp_path, monkeypatch, existing_tags={"v1.0.0-beta.1"})

    with pytest.raises(tooling_run.GateError, match="already exists"):
        release_local.main("1.0.0-beta.1")

    state["dirty"] = True
    with pytest.raises(tooling_run.GateError, match="clean main checkout"):
        release_local.main("1.0.0-beta.2")


@pytest.mark.parametrize("runtime_repository", ["", "owner/repo"])
def test_release_local_requires_separate_pack_repository(tmp_path, monkeypatch, runtime_repository):
    state = _setup_release_local_env(tmp_path, monkeypatch, runtime_repository=runtime_repository)
    with pytest.raises(tooling_run.GateError):
        release_local.main("1.0.0-beta.2")
    assert not state["github_calls"]
    assert not state["build_calls"]


def test_release_local_same_version_rc_no_empty_commit_no_packs_and_prerelease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.0.0-rc.1] - 2026-12-15\n\n### Added\n- Split runtime packs.\n\n## [1.0.0-beta.15]\n- Earlier.\n",
        encoding="utf-8",
    )
    state = _setup_release_local_env(
        tmp_path,
        monkeypatch,
        version="1.0.0-rc.1",
        changed=[],
    )

    release_local.main("1.0.0-rc.1")

    assert state["bump_calls"] == []
    git_calls = state["git_calls"]
    assert isinstance(git_calls, list)
    assert not any(call and call[0] == "commit" for call in git_calls)
    assert ("tag", "v1.0.0-rc.1") in git_calls

    by_repo = state["uploaded_by_repo"]
    assert isinstance(by_repo, dict)
    assert "owner/repo-runtimes" not in by_repo
    assert sorted(by_repo["owner/repo"]) == [
        "Meeting-Assistant-Setup.exe",
        "SHA256SUMS.txt",
        "latest.json",
    ]

    github_calls = state["github_calls"]
    assert isinstance(github_calls, list)
    post_app = next(
        val
        for repo, method, path, val in github_calls
        if repo == "owner/repo" and method == "POST" and path == "releases"
    )
    assert isinstance(post_app, dict)
    assert post_app["prerelease"] is True
    body = str(post_app["body"])
    assert (
        "https://github.com/owner/repo/releases/download/v1.0.0-rc.1/Meeting-Assistant-Setup.exe"
        in body
    )
    assert "Split runtime packs." in body and "Earlier." not in body
    patch_app = next(
        val
        for repo, method, path, val in github_calls
        if repo == "owner/repo" and method == "PATCH"
    )
    assert patch_app == {"draft": False, "prerelease": True, "make_latest": "false"}
    # RC prereleases do not poll releases/latest/download/latest.json.
    assert state["urlopen_calls"] == []


def test_verify_runtime_catalogs_validates_against_runtime_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")
    version = "1.0.0-rc.1"
    runtime_repo = "owner/repo-runtimes"
    runtimes_dir = tmp_path / "artifacts" / "runtimes"
    families = (
        "whisper",
        "sherpa",
        "phonon",
        "tinyasr",
        "cohere",
        "pyannote",
        "embeddings",
        "azure-speech",
    )
    for family in families:
        folder = runtimes_dir / f"{family}-{version}-windows-x86_64"
        folder.mkdir(parents=True)
        archive = folder / f"{folder.name}.zip"
        archive.write_bytes(f"payload-{family}".encode())
        part_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        descriptor: dict[str, object] = {
            "schema_version": 1,
            "id": f"runtime-{family}-windows-x86_64",
            "role": "runtime",
            "revision": version,
            "files": [
                {
                    "path": archive.name,
                    "url": f"https://github.com/{runtime_repo}/releases/download/v{version}/{archive.name}",
                    "bytes": archive.stat().st_size,
                    "sha256": part_sha,
                }
            ],
            "runtime_manifest": {
                "family": family,
                "platform": "windows-x86_64",
                "weights_included": False,
            },
            "license_audit": {
                "approved": True,
                "artifact_sha256": part_sha,
                "reviewer": "maintainer",
                "evidence": "checked",
            },
            "blocked_reason": None,
        }
        canonical = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode("utf-8")
        descriptor["signature"] = base64.b64encode(key.sign(canonical)).decode("ascii")
        (folder / f"{folder.name}.catalog.json").write_text(
            json.dumps(descriptor, indent=2) + "\n", encoding="utf-8"
        )

    monkeypatch.setattr(release, "ROOT", tmp_path)
    config = {
        "version": version,
        "publisher": {
            "repository": "owner/repo",
            "runtime_repository": runtime_repo,
        },
        "updates": {"catalog_public_key": pub_b64},
    }
    publish.verify_runtime_catalogs(config)

    # Pointing runtime_repository elsewhere must fail URL verification.
    wrong_config = {
        **config,
        "publisher": {
            "repository": "owner/repo",
            "runtime_repository": "owner/other-runtimes",
        },
    }
    with pytest.raises(RuntimeError, match="Runtime archive metadata mismatch"):
        publish.verify_runtime_catalogs(wrong_config)
