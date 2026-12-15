"""Build the Shields endpoint for public Windows installer downloads (requires gh)."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    repository = tomllib.loads((ROOT / "release.toml").read_text(encoding="utf-8"))["publisher"][
        "repository"
    ]
    pages = json.loads(
        subprocess.check_output(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"]
        )
    )
    # Historical versioned names and the stable download alias have distinct counters.
    downloads = [
        asset["download_count"]
        for page in pages
        for release in page
        if not release["draft"]
        for asset in release["assets"]
        if asset["name"].lower().endswith("-setup.exe")
    ]
    if not downloads or any(type(count) is not int or count < 0 for count in downloads):
        raise SystemExit("Missing or invalid installer counts; leaving the badge unchanged")
    total = sum(downloads)
    badge = {
        "schemaVersion": 1,
        "label": "installer downloads",
        "message": f"{total:,}",
        "color": "397ba8",
        "cacheSeconds": 3600,
    }
    path = ROOT / "artifacts/downloads.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(badge, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{total} downloads across {len(downloads)} installer assets")


if __name__ == "__main__":
    main()
