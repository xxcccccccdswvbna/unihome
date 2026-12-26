#!/usr/bin/env python3
"""Build a patched unihome.zip from an official upstream release zip (no Rust rebuild).

Uses anchor-based patching on the upstream zip's own Python files, preserving upstream
fixes inside adapter.py / hub.py and all prebuilt Rust native libraries byte-for-byte.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from linp_apply_zip_patch import download_upstream_zip, patch_zip_bytes, sha256


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-tag", default="v1.2.5", help="Upstream tag whose official unihome.zip is the base")
    ap.add_argument("--out", default="dist/unihome.zip")
    ap.add_argument("--base-zip", default="", help="Optional local path to official base unihome.zip")
    args = ap.parse_args()

    if args.base_zip:
        raw_zip = Path(args.base_zip).read_bytes()
    else:
        raw_zip = download_upstream_zip(args.base_tag)

    patched = patch_zip_bytes(raw_zip)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(patched)
    zip_sha = sha256(patched)
    sums = out_path.with_name("SHA256SUMS.txt")
    sums.write_text(f"{zip_sha}  unihome.zip\n", encoding="utf-8")
    print(f"OK: {out_path} ({len(patched)} bytes), sha256={zip_sha}, base={args.base_tag}")


if __name__ == "__main__":
    main()
