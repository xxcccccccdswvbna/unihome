#!/usr/bin/env python3
"""Build a patched unihome.zip from an official upstream release zip (no Rust rebuild needed).

Only the two Linptech button-fix files under fork_patch/_lib/unihome/ are replaced.
Official prebuilt Rust native libraries and all other files are preserved byte-for-byte.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import io
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH_DIR = ROOT / "fork_patch"
TARGETS = {
    "_lib/unihome/ble/adapter.py": "3c46c584328652f9686dcc40c3ddfa576e0bac7919e6619fd1a40655dc6f8226",
    "_lib/unihome/core/hub.py": "5a360ed3d5a852d87d5d5187f3bc755973652bc523d9565f5a75c6e8fb768e50",
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-tag", default="v1.2.5", help="Upstream tag whose official unihome.zip is the base")
    ap.add_argument("--out", default="dist/unihome.zip")
    ap.add_argument("--base-zip", default="", help="Optional local path to official base unihome.zip")
    args = ap.parse_args()

    if args.base_zip:
        raw_zip = Path(args.base_zip).read_bytes()
    else:
        url = f"https://github.com/elvin-li/unihome/releases/download/{args.base_tag}/unihome.zip"
        print(f"Downloading base zip: {url}")
        raw_zip = urllib.request.urlopen(url, timeout=180).read()

    replacements: dict[str, bytes] = {}
    for member, expected in TARGETS.items():
        patched = (PATCH_DIR / member).read_bytes()
        ast.parse(patched.decode("utf-8"), filename=member)
        replacements[member] = patched

    src = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    names = src.namelist()
    for member, expected in TARGETS.items():
        if member not in names:
            raise SystemExit(f"Base zip missing {member}")
        actual = sha256(src.read(member))
        if actual != expected:
            raise SystemExit(
                f"Base member {member} sha256 mismatch: {actual} != {expected}. "
                "Update TARGETS hashes only after verifying the new upstream base."
            )

    import copy
    orig_hashes = {n: sha256(src.read(n)) for n in names}
    infos = [copy.copy(i) for i in src.infolist()]
    datas = [replacements.get(n, src.read(n)) for n in names]
    src.close()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w") as dst:
        for info, data in zip(infos, datas):
            dst.writestr(info, data)

    check = zipfile.ZipFile(out_path, "r")
    assert check.namelist() == names, "zip entry list changed"
    changed = [n for n in names if sha256(check.read(n)) != orig_hashes[n]]
    assert sorted(changed) == sorted(TARGETS), f"unexpected changed entries: {changed}"
    check.close()

    zip_sha = sha256(out_path.read_bytes())
    sums = out_path.with_name("SHA256SUMS.txt")
    sums.write_text(f"{zip_sha}  unihome.zip\n", encoding="utf-8")
    print(f"OK: {out_path} ({out_path.stat().st_size} bytes), sha256={zip_sha}, changed={changed}")


if __name__ == "__main__":
    sys.exit(main())
