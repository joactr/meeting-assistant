"""Build a target-native isolated CPU (or optional CUDA) runtime from its frozen worker lock.

Usage: python workers/build.py whisper --accept-runtime-license --output dist/workers
       python workers/build.py whisper-cuda --accept-runtime-license --output dist/workers
Use workers/finalize.py afterward for artifact-bound review and signing. Builds
are unsigned developer artifacts until that separate approval succeeds.
No weights are acquired and nothing is published by this command.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

FAMILIES = {
    "whisper": ["faster_whisper", "ctranslate2"],
    # Optional GPU variant of the same worker protocol/source; CUDA libraries are never in the installer.
    "whisper-cuda": [
        "faster_whisper",
        "ctranslate2",
        "nvidia.cublas",
        "nvidia.cudnn",
        "nvidia.cuda_nvrtc",
    ],
    "sherpa": ["sherpa_onnx"],
    "phonon": ["fermion", "torch"],
    "cohere": ["transformers", "torch", "torchaudio", "kernels"],
    "cohere-cuda": ["transformers", "torch", "torchaudio", "kernels"],
    "pyannote": [
        "pyannote.audio",
        "pyannote.core",
        "pyannote.pipeline",
        "torch",
        "torchaudio",
        "torchcodec",
    ],
    "embeddings": ["onnxruntime", "tokenizers"],
    "azure-speech": ["azure.cognitiveservices.speech"],
    "tinyasr": [],
}
# Native library with no published binaries: built here from an exact upstream commit.
TINYASR = (
    "https://github.com/dkaraush/tinyasr",
    "c2e03f26442ab2e4b9e14c3919a85eede2f86d84",
)
# Distributions present in a worker lock but never used by the worker, which only
# receives decoded PCM. Keeping them out drops GPL x264/x265 (PyAV's FFmpeg) and
# LGPL LAME/mpg123 (soundfile's libsndfile) from the redistributed archives.
UNSHIPPED: dict[str, dict[str, list[str]]] = {
    "whisper": {"av": ["av"]},
    "whisper-cuda": {"av": ["av"]},
    "phonon": {"soundfile": ["soundfile", "_soundfile_data"]},
}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build_tinyasr(root: Path, source: Path) -> tuple[Path, list[dict]]:
    """Compile the pinned commit (it has no dependencies); return the library and its notices."""
    url, commit = TINYASR
    source.mkdir(parents=True)

    def run(*command: str, **kwargs) -> str:
        return subprocess.run(
            command,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            **kwargs,
        ).stdout.strip()

    run("git", "init", "--quiet", cwd=source)
    # Sources and top-level files only: the repository also holds over 1 GB of models.
    run("git", "sparse-checkout", "set", "--no-cone", "/*", "!/*/", "/src/", cwd=source)
    run(
        "git",
        "fetch",
        "--quiet",
        "--depth=1",
        "--filter=blob:none",
        url,
        commit,
        cwd=source,
    )
    run("git", "remote", "add", "origin", url, cwd=source)
    run("git", "config", "remote.origin.promisor", "true", cwd=source)
    run("git", "checkout", "--quiet", "--detach", commit, cwd=source)
    # The build folder may sit inside this repository, whose Cargo workspace is unrelated.
    with (source / "Cargo.toml").open("a", encoding="utf-8") as cargo:
        cargo.write("\n[workspace]\n")
    run(
        *("cargo", "rustc", "--release", "--lib", "--features", "c-api"),
        *("--crate-type", "cdylib", "--manifest-path", str(source / "Cargo.toml")),
        cwd=root,
        env={
            **os.environ,
            "CARGO_TARGET_DIR": str(source / "target"),
            # Keep the builder's home directory out of the binary; no separate VC runtime.
            "CARGO_ENCODED_RUSTFLAGS": "\x1f".join(
                [f"--remap-path-prefix={source}=tinyasr"]
                + (["-Ctarget-feature=+crt-static"] if sys.platform == "win32" else [])
            ),
        },
    )
    name = {"win32": "tinyasr.dll", "darwin": "libtinyasr.dylib"}.get(sys.platform, "libtinyasr.so")
    rust = Path(run("rustc", "--print", "sysroot", cwd=root)) / "share/doc/rust"
    notices = [
        {
            "name": package,
            "version": version,
            "license_expression": expression,
            "license_metadata": None,
            "license_files": [
                {
                    "path": path.name,
                    "sha256": digest(path),
                    "text": path.read_text(encoding="utf-8"),
                }
            ],
        }
        for package, version, expression, path in (
            ("tinyasr", commit, "Apache-2.0", source / "LICENSE"),
            (
                "Rust standard library",
                run("rustc", "--version", cwd=root),
                "MIT OR Apache-2.0",
                rust / "COPYRIGHT-library.html",
            ),
        )
    ]
    return source / "target/release" / name, notices


def split_archive(
    archive: Path,
    output_dir: Path,
    base_name: str,
    *,
    part_limit: int = 1_900_000_000,
    chunk_size: int = 4 * 1024 * 1024,
) -> list[Path]:
    if archive.stat().st_size <= part_limit:
        return [archive]
    parts: list[Path] = []
    with archive.open("rb") as source:
        index = 1
        while True:
            first = source.read(min(chunk_size, part_limit))
            if not first:
                break
            part = output_dir / f"{base_name}.part{index}.zip"
            with part.open("wb") as sink:
                sink.write(first)
                remaining = part_limit - len(first)
                while remaining > 0:
                    data = source.read(min(chunk_size, remaining))
                    if not data:
                        break
                    sink.write(data)
                    remaining -= len(data)
            parts.append(part)
            index += 1
    archive.unlink()
    return parts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("family", choices=FAMILIES)
    parser.add_argument("--accept-runtime-license", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version")
    parser.add_argument(
        "--repository", help="Actual public GitHub owner/repository; defaults to release.toml"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    import tomllib

    release = tomllib.loads((root / "release.toml").read_text(encoding="utf-8"))
    primary = json.loads(
        (root / "engine/catalog/runtimes" / (args.family + ".json")).read_text(encoding="utf-8")
    )
    args.version = args.version or release["version"]
    repository = args.repository or release.get("publisher", {}).get("repository")
    if repository and (
        repository.count("/") != 1
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./-"
            for c in repository
        )
    ):
        parser.error("Repository must be an actual owner/repository identifier")
    family = root / "workers" / args.family
    runtime_family = args.family.removesuffix("-cuda")
    gpu_variant = args.family.endswith("-cuda")
    target = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(platform.system())
    architecture = {
        "AMD64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }.get(platform.machine())
    if target is None or architecture is None:
        parser.error("Unsupported native build platform")
    platform_id = f"{target}-{architecture}"
    if platform_id not in primary["platforms"]:
        parser.error(
            primary.get("unsupported_platforms", {}).get(
                platform_id, "Runtime is not supported on this platform"
            )
        )
    output = args.output.resolve() / f"{args.family}-{args.version}-{platform_id}"
    if output.exists():
        parser.error("Build destination already exists; refusing overwrite")
    output.mkdir(parents=True)
    uv = shutil.which("uv")
    if uv is None:
        parser.error("uv must be provisioned before an explicit developer build")
    environment = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYANNOTE_METRICS_ENABLED": "0",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    if os.name == "nt":
        # PyInstaller otherwise picks stale VC DLLs from unrelated PATH entries.
        environment["PATH"] = (
            str(Path(os.environ["SYSTEMROOT"]) / "System32")
            + os.pathsep
            + environment.get("PATH", "")
        )
    subprocess.run(
        [uv, "sync", "--project", str(family), "--frozen", "--group", "build"],
        check=True,
        cwd=root,
        env=environment,
    )
    worker_python = subprocess.run(
        [
            uv,
            "run",
            "--project",
            str(family),
            "--frozen",
            "--group",
            "build",
            "python",
            "-c",
            "import platform; print(platform.python_version())",
        ],
        check=True,
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    worker_source = root / "workers" / runtime_family / "worker.py"
    # PyInstaller copies deeply nested Torch licenses before we can trim headers.
    # Keep the extended path for collection, hashing and ZIP reads, never for ZIP names.
    dist = output / "package"
    if os.name == "nt" and not str(dist).startswith("\\\\?\\"):
        path = str(dist)
        dist = Path("\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path)
    command = [
        uv,
        "run",
        "--project",
        str(family),
        "--frozen",
        "--group",
        "build",
        "python",
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--name",
        f"meeting-{runtime_family}",
        "--paths",
        str(root / "engine"),
        "--distpath",
        str(dist),
        "--workpath",
        str(output / "build"),
        "--specpath",
        str(output / "spec"),
    ]
    for module in FAMILIES[args.family]:
        command.extend(["--collect-all", module])
    unshipped = UNSHIPPED.get(args.family, {})
    for modules in unshipped.values():
        for module in modules:
            command.extend(["--exclude-module", module])
    native_notices: list[dict] = []
    if args.family == "tinyasr":
        library, native_notices = build_tinyasr(root, output / "native")
        command.extend(["--add-binary", f"{library}{os.pathsep}."])
    command.extend(["--collect-all", "numpy", str(worker_source)])
    subprocess.run(command, check=True, cwd=root, env=environment)
    package = dist / f"meeting-{runtime_family}"
    # C headers are never loaded at runtime; they also create the deepest paths
    # in the tree (Windows MAX_PATH failures on long usernames).
    internal = package / "_internal"
    for headers in (internal / "torch/include", *internal.glob("nvidia/*/include")):
        if headers.is_dir():
            shutil.rmtree(headers)
    if args.family == "whisper":
        # The Windows CTranslate2 wheel also ships cuDNN in CPU environments.
        (internal / "ctranslate2/cudnn64_9.dll").unlink(missing_ok=True)
    for modules in unshipped.values():
        for module in modules:
            if (internal / module).exists():
                raise RuntimeError(f"Excluded module {module} was still frozen")
    if target == "windows":
        # UCRT and API-set DLLs are Windows 10+ OS components, not on the VS 2022
        # REDIST list; PyInstaller copies them from the build host.
        for path in list(package.rglob("*.dll")):
            name = path.name.lower()
            if name.startswith("api-ms-win-") or name == "ucrtbase.dll":
                path.unlink()
    notices = subprocess.run(
        [
            uv,
            "run",
            "--project",
            str(family),
            "--frozen",
            "--group",
            "build",
            "python",
            str(root / "workers/notices.py"),
            *(f"--exclude={name}" for name in unshipped),
        ],
        check=True,
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    inventory = json.loads(notices.stdout)
    notices_text = notices.stdout
    if native_notices:
        inventory["packages"].extend(native_notices)
        notices_text = json.dumps(inventory, ensure_ascii=False) + "\n"
    (package / "third-party-notices.json").write_text(notices_text, encoding="utf-8")
    # Plain-text copy so redistributed terms (e.g. NVIDIA's EULA) are readable without tooling.
    (package / "THIRD_PARTY_NOTICES.txt").write_text(
        "\n\n".join(
            f"=== {entry['name']} {entry['version']}: {entry['path']} ===\n\n{entry['text']}"
            for entry in (
                {**package_notice, **file}
                for package_notice in inventory["packages"]
                for file in package_notice["license_files"]
            )
        ),
        encoding="utf-8",
    )
    executable = package / (
        f"meeting-{runtime_family}.exe" if target == "windows" else f"meeting-{runtime_family}"
    )
    files = [
        {
            "path": path.relative_to(package).as_posix(),
            "bytes": path.stat().st_size,
            "sha256": digest(path),
        }
        for path in sorted(package.rglob("*"))
        if path.is_file()
    ]
    manifest = {
        "schema_version": 1,
        "family": runtime_family,
        "version": args.version,
        "platform": platform_id,
        "protocol_major": 1,
        "executable": executable.name,
        "executable_sha256": digest(executable),
        "files": files,
        "build": {
            "python": worker_python,
            "worker_lock_sha256": digest(family / "uv.lock"),
            "source_sha256": digest(worker_source),
            "protocol_source_sha256": digest(
                root / "engine/meeting_assistant/infrastructure/workers/runtime.py"
            ),
            "builder_sha256": digest(root / "workers/build.py"),
            "notices_sha256": digest(root / "workers/notices.py"),
            "descriptor_sha256": digest(root / "engine/catalog/runtimes" / (args.family + ".json")),
        },
        "weights_included": False,
        "platform_validation": "requires real target smoke"
        if target == "windows"
        else "experimental-untested",
    }
    (package / "runtime-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    archive = output / (output.name + ".zip")
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zipped:
        for path in sorted(package.rglob("*")):
            if path.is_file():
                zipped.write(path, path.relative_to(package).as_posix())
    # GitHub release assets are capped at 2 GiB; split oversized archives
    # into ordered parts. The engine verifies each part's SHA256, then
    # concatenates them back into the archive before extraction.
    archive_parts = split_archive(archive, output, output.name)
    combined = hashlib.sha256()
    for part in archive_parts:
        with part.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                combined.update(chunk)
    archive_sha256 = combined.hexdigest()

    def asset_url(name: str) -> str | None:
        return (
            f"https://github.com/{repository}/releases/download/v{args.version}/{name}"
            if repository
            else None
        )

    blockers = []
    if not asset_url(archive_parts[0].name):
        blockers.append("Actual public GitHub repository is not configured")
    blockers.append(
        "Artifact-level license/codec redistribution review and separate catalog signing are required"
    )
    descriptor = {
        "schema_version": 1,
        "id": f"runtime-{args.family}-{platform_id}",
        "role": "runtime",
        "revision": args.version,
        "source": "target-native frozen-lock source build",
        "files": [
            {
                "path": part.name,
                "url": asset_url(part.name),
                "bytes": part.stat().st_size,
                "sha256": digest(part),
            }
            for part in archive_parts
        ],
        "runtime_manifest": manifest,
        "license": primary["license"],
        "license_audit": None,
        "transformations": [
            "PyInstaller isolated CUDA 12 executable with redistributed NVIDIA cuBLAS/cuDNN/NVRTC; no weights"
            if gpu_variant
            else "PyInstaller isolated CPU executable"
        ],
        "gating": {"required": False},
        "platforms": [platform_id],
        "runtime": {"family": runtime_family, "version_range": ">=1.0.0,<2.0.0"},
        "minimum_resources": {
            "free_disk_bytes": sum(item["bytes"] for item in files) * 3,
            "ram_bytes": None,
        },
        "capability_profile": {"protocol_major": 1, "gpu_variant": gpu_variant},
        "signature": None,
        "blocked_reason": "; ".join(blockers),
    }
    catalog_path = output / (output.name + ".catalog.json")
    catalog_path.write_text(json.dumps(descriptor, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "output": str(output),
                "archive_sha256": archive_sha256,
                "catalog": str(catalog_path),
                "signed": False,
                "release_ready": False,
            }
        )
    )


if __name__ == "__main__":
    main()
