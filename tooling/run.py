"""Cross-platform developer commands; every gate propagates real failures."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts"
ENGINE = ROOT / "engine"
DESKTOP = ROOT / "apps" / "desktop"
PYCONFIG = str(ENGINE / "pyproject.toml")


class GateError(RuntimeError):
    pass


def environment() -> dict[str, str]:
    env = os.environ.copy()
    paths = [
        ENGINE / ".venv" / ("Scripts" if os.name == "nt" else "bin"),
        ROOT / ".tools" / "node" / "node-v24.22.1-win-x64",
        ROOT / ".tools" / "python" / "bin",
        ROOT / ".tools" / "just",
    ]
    if os.name == "nt":
        # Freezers must resolve the system VC runtime before unrelated SDK copies.
        paths.append(Path(os.environ["SYSTEMROOT"]) / "System32")
    env["PATH"] = (
        os.pathsep.join(str(p) for p in paths if p.exists()) + os.pathsep + env.get("PATH", "")
    )
    env["PYTHONPATH"] = str(ENGINE)
    env["UV_PROJECT"] = str(ENGINE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYANNOTE_METRICS_ENABLED"] = "0"
    browser_cache = ROOT / ".tools" / "playwright"
    if browser_cache.exists():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_cache)
    return env


def run_env(
    *args: str, cwd: Path = ROOT, timeout: int = 1800, extra_env: dict[str, str] | None = None
) -> None:
    print("+ " + subprocess.list2cmdline(args), flush=True)
    env = environment()
    if extra_env:
        env.update(extra_env)
    subprocess.run(args, cwd=cwd, env=env, timeout=timeout, check=True)


def executable(name: str) -> str:
    found = shutil.which(name, path=environment()["PATH"])
    if found is None:
        raise GateError(f"Required executable unavailable: {name}")
    return found


def run(*args: str, cwd: Path = ROOT, timeout: int = 1800) -> None:
    run_env(*args, cwd=cwd, timeout=timeout)


def uv(*args: str) -> None:
    run(executable("uv"), *args)


def py(*args: str) -> None:
    uv("run", "--frozen", "python", *args)


def npm(*args: str, extra_env: dict[str, str] | None = None) -> None:
    # Invoke npm-cli.js through node: npm.cmd via cmd.exe breaks on paths containing spaces.
    node = Path(executable("node"))
    cli = node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not cli.is_file():  # POSIX layout: <prefix>/bin/node, <prefix>/lib/node_modules
        cli = node.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    run_env(str(node), str(cli), *args, cwd=DESKTOP, extra_env=extra_env)


def release_config() -> dict:
    return tomllib.loads((ROOT / "release.toml").read_text(encoding="utf-8"))


def bootstrap() -> None:
    if sys.version_info[:2] != (3, 12):
        raise GateError("Python 3.12 is required")
    node_version = subprocess.check_output(
        [executable("node"), "--version"], env=environment(), text=True
    ).strip()
    required_node = "v" + (DESKTOP / ".node-version").read_text().strip()
    if node_version != required_node:
        raise GateError(f"Node mismatch: expected {required_node}, found {node_version}")
    for lock in (ENGINE / "uv.lock", DESKTOP / "package-lock.json", ROOT / "Cargo.lock"):
        if not lock.is_file():
            raise GateError(
                f"Missing committed lockfile: {lock.relative_to(ROOT)}; resolve dependencies explicitly before bootstrap"
            )
    uv("sync", "--frozen")
    npm("ci")
    install_browser()
    run(executable("cargo"), "fetch", "--locked")
    generate()
    py(str(ROOT / "tooling" / "native_prepare.py"), "--download")


def install_browser() -> None:
    """Install Playwright's pinned Chromium browser required by `smoke`."""
    args = ["exec", "--", "playwright", "install", "chromium"]
    if sys.platform.startswith("linux") and os.environ.get("CI"):
        args.insert(4, "--with-deps")
    npm(*args)


def generate() -> None:
    py("-m", "meeting_assistant.contracts", "generate")


def check() -> None:
    py("-m", "meeting_assistant.contracts", "check")
    ruff = ("run", "--frozen", "ruff")
    uv(*ruff, "check", "--config", PYCONFIG, "engine", "tooling", "tests", "workers")
    uv(*ruff, "format", "--config", PYCONFIG, "--check", "engine", "tooling", "tests", "workers")
    uv("run", "--frozen", "pyright", "--project", PYCONFIG)
    npm("run", "check")
    run(executable("cargo"), "fmt", "--all", "--", "--check")
    run(
        executable("cargo"),
        "clippy",
        "--workspace",
        "--all-targets",
        "--locked",
        "--",
        "-D",
        "warnings",
    )


def test() -> None:
    uv("run", "--frozen", "pytest", "-c", PYCONFIG, "--rootdir", str(ROOT), "tests", "-q")
    npm("run", "test")
    run(executable("cargo"), "test", "--workspace", "--locked")


def smoke() -> None:
    py(str(ROOT / "tooling" / "smoke.py"))


def audit() -> None:
    py(str(ROOT / "tooling" / "audit.py"))


def build() -> None:
    py(str(ROOT / "tooling" / "native_prepare.py"))
    generate()
    npm("run", "build")
    # Freeze only the lightweight engine; optional workers have independent locks.
    uv(
        "run",
        "--frozen",
        "pyinstaller",
        "--noconfirm",
        "--clean",
        str(ROOT / "tooling" / "engine.spec"),
    )
    # Tauri's build script requires every bundled resource dir, including dist/notices.
    py(str(ROOT / "tooling" / "release.py"), "dependencies")
    run(
        executable("cargo"),
        "build",
        "--workspace",
        "--release",
        "--locked",
        "--features",
        "tauri/custom-protocol",
    )


def package() -> None:
    build()
    arguments = [
        "exec",
        "--",
        "tauri",
        "build",
        "--bundles",
        "nsis" if os.name == "nt" else "appimage" if sys.platform.startswith("linux") else "dmg",
    ]
    config = release_config()
    publisher = config.get("publisher", {})
    updates = config.get("updates", {})
    thumbprint = os.environ.get("WINDOWS_CERTIFICATE_THUMBPRINT")
    if os.name == "nt" and not thumbprint:
        print(
            "WARNING: WINDOWS_CERTIFICATE_THUMBPRINT is unset; building an UNSIGNED installer "
            "(SmartScreen will warn). Updater payloads are still minisign-signed via TAURI_SIGNING_PRIVATE_KEY. "
            "release-check rejects unsigned artifacts."
        )
    overrides: dict = {
        # Without the private updater key, build a plain developer installer instead of failing.
        "bundle": {
            "createUpdaterArtifacts": bool(
                updates.get("enabled", False) and os.environ.get("TAURI_SIGNING_PRIVATE_KEY")
            )
        },
        "plugins": {"updater": {"pubkey": updates.get("public_key", "")}},
    }
    if publisher.get("bundle_identifier"):
        overrides["identifier"] = publisher["bundle_identifier"]
    if os.name == "nt" and thumbprint:
        overrides["bundle"]["windows"] = {
            "certificateThumbprint": thumbprint,
            "digestAlgorithm": "sha256",
            "timestampUrl": "http://timestamp.digicert.com",
        }
    with tempfile.TemporaryDirectory(prefix="meeting-assistant-packaging-") as directory:
        bundle_config = Path(directory) / "bundle.json"
        bundle_config.write_text(json.dumps(overrides), encoding="utf-8")
        npm(*arguments, "--config", str(bundle_config))
    py(str(ROOT / "tooling" / "release.py"), "inventory")


def release_check(target: str | None = None, *, all_targets: bool = False) -> None:
    args = [str(ROOT / "tooling" / "release.py"), "check"]
    if target:
        args.extend(["--target", target])
    if all_targets:
        args.append("--all-targets")
    py(*args)


def dev_engine() -> None:
    with tempfile.TemporaryDirectory(prefix="meeting-assistant-dev-") as directory:
        py("-m", "meeting_assistant", "serve", "--workspace", directory)


def dev() -> None:
    venv_bin = ENGINE / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python_exe = venv_bin / ("python.exe" if os.name == "nt" else "python")
    if not python_exe.is_file():
        raise GateError(
            f"Engine virtualenv Python missing at {python_exe}; run `just bootstrap` first"
        )
    resources = ROOT / "dist" / "native"
    if not resources.is_dir():
        raise GateError(f"Native resources missing at {resources}; run `just bootstrap` first")
    engine_command = [str(python_exe.resolve()), "-m", "meeting_assistant"]
    npm(
        "exec",
        "--",
        "tauri",
        "dev",
        extra_env={
            "MA_DEV_ENGINE_COMMAND": json.dumps(engine_command),
            "MA_DEV_RESOURCES": str(resources.resolve()),
        },
    )


def fetch_model(model: str) -> None:
    py("-m", "meeting_assistant.application.inference.catalog_cli", "fetch", model)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "bootstrap",
            "generate",
            "check",
            "test",
            "smoke",
            "audit",
            "build",
            "package",
            "release-check",
            "dev",
            "dev-engine",
            "fetch-model",
            "release-local",
        ],
    )
    parser.add_argument(
        "value", nargs="?", help="model ID for fetch-model, version for release-local"
    )
    parser.add_argument("--target", help="Explicit release target for release-check")
    parser.add_argument(
        "--all-targets",
        action="store_true",
        help="Require all configured release targets in release-check",
    )
    args = parser.parse_args()
    ARTIFACTS.mkdir(exist_ok=True)
    started = time.time()
    status = 1
    error = None
    try:
        if args.command == "fetch-model":
            if not args.value:
                raise GateError("fetch-model requires a catalog model ID")
            fetch_model(args.value)
        elif args.command == "release-local":
            sys.modules["run"] = sys.modules[__name__]  # one GateError class for release_local
            import release_local

            release_local.main(args.value)
        elif args.command == "release-check":
            release_check(target=args.target, all_targets=args.all_targets)
        else:
            globals()[args.command.replace("-", "_")]()
        status = 0
    except (GateError, subprocess.SubprocessError, OSError) as exc:
        error = str(exc)
        print(f"GATE FAILED: {error}", file=sys.stderr)
    finally:
        record = {
            "command": args.command,
            "started_at": started,
            "finished_at": time.time(),
            "exit_code": status,
            "error": error,
            "platform": platform.platform(),
            "python": platform.python_version(),
        }
        with (ARTIFACTS / "commands.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
