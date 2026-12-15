"""Inspect actual packaged artifacts; never turn missing signatures into success."""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "artifacts" / "release"
STAGING_MANIFEST = "target-artifacts.json"
REPO_PATTERN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
WINDOWS_INSTALLER_ASSET = "Meeting-Assistant-Setup.exe"
RELEASE_TARGETS = ("windows-x86_64", "darwin-aarch64", "darwin-x86_64", "linux-x86_64")
UPDATER_ALIASES = {
    "windows-x86_64": "windows-x86_64-nsis",
    "darwin-aarch64": "darwin-aarch64-app",
    "darwin-x86_64": "darwin-x86_64-app",
    "linux-x86_64": "linux-x86_64-appimage",
}


def runtime_repository(config: dict) -> str:
    """Return the configured GitHub owner/repo hosting runtime packs."""
    publisher = config.get("publisher", {})
    return str(publisher.get("runtime_repository", ""))


def is_rc_version(version: str) -> bool:
    """Return True for release-candidate versions (e.g. 1.0.0-rc.1)."""
    return bool(re.search(r"-rc\.\d+$", version))


def changelog_section(version: str, *, changelog_path: Path | None = None) -> str | None:
    """Extract the markdown body for `version` from CHANGELOG.md when present."""
    path = changelog_path or (ROOT / "CHANGELOG.md")
    if not path.is_file():
        return None
    lines = path.read_text(encoding="utf-8").splitlines()
    heading_re = re.compile(rf"^##\s+\[?v?{re.escape(version)}\]?(?:\s*[-–—(].*)?$")
    start: int | None = None
    for index, line in enumerate(lines):
        if heading_re.match(line.strip()):
            start = index + 1
            break
    if start is None:
        return None
    collected: list[str] = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        collected.append(line)
    body = "\n".join(collected).strip()
    return body or None


def release_notes(
    version: str,
    repository: str,
    *,
    installer_asset: str = WINDOWS_INSTALLER_ASSET,
    changelog_path: Path | None = None,
) -> str:
    """Build concise, human-readable release notes with a direct Windows download link."""
    download_url = f"https://github.com/{repository}/releases/download/v{version}/{installer_asset}"
    parts = [
        f"**[Download for Windows x64]({download_url})**",
    ]
    if is_rc_version(version):
        parts.append(
            "This release candidate is a manual download. Your beta won't update to it automatically."
        )
    else:
        parts.append(
            "Existing installations update in-app using the signed updater payload. "
            "For new installations, download and run the Windows installer."
        )
    changes = changelog_section(version, changelog_path=changelog_path)
    if changes:
        parts.append(f"## What's Changed\n\n{changes}")
    return "\n\n".join(parts) + "\n"


def canonical_asset_name(name: str, *, target: str | None = None) -> str:
    """Return the canonical GitHub release asset filename.

    Windows NSIS installers use the stable `Meeting-Assistant-Setup.exe` filename
    (and `.sig` locally for verification) so direct download links stay stable.
    GitHub replaces spaces in uploaded asset names with dots. macOS updater
    archives (`.app.tar.gz` and `.app.tar.gz.sig`) do not encode architecture
    when produced by Tauri, so when `target` is supplied for a macOS target we
    embed the target before `.app.tar.gz` to keep arm64 and x86_64 distinct.
    """
    if name == WINDOWS_INSTALLER_ASSET or (
        (target in {None, "windows-x86_64"})
        and (name.endswith("-setup.exe") or (target == "windows-x86_64" and name.endswith(".exe")))
    ):
        return WINDOWS_INSTALLER_ASSET
    if name == f"{WINDOWS_INSTALLER_ASSET}.sig" or (
        (target in {None, "windows-x86_64"})
        and (
            name.endswith("-setup.exe.sig")
            or (target == "windows-x86_64" and name.endswith(".exe.sig"))
        )
    ):
        return f"{WINDOWS_INSTALLER_ASSET}.sig"
    normalized = name.replace(" ", ".")
    if target and target.startswith("darwin-"):
        for suffix in (".app.tar.gz.sig", ".app.tar.gz"):
            if normalized.endswith(suffix):
                stem = normalized[: -len(suffix)]
                if not stem.endswith(f"-{target}"):
                    return f"{stem}-{target}{suffix}"
                return normalized
    return normalized


def is_updater_payload(path: Path) -> bool:
    return path.suffix in {".exe", ".AppImage"} or path.name.endswith(".app.tar.gz")


def infer_target(path: Path) -> str | None:
    if path.suffix == ".exe":
        return "windows-x86_64"
    if path.suffix == ".AppImage":
        return "linux-x86_64"
    if path.name.endswith(".app.tar.gz"):
        if "aarch64" in path.name or "arm64" in path.name:
            return "darwin-aarch64"
        return "darwin-x86_64"
    return None


def host_target() -> str:
    import platform

    system = {"Windows": "windows", "Darwin": "darwin", "Linux": "linux"}.get(platform.system())
    architecture = {
        "AMD64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }.get(platform.machine())
    if system is None or architecture is None:
        raise RuntimeError("Unsupported native host platform")
    return f"{system}-{architecture}"


def load_staged_inventory(bundle_root: Path | None = None) -> list[dict[str, object]]:
    """Load target-aware artifact inventory entries from staged manifests."""
    root = bundle_root or (ROOT / "target/release/bundle")
    if not root.exists():
        return []
    entries: list[dict[str, object]] = []
    for manifest_file in sorted(root.rglob(f"*{STAGING_MANIFEST}")):
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        for item in data.get("artifacts", []):
            asset_path = (manifest_file.parent / str(item["asset_name"])).resolve()
            entries.append({**item, "path": asset_path})
    return entries


def stage(target: str, destination: Path) -> Path:
    """Stage canonicalized artifacts and a target-aware inventory manifest."""
    destination.mkdir(parents=True, exist_ok=True)
    staged_entries: list[dict[str, object]] = []
    seen_names: set[str] = set()
    for payload in packaged_files():
        asset_name = canonical_asset_name(payload.name, target=target)
        if asset_name in seen_names:
            raise RuntimeError(f"Duplicate staged asset name: {asset_name}")
        seen_names.add(asset_name)
        dest_payload = destination / asset_name
        shutil.copyfile(payload, dest_payload)
        entry: dict[str, object] = {
            "target": target,
            "asset_name": asset_name,
            "original_name": payload.name,
            "bytes": dest_payload.stat().st_size,
            "sha256": digest(dest_payload),
            "updater": is_updater_payload(payload),
        }
        signature = payload.with_name(payload.name + ".sig")
        if signature.is_file():
            sig_name = canonical_asset_name(signature.name, target=target)
            if sig_name in seen_names:
                raise RuntimeError(f"Duplicate staged signature name: {sig_name}")
            seen_names.add(sig_name)
            shutil.copyfile(signature, destination / sig_name)
            entry["signature_asset_name"] = sig_name
        staged_entries.append(entry)
    if OUTPUT.exists():
        for inventory_file in sorted(OUTPUT.iterdir()):
            if inventory_file.is_file() and inventory_file.name != "latest.json":
                shutil.copyfile(inventory_file, destination / f"{target}-{inventory_file.name}")
    manifest_path = destination / f"{target}-{STAGING_MANIFEST}"
    manifest_path.write_text(
        json.dumps({"schema_version": 1, "target": target, "artifacts": staged_entries}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    return manifest_path


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def packaged_files() -> list[Path]:
    candidates: list[Path] = []
    for folder in (
        ROOT / "target/release/bundle",
        ROOT / "apps/desktop/src-tauri/target/release/bundle",
    ):
        if folder.exists():
            candidates.extend(
                p
                for p in folder.rglob("*")
                if p.is_file() and p.suffix in {".exe", ".msi", ".dmg", ".AppImage", ".gz"}
            )
    return sorted(set(candidates))


def dependencies() -> None:
    analysis = ROOT / "build" / "engine" / "Analysis-00.toc"
    if not analysis.is_file():
        raise RuntimeError(
            "Build the frozen engine before collecting its actual dependency inventory"
        )
    sources: set[Path] = set()

    def collect(value: object) -> None:
        if isinstance(value, str) and os.path.isabs(value):
            sources.add(Path(value).resolve())
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    collect(ast.literal_eval(analysis.read_text(encoding="utf-8")))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    packages = []
    notices = [
        (ROOT / "LICENSE").read_text(encoding="utf-8"),
    ]
    # Windows keeps it in the install root; macOS/Linux in lib/python3.x.
    python_licenses = [
        *Path(sys.base_prefix).glob("LICENSE*"),
        *Path(sysconfig.get_path("stdlib")).glob("LICENSE*"),
    ]
    if not python_licenses:
        raise RuntimeError("The frozen CPython runtime's license text is missing")
    for path in python_licenses:
        if path.is_file():
            notices.append("\n--- CPython runtime ---\n" + path.read_text(encoding="utf-8"))
    for dist in sorted(
        importlib.metadata.distributions(), key=lambda item: item.metadata.get("Name", "")
    ):
        name = dist.metadata.get("Name", "unknown")
        if not any(Path(dist.locate_file(item)).resolve() in sources for item in dist.files or []):
            continue
        license_value = (
            dist.metadata.get("License-Expression") or dist.metadata.get("License") or "NOASSERTION"
        )
        packages.append(
            {
                "type": "library",
                "name": name,
                "version": dist.version,
                "purl": f"pkg:pypi/{name.lower()}@{dist.version}",
                "licenses": [{"license": {"name": license_value}}],
            }
        )
        for item in dist.files or []:
            if any(
                "license" in part.lower() or part.lower().startswith(("copying", "notice"))
                for part in item.parts
            ):
                source = Path(dist.locate_file(item))
                if source.is_file() and source.stat().st_size < 2_000_000:
                    notices.append(
                        f"\n--- {name} {dist.version}: {item} ---\n"
                        + source.read_text(encoding="utf-8", errors="replace")
                    )
    sbom = {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1, "components": packages}
    (OUTPUT / "python-sbom.cdx.json").write_text(
        json.dumps(sbom, indent=2) + "\n", encoding="utf-8"
    )
    # npm and Cargo inventories retain their own ecosystem dependency/license metadata.
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("npm required for the actual JavaScript SBOM")
    cli = Path(node).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():
        cli = Path(node).parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    command = [node, str(cli), "sbom", "--sbom-format", "cyclonedx", "--omit", "dev"]
    result = subprocess.run(
        command,
        cwd=ROOT / "apps" / "desktop",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    (OUTPUT / "javascript-sbom.cdx.json").write_text(result.stdout, encoding="utf-8")
    cargo = subprocess.run(
        ["cargo", "metadata", "--locked", "--format-version", "1"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    (OUTPUT / "cargo-dependencies.json").write_text(cargo.stdout, encoding="utf-8")
    cargo_packages = json.loads(cargo.stdout)["packages"]
    node_lock = json.loads((ROOT / "apps/desktop/package-lock.json").read_text(encoding="utf-8"))
    notice_roots = [
        (f"Cargo {package['name']} {package['version']}", Path(package["manifest_path"]).parent)
        for package in cargo_packages
    ]
    notice_roots.extend(
        (f"npm {name} {package.get('version', '')}", ROOT / "apps/desktop" / name)
        for name, package in node_lock["packages"].items()
        if "node_modules/" in name and not package.get("dev") and not package.get("link")
    )
    for component, folder in notice_roots:
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(folder)
            if "node_modules" in relative.parts:
                continue
            if any(
                "license" in part.lower()
                or "licence" in part.lower()
                or part.lower().startswith(("copying", "notice", "copyright"))
                for part in relative.parts
            ):
                notices.append(
                    f"\n--- {component}: {relative.as_posix()} ---\n"
                    + path.read_text(encoding="utf-8", errors="replace")
                )
    (OUTPUT / "THIRD_PARTY_NOTICES.txt").write_text("".join(notices), encoding="utf-8")
    bundled = ROOT / "dist" / "notices"
    bundled.mkdir(parents=True, exist_ok=True)
    for name in (
        "python-sbom.cdx.json",
        "javascript-sbom.cdx.json",
        "cargo-dependencies.json",
        "THIRD_PARTY_NOTICES.txt",
    ):
        shutil.copyfile(OUTPUT / name, bundled / name)
    print(f"Collected {len(packages)} frozen Python distributions and production npm/Cargo notices")


def inventory() -> None:
    files = packaged_files()
    if not files:
        raise RuntimeError("No actual installer artifacts found")
    dependencies()
    manifest = [
        {"path": str(path.relative_to(ROOT)), "bytes": path.stat().st_size, "sha256": digest(path)}
        for path in files
    ]
    (OUTPUT / "artifacts.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(
        f"Inventoried {len(files)} actual packaged artifacts; dependency inventories and notices written"
    )


def _updater_entries(target: str | None = None) -> list[tuple[str, str, Path, Path]]:
    """Return (target, canonical_asset_name, payload_path, signature_path) tuples."""
    staged = load_staged_inventory()
    if staged:
        results: list[tuple[str, str, Path, Path]] = []
        for item in staged:
            if not item.get("updater"):
                continue
            item_target = str(item["target"])
            if target and item_target != target:
                continue
            payload = Path(str(item["path"]))
            sig_name = item.get("signature_asset_name")
            sig_path = (
                payload.with_name(str(sig_name))
                if sig_name
                else payload.with_name(payload.name + ".sig")
            )
            results.append((item_target, str(item["asset_name"]), payload, sig_path))
        return results
    results = []
    for path in packaged_files():
        if not is_updater_payload(path):
            continue
        inferred = target or infer_target(path)
        if inferred is None:
            continue
        asset = canonical_asset_name(path.name, target=inferred)
        results.append((inferred, asset, path, path.with_name(path.name + ".sig")))
    return results


def manifest(target: str | None = None) -> None:
    config = tomllib.loads((ROOT / "release.toml").read_text(encoding="utf-8"))
    repository = config.get("publisher", {}).get("repository", "")
    if not re.fullmatch(REPO_PATTERN, repository):
        raise RuntimeError("Set the actual publisher.repository before generating release URLs")
    version = config["version"]
    platforms = {}
    for item_target, asset, _path, signature_file in _updater_entries(target=target):
        if item_target not in UPDATER_ALIASES:
            raise RuntimeError(f"Unsupported updater target: {item_target}")
        if not signature_file.is_file():
            raise RuntimeError(f"Missing actual updater signature: {signature_file}")
        signature = signature_file.read_text(encoding="utf-8").strip()
        decoded = base64.b64decode(signature, validate=True)
        if not decoded.startswith(b"untrusted comment:"):
            raise RuntimeError(f"Invalid Tauri signature encoding: {signature_file}")
        if item_target in platforms:
            raise RuntimeError(
                f"Multiple updater payloads for {item_target}; select one release artifact"
            )
        item = {
            "url": f"https://github.com/{repository}/releases/download/v{version}/{asset}",
            "signature": signature,
        }
        platforms[item_target] = item
        platforms[UPDATER_ALIASES[item_target]] = item
    if not platforms:
        raise RuntimeError("No signed updater artifacts available")
    data = {
        "version": version,
        "notes": release_notes(version, repository),
        "pub_date": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "platforms": platforms,
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    destination = OUTPUT / "latest.json"
    destination.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Generated manifest from {len(platforms) // 2} signed artifacts: {destination}")


def check(target: str | None = None, *, require_all_targets: bool = False) -> None:
    config = tomllib.loads((ROOT / "release.toml").read_text(encoding="utf-8"))
    failures = []
    staged = load_staged_inventory()
    for entry in staged:
        asset_path = Path(str(entry["path"]))
        if not asset_path.is_file():
            failures.append(f"staged artifact missing: {entry['asset_name']}")
        elif digest(asset_path) != entry.get("sha256"):
            failures.append(f"staged artifact digest mismatch: {entry['asset_name']}")
    publisher = config.get("publisher", {})
    repository = publisher.get("repository", "")
    if not re.fullmatch(REPO_PATTERN, repository):
        failures.append("publisher.repository must identify the real public GitHub repository")
    configured_runtime_repo = runtime_repository(config)
    if not re.fullmatch(REPO_PATTERN, configured_runtime_repo):
        failures.append(
            "publisher.runtime_repository must identify the real public GitHub runtime repository"
        )
    elif configured_runtime_repo == repository:
        failures.append("publisher.runtime_repository must be separate from publisher.repository")
    if not publisher.get("bundle_identifier"):
        failures.append("publisher.bundle_identifier is required")
    if not publisher.get("support_url", "").startswith("https://"):
        failures.append("publisher.support_url must be HTTPS")
    updates = config.get("updates", {})
    if not updates.get("public_key") or not updates.get("catalog_public_key"):
        failures.append("real updater and separate catalog public keys are required")
    for key in ("google_client_id", "microsoft_client_id", "github_client_id"):
        if not config.get("oauth", {}).get(key):
            failures.append(f"oauth.{key} is required for real OAuth acceptance")
    files = packaged_files()
    if not files:
        failures.append("no actual installers exist")
    evidence_file = ROOT / "artifacts" / "acceptance.json"
    if not evidence_file.exists():
        failures.append("recorded end-to-end acceptance evidence is missing")
    else:
        evidence = json.loads(evidence_file.read_text(encoding="utf-8"))
        required = [*(f"P{n:02}" for n in range(1, 31)), *(f"G{n:02}" for n in range(1, 7))]
        required += [
            "capture",
            "boundaries",
            "crash_durability",
            "live_speakers",
            "providers",
            "local_inference",
            "recording",
            "retranscription",
            "vocabulary",
            "analysis",
            "knowledge",
            "notes",
            "calendar",
            "github",
            "digests",
            "export_backup_import",
            "ui",
            "security",
            "update",
        ]
        for item in required:
            record = evidence.get(item, {})
            if (
                record.get("status") != "passed"
                or not record.get("command")
                or not record.get("output_sha256")
            ):
                failures.append(f"{item}: actual passing acceptance evidence missing")
                continue
            output_file = (ROOT / str(record.get("output_file", ""))).resolve()
            if (
                not output_file.is_relative_to((ROOT / "artifacts").resolve())
                or not output_file.is_file()
            ):
                failures.append(f"{item}: acceptance output must be an actual artifact file")
            elif digest(output_file) != record["output_sha256"]:
                failures.append(f"{item}: acceptance output hash does not match")
    if failures:
        raise RuntimeError("Release prerequisites/gates unmet:\n- " + "\n- ".join(failures))
    minisign = shutil.which("minisign")
    if minisign is None:
        raise RuntimeError("minisign verifier required; no checksum-only signature substitute")
    public_text = base64.b64decode(updates["public_key"], validate=True).decode("utf-8")
    public_key = next(
        line for line in public_text.splitlines() if not line.startswith("untrusted comment:")
    )
    for path in files:
        updater_payload = path.suffix in {".exe", ".AppImage"} or path.name.endswith(".app.tar.gz")
        if updater_payload:
            signature_path = path.with_name(path.name + ".sig")
            if not signature_path.is_file():
                raise RuntimeError(f"Missing signed updater payload: {path.name}")
            signature = base64.b64decode(signature_path.read_text().strip(), validate=True)
            with tempfile.TemporaryDirectory(prefix="meeting-release-verify-") as folder:
                decoded = Path(folder) / "payload.minisig"
                decoded.write_bytes(signature)
                subprocess.run(
                    [minisign, "-Vm", str(path), "-P", public_key, "-x", str(decoded)], check=True
                )
        if os.name == "nt" and path.suffix in {".exe", ".msi"}:
            signtool = shutil.which("signtool")
            if signtool is None:
                raise RuntimeError("Windows SDK signtool is required to verify publisher identity")
            subprocess.run([signtool, "verify", "/pa", "/all", "/v", str(path)], check=True)
        if sys.platform == "darwin" and path.suffix == ".dmg":
            subprocess.run(
                ["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(path)], check=True
            )
            subprocess.run(
                [
                    "spctl",
                    "--assess",
                    "--type",
                    "open",
                    "--context",
                    "context:primary-signature",
                    str(path),
                ],
                check=True,
            )
            subprocess.run(["xcrun", "stapler", "validate", str(path)], check=True)
    manifest_path = OUTPUT / "latest.json"
    if not manifest_path.exists():
        raise RuntimeError("Generated updater manifest missing; published asset URLs not verified")
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    platforms = manifest_data.get("platforms", {})
    for entry_target, entry in platforms.items():
        if not entry.get("url", "").startswith(
            "https://github.com/" + publisher["repository"] + "/releases/download/"
        ):
            raise RuntimeError(f"Untrusted/missing version-tagged asset URL for {entry_target}")
        if not entry.get("signature"):
            raise RuntimeError(f"Missing signature contents for {entry_target}")
    if require_all_targets:
        required_targets = list(RELEASE_TARGETS)
    elif target:
        required_targets = [target]
    else:
        required_targets = [host_target()]
    missing_targets = [t for t in required_targets if not platforms.get(t)]
    if missing_targets:
        raise RuntimeError(
            "Updater manifest missing required target(s): " + ", ".join(missing_targets)
        )
    print("Actual installer signatures and required acceptance receipts verified")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=["dependencies", "inventory", "manifest", "check", "stage"]
    )
    parser.add_argument("--target", help="Explicit release target (e.g. darwin-aarch64)")
    parser.add_argument(
        "--all-targets",
        action="store_true",
        help="Require every configured release target in latest.json (assembly check)",
    )
    parser.add_argument("--output", type=Path, help="Destination directory for stage")
    args = parser.parse_args()
    try:
        if args.command == "manifest":
            manifest(target=args.target)
        elif args.command == "check":
            check(target=args.target, require_all_targets=args.all_targets)
        elif args.command == "stage":
            if not args.target or not args.output:
                raise RuntimeError("stage requires --target and --output")
            stage(args.target, args.output)
        else:
            globals()[args.command]()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
