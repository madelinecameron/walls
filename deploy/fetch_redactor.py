"""Download the shared redactor for this OS and CPU into a directory and check its SHA-256.

Usage: python fetch_redactor.py <dir>
Standard library only, because the image has no curl."""

import hashlib
import platform
import stat
import sys
import urllib.request
from pathlib import Path

VERSION = "v0.10.0"
URL = f"https://github.com/madelinecameron/workplace-protocols/releases/download/{VERSION}/"
SUMS = {
    "workplace-protocols-linux-amd64": "990a8e99b2f26f3716071622c55f1e26e185a27c71ebc3be5ad3a65b06a38fe6",
    "workplace-protocols-linux-arm64": "51f7b4012ae5012f22b868c9ff803fbc0aca9cc4fd53f6b03db549cda9fec774",
    "workplace-protocols-darwin-amd64": "f0c396d379fbc359b80ec2d3deaf35f0e05a271061bd368c010fff4b1fd6a24f",
    "workplace-protocols-darwin-arm64": "fc380c2fef20b80a3d485718799890546c60ca165d0574356f91bf2da8464374",
}
CPUS = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def fetch(directory: Path, sums: dict[str, str] = SUMS, url: str = URL) -> Path:
    name = f"workplace-protocols-{platform.system().lower()}-{CPUS[platform.machine().lower()]}"
    data = urllib.request.urlopen(url + name, timeout=60).read()
    if hashlib.sha256(data).hexdigest() != sums[name]:
        raise SystemExit(f"{name}: SHA-256 does not match; not installed")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "workplace-protocols"
    target.write_bytes(data)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


if __name__ == "__main__":
    print(fetch(Path(sys.argv[1])))
