# Release verification

`release.toml` owns the SemVer release version and actual publisher identities.
Developer builds must not pretend to be signed official releases. Populate the
real repository, reverse-DNS bundle identity, HTTPS support URL, OAuth public
client registrations, updater public key and separate runtime-catalog key before
attempting official release verification. Never commit private keys or tokens.

Run frozen checks and real runtime smoke before `just build` and `just package`.
`python tooling/run.py smoke` runs the relay against the active Python virtual
environment. Its test executable handles the same Unix supervisor entry point
as the desktop; `cargo test` alone skips this scenario unless `MA_RELAY_E2E_PYTHON`
points to the environment's Python executable.
The lightweight engine is frozen separately from optional inference workers.
Each worker family has its own dependency environment and target artifact.
Packaging inventories actual binaries and dependency/license metadata, not a
hardcoded list of presumed packages.

`release.toml` enables updates with the public Tauri updater key. `just package`
creates updater artifacts (`.sig`) only when `TAURI_SIGNING_PRIVATE_KEY` is set;
without it, it builds a plain developer installer. Without
`WINDOWS_CERTIFICATE_THUMBPRINT` the installer is Authenticode-unsigned (SmartScreen
warns) but update payloads are still minisign-verified by the app. `just release-check`
still rejects an unsigned installer; this mode does not satisfy official release acceptance.

**One-command local release (Windows):** `just release-local VERSION` (or
`python tooling/run.py release-local VERSION`) publishes a release, not a preview.
Use `python tooling/run.py package` for a local build with no publication.
The release command accepts a prepared, untagged version on clean `main` or
bumps the app version. It rebuilds and catalog-signs only runtime packs whose
`worker.py`, `uv.lock`, worker protocol, packaging scripts (`workers/build.py`,
`workers/notices.py`), source descriptor or worker interpreter differ from the
hashes in their signed descriptor. Incomplete historical build metadata requires
a rebuild. It packages the updater-signed installer, writes `latest.json`, commits
changes, tags, pushes and publishes verified assets. `X.Y.Z-rc.N` is published
as a **prerelease**, so it never replaces the public download or updater feed.
The command needs a clean `main`, write access to both repositories (git
credential helper, or `GH_RUNTIME_RELEASE_TOKEN` for the runtime repository),
`catalog-signing-key.pem` plus `updater.key`
in `MEETING_RELEASE_KEYS` (default `~/.meeting-assistant-release`), and externally
authored artifact-bound license review files (`<catalog filename>.review.json`) in
`MEETING_RUNTIME_LICENSE_AUDIT_DIRECTORY` (default `MEETING_RELEASE_KEYS/reviews`)
for any rebuilt runtime packs. Run `just check` and `just test` first; the script does not.
The local publisher sends Git's credential request with LF line endings, even
on Windows, so older Git clients accept the blank line that ends the request.

Before releasing from another PC, match the environment that built the packs, or
the command rebuilds all of them: set `UV_PYTHON` to the `python` version recorded
in the signed descriptors (`runtime_manifest.build`), and check that `git ls-files --eol`
shows no `w/crlf` under `engine/catalog/runtimes` or `workers`.

On Windows the runtime builder uses extended paths to collect and archive deep
license trees, including those in Torch distributions. ZIP entries stay relative.
Rerunning the same release after review reuses matching archives from
`artifacts/release-local/runtimes/`; changed inputs invalidate the matching review.

Windows builds prioritize System32 Visual C runtimes over unrelated SDK DLLs
on PATH. Workers read control frames from a private duplicate of stdin and
point standard input at NUL: on Windows, native libraries that probe stdin while
loading (SciPy's Fortran BLAS in Pyannote) otherwise hang behind the blocked reader.

`python tooling/release.py manifest` derives updater entries from actual signed
payloads. Windows uses NSIS payload plus `.sig`; macOS updater payloads are app
archives rather than DMG installer bytes; Linux uses AppImage. Signature fields
contain complete Tauri signature file contents. URLs are version-tagged assets
under the configured real repository. Windows uses `Meeting-Assistant-Setup.exe`
under the specific tag. The website uses `releases/latest/download/Meeting-Assistant-Setup.exe`
instead. Automatic update checks are on by default. Unless they are turned off
in Settings or privacy mode is on, the
app checks `releases/latest/download/latest.json` shortly after start, daily and
at most hourly on focus, then asks the user before installing. GitHub's "latest"
excludes pre-releases, so release candidates require a manual download. Turning
off automatic checks or enabling privacy mode in Settings stops
all update requests.

`just release-check` rejects missing publisher input, installer signatures,
required real acceptance receipts and manifest entries. It verifies updater
signatures with minisign and Windows publisher signatures with SDK signtool.
This is separate from installed N-to-N+1 update acceptance: create/edit data in
N, safely stop capture, install signed N+1, reopen and verify preserved state.
Tampered payload rejection and shutdown-blocker refusal must be exercised.

Official Windows publisher signing requires an actual certificate/service.
macOS public distribution requires Developer ID signing/notarization credentials;
these are not supplied by a Tauri updater key. macOS/Linux remain experimental
and untested in this project until real target acceptance is recorded.

No local build/package command publishes assets or spends money. Publication must be an
explicitly approved action after all required artifacts, signatures, identities,
licenses and actual acceptance evidence have been reviewed. An empty release
input is a blocker, never permission to fabricate a production value.

## Distribution

`publisher.repository` hosts the app. A Windows-only release has the installer,
`latest.json` (including the updater signature) and `SHA256SUMS.txt`. Third-party
notices ship inside the app. Do not remove any historical release assets:
old clients still use their original URLs. The extra stable name on beta.15 is
a byte-identical copy, not a new build.

`publisher.runtime_repository` hosts ZIP parts and signed catalogs under their
original version tags. New descriptors are signed with that repository's URL.
For older descriptors the app verifies the signature before downloading from
the mirror, verifies each part against the signed digest, and keeps the original
descriptor for activation. Publish the runtime release before the app. The
protected environment needs `GH_RUNTIME_RELEASE_TOKEN` with contents write
access to the runtime repository; the workflow token alone cannot write there.

GitHub Pages serves `main:/docs`. The README badge uses `metrics:downloads.json`,
refreshed by `installer-count.yml` after publication, manually or every six hours.
`python tooling/installer_count.py` uses the GitHub CLI to count public Windows
installer downloads (including both beta.15 URLs), not unique users or installs.

### WinGet

After publishing a stable version, use the **exact published executable** from
that version's tag. With the matching checkout, run:

```powershell
python tooling/winget.py --installer .\Meeting-Assistant-Setup.exe
```

Run the printed `winget validate --manifest` command. The three manifests under
`artifacts/winget/manifests/` pin the versioned URL and SHA-256. Check installation
and upgrade separately before [submitting to winget-pkgs](https://github.com/microsoft/winget-pkgs/blob/master/doc/FirstContribution.md).
`--allow-prerelease` is for local validation only. Never submit the RC under
the stable ID or reuse a local preview's digest after rebuilding or signing.

## Protected release execution

`.github/workflows/release.yml` is manual-only and requires a real protected
`release-approval` environment with required reviewers. It uses trusted native
self-hosted signing runners labeled `meeting-assistant-release`, never fork PR
runners. Provision the documented compiler/SDK/native dependencies, minisign,
Windows certificate-store private key or Apple signing/notarization identity,
and a private separate catalog key file via `MEETING_CATALOG_SIGNING_KEY_FILE`.
`WINDOWS_CERTIFICATE_THUMBPRINT` is passed as a Tauri signing merge config;
updater signing uses its different protected Tauri signing secrets.

Without the thumbprint, `just package` builds an **unsigned developer installer** and prints
a warning. Release verification runs
`signtool verify` on the installer, so an unsigned developer build cannot pass
`just release-check` or be published by the protected workflow.

Supply an existing protected tag matching `release.toml` and the ID of a
successful same-commit acceptance run (produced by `.github/workflows/acceptance.yml`)
containing `acceptance-evidence` (the actual `acceptance.json` plus referenced logs).
`tooling/release_inputs.py` rejects unrelated commits, PR/fork runs, missing
environment protection and unconfigured publisher identities before evidence is
downloaded.

The workflow first builds the eight isolated CPU runtime packages without model
weights on each target, finalizes and signs their catalogs with externally supplied
artifact-bound reviews, embeds those finalized descriptors into `engine/catalog/runtimes`
before freezing each target's engine and native installers, verifies target-specific
signatures and receipt hashes, and stages canonicalized target-aware artifact
inventories for assembly. This workflow has not been run in the current environment:
no signing runners, protected repository/environment or maintainer credentials are
provisioned here.

`tooling/publish.py` refuses network effects without `--allow-network`; creating
a remote draft is itself an explicit external action. It rejects an existing
release rather than replacing assets, uploads with bounded memory, downloads
every stored asset and verifies its bytes against the locally signature-checked
artifact. All assets, including the updater manifest, are present before draft
publication. `--publish` (or the workflow's separately selected publish input)
is additionally required to make the fully staged release public.

The release assembly authorization guard was exercised locally: invoking the
script without `--allow-network` exits 2 before any remote operation. This is
not evidence of a successful draft, public asset download or installed update.

## Runtime artifact approval

`uv run --project engine python workers/build.py FAMILY --repository OWNER/RUNTIME_REPO --accept-runtime-license --output artifacts/runtimes`
builds an unsigned target-native archive and inventories its actual license
files and linked codec libraries. It does not acquire weights or approve
redistribution. Destination directories are never overwritten.

On Windows, the inventory includes the CPython license from the interpreter
installation and version-matched OpenSSL notices. `workers/supplemental-notices.json`
contains upstream texts and source links by exact package version, including
ONNX Runtime 1.28.2 for the Sherpa 2.0.4 Windows wheel. When changing a wheel,
check its actual native binaries and refresh the corresponding notices. Pin
the reviewed JSON file's SHA-256 in `workers/notices.py` so the build provenance
changes too. A new version does not inherit the old package's notices.

The environment inventory also covers build tools. Match it against the ZIP's
`runtime-manifest.json` and inspect bundled libraries separately. Packs exclude
distributions the workers never use (`UNSHIPPED` in `workers/build.py`): PyAV
with its GPL FFmpeg build in Whisper, and soundfile with LGPL libsndfile in
Phonon. Windows packs also drop `ucrtbase.dll` and `api-ms-win-*.dll`, which
Windows 10+ provides. Check Microsoft redistribution rights for the remaining
Visual C++ runtime DLLs and NVIDIA's version-specific list of redistributable
files. A license file alone does not establish these rights.

Review the resulting archive, then supply a separate JSON review containing
`approved: true`, its exact `artifact_sha256`, `reviewer`, and an `evidence`
reference to the actual license/codec assessment. Approval applies to those
bytes, not to a family name or an earlier build. Finalize without rebuilding:

```powershell
uv run --project engine python workers/finalize.py PATH_TO_CATALOG --license-audit PATH_TO_REVIEW --signing-key PATH_TO_PRIVATE_CATALOG_KEY
```

Finalization checks the archive size/hash and requires the separate Ed25519
key to match `release.toml`'s catalog trust root. It never changes the archive.
For protected release assembly, provision `MEETING_RUNTIME_LICENSE_AUDIT_DIRECTORY`
with one `<catalog filename>.review.json` for each built artifact. Reviewers
inspect the native-job artifacts and provision these reviews before approving
the assembly job. `MEETING_CATALOG_SIGNING_KEY_FILE` stays on the trusted runner.
The publisher independently verifies signatures, artifact-bound approval,
actual archive bytes and public URLs before any remote operation; all eight
Windows CPU worker families are required. Inventory alone is not approval.

The rebuilt Windows Whisper CPU executable transcribed synthetic English speech
through the actual inference service and shared-memory PCM protocol using the
checksum-verified small multilingual model. Both expected sentences and word
timestamps were returned, and the worker shut down without stderr errors.
Bounded output and runtime/model identity are recorded in
`artifacts/local-whisper-smoke/output.json`. This does not verify other workers,
real audio capture, or runtime-catalog approval; the artifact remains unsigned
and blocked from official publication.
