"""Inventory license files from the *actual* isolated build environment."""

from __future__ import annotations

import hashlib
import json
import platform
import ssl
import sys
from importlib.metadata import distributions
from pathlib import Path

# Bind supplemental texts to notices_sha256 in the signed build provenance.
SUPPLEMENT_SHA256 = "41eb9668398775fc90adfacdc420173c1cd167286eb71c4f8013fba2fc746bca"


def notice(path: str, raw: bytes) -> dict[str, str]:
    return {
        "path": path,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "text": raw.decode("utf-8", errors="replace"),
    }


def main():
    raw = Path(__file__).with_name("supplemental-notices.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != SUPPLEMENT_SHA256:
        raise ValueError("Review supplemental notices and update their pinned digest")
    supplements = json.loads(raw)

    def extra(name: str, version: str):
        return [
            notice(entry["path"], entry["text"].encode("utf-8"))
            for entry in supplements.get(f"{name}=={version}", [])
        ]

    packages = []
    if sys.platform == "win32":
        # The Windows freezer redistributes the interpreter and its OpenSSL DLLs.
        python_license = Path(sys.base_prefix) / "LICENSE.txt"
        openssl_version = ssl.OPENSSL_VERSION.split()[1]
        packages.extend(
            [
                {
                    "name": "CPython",
                    "version": platform.python_version(),
                    "license_expression": "Python-2.0",
                    "license_metadata": None,
                    "license_files": [notice("LICENSE.txt", python_license.read_bytes())],
                },
                {
                    "name": "OpenSSL",
                    "version": openssl_version,
                    "license_expression": "Apache-2.0",
                    "license_metadata": None,
                    "license_files": extra("OpenSSL", openssl_version),
                },
            ]
        )
    excluded = {arg.removeprefix("--exclude=") for arg in sys.argv[1:]}
    for distribution in sorted(distributions(), key=lambda value: value.metadata.get("Name", "")):
        name = distribution.metadata["Name"]
        if name in excluded:
            continue
        license_files = extra(name, distribution.version)
        for file in distribution.files or []:
            lowered = str(file).lower()
            if lowered.endswith((".py", ".pyc")):
                continue
            if any(part in lowered for part in ("license", "copying", "notice", "copyright")):
                path = Path(distribution.locate_file(file))
                if not path.is_file():
                    continue
                license_files.append(notice(str(file), path.read_bytes()))
        packages.append(
            {
                "name": name,
                "version": distribution.version,
                "license_expression": distribution.metadata.get("License-Expression"),
                "license_metadata": distribution.metadata.get("License"),
                "license_files": license_files,
            }
        )
    native: dict[str, object] = {}
    print(
        json.dumps(
            {
                "schema_version": 1,
                "packages": packages,
                "native": native,
                "audit_status": "inventory-only; artifact-level legal/codec review remains required",
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
