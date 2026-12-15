"""Prepare, but never submit, WinGet manifests for this project's Windows installer."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from pathlib import Path

from release import ROOT, WINDOWS_INSTALLER_ASSET, digest

SCHEMA = "1.12.0"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", required=True, type=Path)
    parser.add_argument("--allow-prerelease", action="store_true", help="Local validation only")
    args = parser.parse_args()
    config = tomllib.loads((ROOT / "release.toml").read_text(encoding="utf-8"))
    tauri = json.loads(
        (ROOT / "apps/desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8")
    )
    version = config["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) and not args.allow_prerelease:
        parser.error("WinGet targets stable releases. Use --allow-prerelease to validate locally.")
    if (
        tauri["version"] != version
        or tauri["bundle"]["windows"]["nsis"]["installMode"] != "currentUser"
    ):
        parser.error("Expected a matching, per-user Tauri NSIS build")
    installer = args.installer
    product = config["product_name"]
    if installer.name not in {WINDOWS_INSTALLER_ASSET, f"{product}_{version}_x64-setup.exe"}:
        parser.error(f"Expected {WINDOWS_INSTALLER_ASSET} or the {version} x64 Setup executable")
    publisher = config["publisher"]
    owner, repo = publisher["repository"].split("/")
    url = f"https://github.com/{owner}/{repo}"
    package = f"{owner}.MeetingAssistant"
    target = (
        ROOT
        / "artifacts/winget/manifests"
        / owner[0].lower()
        / owner
        / "MeetingAssistant"
        / version
    )
    target.mkdir(parents=True, exist_ok=True)

    def write(suffix: str, kind: str, fields: str) -> None:
        schema = f"https://aka.ms/winget-manifest.{kind}.{SCHEMA}.schema.json"
        (target / f"{package}{suffix}.yaml").write_text(
            f"# yaml-language-server: $schema={schema}\n\n"
            f"PackageIdentifier: {package}\nPackageVersion: {version}\n"
            f"{fields.strip()}\nManifestType: {kind}\nManifestVersion: {SCHEMA}\n",
            encoding="utf-8",
            newline="\n",
        )

    write("", "version", "DefaultLocale: en-US")
    write(
        ".locale.en-US",
        "defaultLocale",
        f"""
PackageLocale: en-US
Publisher: {owner}
PublisherUrl: https://github.com/{owner}
PublisherSupportUrl: {publisher["support_url"]}
PrivacyUrl: {url}/blob/v{version}/docs/privacy.md
PackageName: {product}
PackageUrl: https://{owner}.github.io/{repo}/
License: MIT
LicenseUrl: {url}/blob/v{version}/LICENSE
ShortDescription: Transcribe calls locally on your PC and take notes alongside the conversation.
Moniker: meeting-assistant
Tags:
  - meetings
  - notes
  - speech-to-text
  - transcription
  - whisper
ReleaseNotesUrl: {url}/releases/tag/v{version}
""",
    )
    # Tauri NSIS uses the identifier's second component when bundle.publisher is unset.
    manufacturer = tauri["bundle"].get("publisher") or publisher["bundle_identifier"].split(".")[1]
    write(
        ".installer",
        "installer",
        f"""
Platform:
  - Windows.Desktop
MinimumOSVersion: 10.0.22000.0
InstallerType: nullsoft
Scope: user
InstallModes:
  - interactive
  - silent
  - silentWithProgress
InstallerSwitches:
  Silent: /S
  SilentWithProgress: /P
  InstallLocation: /D=<INSTALLPATH>
UpgradeBehavior: install
Installers:
  - Architecture: x64
    InstallerUrl: {url}/releases/download/v{version}/{WINDOWS_INSTALLER_ASSET}
    InstallerSha256: {digest(installer).upper()}
    AppsAndFeaturesEntries:
      - DisplayName: {product}
        DisplayVersion: {version}
        Publisher: {manufacturer}
""",
    )
    print(f'winget validate --manifest "{target}"')


if __name__ == "__main__":
    main()
