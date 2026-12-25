#!/usr/bin/env python3
"""Fetch and verify the official Stockfish 19 SFNNv16 network file.

Only ``nn-1a298aa575a0.nnue`` is supported by this build. The file is
distributed separately from the source tree because it is ~94 MB and GPL-3
licensed. Download is streamed into a temporary file, checked against the
pinned size and SHA-256, and only then moved into place.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "nn-1a298aa575a0.nnue"
EXPECTED_SIZE = 98_511_183
EXPECTED_SHA256 = "1A298AA575A085434D29027978DC36867FE9C5BCEA9376654B7A8EBA1E52DFC2"
URLS = (
    "https://tests.stockfishchess.org/api/nn/nn-1a298aa575a0.nnue",
    "https://data.stockfishchess.org/nn/nn-1a298aa575a0.nnue",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def verify(path: Path) -> bool:
    return path.is_file() and path.stat().st_size == EXPECTED_SIZE and sha256(path) == EXPECTED_SHA256


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Hypersion-network-fetch/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as out:
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            out.write(block)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / NAME)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    destination = args.output.resolve()
    if verify(destination):
        print(f"OK: {destination} ({EXPECTED_SIZE} bytes, SHA-256 {EXPECTED_SHA256})")
        return 0
    if destination.exists() and not args.force:
        print(f"ERROR: {destination} exists but does not match the expected network "
              f"(use --force to replace)", file=sys.stderr)
        return 1
    destination.parent.mkdir(parents=True, exist_ok=True)

    last_error: Exception | None = None
    for url in URLS:
        print(f"Downloading {url} ...", flush=True)
        fd, temp_name = tempfile.mkstemp(prefix="hypersion_net_", suffix=".tmp", dir=destination.parent)
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            download(url, temp_path)
            if not verify(temp_path):
                actual_sha = sha256(temp_path)
                actual_size = temp_path.stat().st_size
                raise RuntimeError(
                    f"checksum/size mismatch (size={actual_size}, SHA-256={actual_sha})"
                )
            temp_path.replace(destination)
            print(f"OK: {destination} ({EXPECTED_SIZE} bytes, SHA-256 {EXPECTED_SHA256})")
            return 0
        except Exception as error:  # noqa: BLE001 - try the next mirror
            last_error = error
            print(f"WARNING: {url} failed: {error}", file=sys.stderr)
        finally:
            if temp_path.exists():
                temp_path.unlink()
    print(f"ERROR: could not fetch {NAME}: {last_error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
