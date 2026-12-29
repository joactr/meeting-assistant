"""Assemble verified GitHub draft assets; publication requires an explicit flag.

Never invoked by local build/package. Requires a protected release token and real
publisher configuration. Drafts are intentionally retained after a failure.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import release


class GitHub:
    def __init__(self, repository: str, token: str) -> None:
        self.repository = repository
        self.token = token

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "application/json",
    ) -> bytes:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {
            "api.github.com",
            "uploads.github.com",
        }:
            raise RuntimeError("Refusing to send release credentials to an untrusted host")
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": content_type,
                "User-Agent": "meeting-assistant-release",
            },
        )

        # Requests with credentials must not follow redirects to asset/CDN hosts.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            return response.read()

    def json(self, path: str, *, method: str = "GET", value: dict | None = None) -> dict:
        body = None if value is None else json.dumps(value).encode()
        return json.loads(
            self.request(
                f"https://api.github.com/repos/{self.repository}/{path}", method=method, body=body
            )
        )

    def upload(self, release_id: int, path: Path, *, asset_name: str | None = None) -> dict:
        size = path.stat().st_size
        expected_digest = "sha256:" + release.digest(path)
        upload_name = asset_name or release.canonical_asset_name(path.name)
        endpoint = f"/repos/{self.repository}/releases/{release_id}/assets?name={urllib.parse.quote(upload_name, safe='')}"
        # GitHub can take minutes to acknowledge a ~1.9 GB part after the last byte.
        connection = http.client.HTTPSConnection("uploads.github.com", timeout=1800)
        try:
            connection.putrequest("POST", endpoint)
            for key, value in {
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
                "User-Agent": "meeting-assistant-release",
            }.items():
                connection.putheader(key, value)
            connection.endheaders()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    connection.send(chunk)
            response = connection.getresponse()
            if response.status != 201:
                raise RuntimeError(f"GitHub upload returned HTTP {response.status}; draft retained")
            asset = json.loads(response.read(1024 * 1024))
        finally:
            connection.close()
        if asset.get("digest") != expected_digest or asset.get("size") != size:
            raise RuntimeError(f"Stored GitHub asset failed digest/size check: {upload_name}")
        self.verify_download(asset["id"], size, expected_digest)
        return {"id": asset["id"], "sha256": expected_digest, "bytes": size}

    def verify_download(self, asset_id: int, size: int, expected_digest: str) -> None:
        # API asset downloads may redirect to GitHub's CDN. Never forward tokens.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        url = f"https://api.github.com/repos/{self.repository}/releases/assets/{asset_id}"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/octet-stream",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "meeting-assistant-release",
            },
        )
        try:
            response = urllib.request.build_opener(NoRedirect()).open(request, timeout=120)
        except urllib.error.HTTPError as error:
            if error.code != 302:
                raise
            location = error.headers.get("Location", "")
            parsed = urllib.parse.urlsplit(location)
            error.close()
            if parsed.scheme != "https" or parsed.hostname not in {
                "release-assets.githubusercontent.com",
                "objects.githubusercontent.com",
            }:
                raise RuntimeError("Unexpected GitHub asset download redirect") from None
            response = urllib.request.build_opener(NoRedirect()).open(location, timeout=120)
        actual_digest = hashlib.sha256()
        received = 0
        with response:
            while chunk := response.read(1024 * 1024):
                received += len(chunk)
                if received > size:
                    raise RuntimeError("Downloaded asset exceeds expected size")
                actual_digest.update(chunk)
        if received != size or "sha256:" + actual_digest.hexdigest() != expected_digest:
            raise RuntimeError("Downloaded release asset failed byte-for-byte verification")


def verify_runtime_catalogs(config: dict) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    repository = release.runtime_repository(config)
    if not re.fullmatch(release.REPO_PATTERN, repository):
        raise RuntimeError("Real public runtime repository required")
    version = config["version"]
    key = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(config["updates"]["catalog_public_key"], validate=True)
    )
    catalogs = list((release.ROOT / "artifacts" / "runtimes").rglob("*catalog.json"))
    windows_families = set()
    for path in catalogs:
        descriptor = json.loads(path.read_text(encoding="utf-8"))
        if (
            descriptor.get("role") != "runtime"
            or descriptor.get("revision") != version
            or descriptor.get("blocked_reason")
        ):
            raise RuntimeError(f"Runtime descriptor is not release-ready: {path.name}")
        canonical = json.dumps(
            {name: value for name, value in descriptor.items() if name != "signature"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        try:
            key.verify(base64.b64decode(descriptor["signature"], validate=True), canonical)
        except (InvalidSignature, TypeError, KeyError) as error:
            raise RuntimeError(f"Runtime catalog signature failed: {path.name}") from error
        files = descriptor.get("files", [])
        if not files:
            raise RuntimeError("Runtime catalog must identify its actual archive")
        combined = hashlib.sha256()
        for file in files:
            if Path(file["path"]).name != file["path"]:
                raise RuntimeError("Runtime archive name escapes its catalog directory")
            archive = path.parent / file["path"]
            expected_url = (
                f"https://github.com/{repository}/releases/download/v{version}/{archive.name}"
            )
            part_digest = release.digest(archive)
            if (
                file.get("url") != expected_url
                or file.get("bytes") != archive.stat().st_size
                or file.get("sha256") != part_digest
            ):
                raise RuntimeError(f"Runtime archive metadata mismatch: {archive.name}")
            with archive.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    combined.update(chunk)
        actual_digest = combined.hexdigest()
        audit = descriptor.get("license_audit") or {}
        if (
            audit.get("approved") is not True
            or audit.get("artifact_sha256") != actual_digest
            or not audit.get("reviewer")
            or not audit.get("evidence")
        ):
            raise RuntimeError(f"Runtime artifact redistribution review missing: {archive.name}")
        manifest = descriptor.get("runtime_manifest", {})
        if manifest.get("weights_included") is not False:
            raise RuntimeError("Runtime artifacts must not silently bundle model weights")
        if manifest.get("platform") == "windows-x86_64":
            windows_families.add(manifest.get("family"))
    if windows_families != {
        "whisper",
        "sherpa",
        "phonon",
        "tinyasr",
        "cohere",
        "pyannote",
        "embeddings",
        "azure-speech",
    }:
        raise RuntimeError("All eight reviewed, signed Windows CPU runtime packages are required")


def collect_runtime_assets() -> dict[str, Path]:
    """Build canonical asset_name -> local Path mapping for runtime pack artifacts."""
    by_name: dict[str, Path] = {}
    runtimes = release.ROOT / "artifacts" / "runtimes"
    if not runtimes.exists():
        return by_name
    for path in sorted(runtimes.rglob("*")):
        if path.is_file() and (path.suffix == ".zip" or path.name.endswith("catalog.json")):
            name = release.canonical_asset_name(path.name)
            if name in by_name:
                raise RuntimeError(f"Duplicate runtime release asset name: {name}")
            by_name[name] = path
    return by_name


def collect_release_assets(*, write_checksums: bool = False) -> dict[str, Path]:
    """Build canonical asset_name -> local Path mapping for app release artifacts.

    Runtime packs are published separately to `publisher.runtime_repository`.
    Windows app releases publish only the installer, `latest.json`, and
    `SHA256SUMS.txt` (no extra `.sig` or `THIRD_PARTY_NOTICES.txt` attachments;
    signatures remain embedded in `latest.json` and notices remain bundled).
    Other platform installers are retained.
    """
    by_name: dict[str, Path] = {}

    def add(name: str, path: Path) -> None:
        if name in by_name:
            raise RuntimeError(f"Duplicate release asset name: {name}")
        by_name[name] = path

    staged = release.load_staged_inventory()
    if staged:
        for item in staged:
            asset_name = str(item["asset_name"])
            payload = Path(str(item["path"]))
            add(asset_name, payload)
    else:
        for payload in release.packaged_files():
            target = release.infer_target(payload)
            add(release.canonical_asset_name(payload.name, target=target), payload)

    latest_manifest = release.OUTPUT / "latest.json"
    if latest_manifest.is_file():
        add("latest.json", latest_manifest)

    checksums_path = release.OUTPUT / "SHA256SUMS.txt"
    if write_checksums:
        release.OUTPUT.mkdir(parents=True, exist_ok=True)
        lines = [f"{release.digest(path)}  {name}\n" for name, path in sorted(by_name.items())]
        checksums_path.write_text("".join(lines), encoding="utf-8")
    if checksums_path.is_file():
        add("SHA256SUMS.txt", checksums_path)
    return by_name


def assemble_release(
    *,
    github: GitHub,
    name: str,
    notes: str,
    version: str,
    assets: dict[str, Path],
    publish: bool,
) -> dict[str, object]:
    tag = f"v{version}"
    if not assets:
        return {
            "repository": github.repository,
            "tag": tag,
            "assets": {},
            "published": False,
            "skipped": True,
        }
    prerelease = release.is_rc_version(version)
    draft = github.json(
        "releases",
        method="POST",
        value={
            "tag_name": tag,
            "name": f"{name} {version}",
            "body": notes,
            "draft": True,
            "prerelease": prerelease,
        },
    )
    release_id = draft["id"]
    uploaded = {}
    for name, path in assets.items():
        print(f"Uploading {name} to {github.repository}", flush=True)
        uploaded[name] = github.upload(release_id, path, asset_name=name)
    record: dict[str, object] = {
        "repository": github.repository,
        "prerelease": prerelease,
        "release_id": release_id,
        "tag": tag,
        "assets": uploaded,
        "published": False,
        "skipped": False,
    }
    if publish:
        result = github.json(
            f"releases/{release_id}",
            method="PATCH",
            value={
                "draft": False,
                "prerelease": prerelease,
                "make_latest": "false" if prerelease else "true",
            },
        )
        if result.get("draft") is not False:
            raise RuntimeError(f"GitHub did not confirm publication in {github.repository}")
        record["published"] = True
    return record


def require_new_release(github: GitHub, tag: str) -> None:
    page = 1
    while True:
        releases = json.loads(
            github.request(
                f"https://api.github.com/repos/{github.repository}/releases?per_page=100&page={page}"
            )
        )
        if any(item["tag_name"] == tag for item in releases):
            raise RuntimeError(
                f"Release {tag} already exists in {github.repository}; no asset replacement permitted"
            )
        if len(releases) < 100:
            return
        page += 1


def distribute(
    github: GitHub,
    runtimes: GitHub,
    version: str,
    app_assets: dict[str, Path],
    runtime_assets: dict[str, Path],
    *,
    publish: bool,
) -> None:
    tag = f"v{version}"
    require_new_release(github, tag)
    if runtime_assets:
        require_new_release(runtimes, tag)
    packs = assemble_release(
        github=runtimes,
        name="Meeting Assistant Runtimes",
        notes=f"Signed runtime packs for Meeting Assistant {version}. Install them through the app.",
        version=version,
        assets=runtime_assets,
        publish=publish,
    )
    record = assemble_release(
        github=github,
        name="Meeting Assistant",
        notes=release.release_notes(version, github.repository),
        version=version,
        assets=app_assets,
        publish=publish,
    )
    record["runtime_release"] = packs
    (release.OUTPUT / "github-assembly.json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"{'Published' if publish else 'Assembled draft'} {tag}; "
        f"{len(app_assets)} app and {len(runtime_assets)} runtime downloads verified"
    )


def assemble(*, publish: bool) -> None:
    release.check(require_all_targets=True)
    config = tomllib.loads((release.ROOT / "release.toml").read_text(encoding="utf-8"))
    verify_runtime_catalogs(config)
    repository = config["publisher"]["repository"]
    if not re.fullmatch(release.REPO_PATTERN, repository):
        raise RuntimeError("Real public repository required")
    runtime_repo = release.runtime_repository(config)
    if not re.fullmatch(release.REPO_PATTERN, runtime_repo):
        raise RuntimeError("Real public runtime repository required")
    if runtime_repo == repository:
        raise RuntimeError(
            "publisher.runtime_repository must be separate from publisher.repository"
        )
    token = os.environ.get("GH_RELEASE_TOKEN")
    if not token:
        raise RuntimeError("GH_RELEASE_TOKEN is required; never pass it on the command line")
    runtime_token = os.environ.get("GH_RUNTIME_RELEASE_TOKEN") or token
    version = config["version"]
    tag = f"v{version}"
    runtime_assets = collect_runtime_assets()
    if runtime_assets and not os.environ.get("GH_RUNTIME_RELEASE_TOKEN"):
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise RuntimeError(
                "GH_RUNTIME_RELEASE_TOKEN is required to publish runtime packs to "
                f"{runtime_repo} from GitHub Actions"
            )
    github = GitHub(repository, token)
    github.json(f"git/ref/tags/{urllib.parse.quote(tag, safe='')}")
    by_name = collect_release_assets(write_checksums=True)
    manifest = json.loads((release.OUTPUT / "latest.json").read_text(encoding="utf-8"))
    for entry in manifest["platforms"].values():
        parsed = urllib.parse.urlsplit(entry["url"])
        expected = f"/{repository}/releases/download/{tag}/"
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or not parsed.path.startswith(expected)
        ):
            raise RuntimeError("Updater manifest has an unexpected version-tagged URL")
        if urllib.parse.unquote(parsed.path[len(expected) :]) not in by_name:
            raise RuntimeError("Updater manifest references a missing local asset")

    distribute(
        github,
        GitHub(runtime_repo, runtime_token),
        version,
        by_name,
        runtime_assets,
        publish=publish,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-network",
        action="store_true",
        help="Explicitly authorize creating a remote GitHub draft",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Explicitly authorize publishing the fully staged draft",
    )
    args = parser.parse_args()
    if not args.allow_network:
        parser.error(
            "Creating a remote draft requires --allow-network; local package never publishes"
        )
    try:
        assemble(publish=args.publish)
    except (OSError, ValueError, RuntimeError) as exc:
        # No request headers or tokens are included in these messages.
        print(f"Release assembly failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
