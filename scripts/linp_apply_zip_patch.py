#!/usr/bin/env python3
"""Apply the Linptech MiBeacon button fix onto an official upstream unihome.zip.

Instead of copying two fixed v1.2.5 files over a newer release, this script applies
small exact-anchor edits to the upstream zip's own compressed Python files. That
keeps upstream changes inside adapter.py / hub.py intact and fails closed if an
upstream change removes or alters any anchor.

Only the two target members may change; every native library and other file stays
byte-identical to the official upstream zip.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import io
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADAPTER = "_lib/unihome/ble/adapter.py"
HUB = "_lib/unihome/core/hub.py"

# Clean source files in fork repo -> compiled _lib zip members (via upstream strip_python).
SOURCE_OVERRIDES = {
    "unihome/platforms/midea/__init__.py": "_lib/unihome/platforms/midea/__init__.py",
    "unihome/platforms/midea/protocol.py": "_lib/unihome/platforms/midea/protocol.py",
    "unihome/platforms/midea/security.py": "_lib/unihome/platforms/midea/security.py",
    "unihome/platforms/midea/client.py": "_lib/unihome/platforms/midea/client.py",
    "unihome/platforms/midea/converter.py": "_lib/unihome/platforms/midea/converter.py",
    "unihome/platforms/midea/transport.py": "_lib/unihome/platforms/midea/transport.py",
}

# Official v1.2.5 SHA256 of those six _lib members. If upstream changes them in a newer
# release, we refuse to blind-overwrite upstream Midea changes and fail closed instead.
MIDEA_V125_BASE_HASHES = {
    "_lib/unihome/platforms/midea/__init__.py": "a891a71da4ac7842d2982aa65585181c53841ef05a083def6eb46fdf2ce1ab99",
    "_lib/unihome/platforms/midea/protocol.py": "8d131dd536cb6e9ef5fa7fd5cc3e03c417a691b85db8b7be0e9312b0d24d391e",
    "_lib/unihome/platforms/midea/security.py": "6c5583ce3f78ac62d33d2efaf661a562e7a22de3a0846218429cb2b88e3c087c",
    "_lib/unihome/platforms/midea/client.py": "96c42b36884599cf7dd19a13e688a7bc90037654c447d2e17452291de99d4e57",
    "_lib/unihome/platforms/midea/converter.py": "2c1ff459f19f899810392d90fb1ba010007974411dc4cc6024d85b94b105f7a8",
    "_lib/unihome/platforms/midea/transport.py": "ac0f34349def3a92293465ef74a62e9547febe37ae2acaaf6ca8c331ed1f18f6",
}

# (member, mode, anchor/old, replacement/new, expected_match_count)
PATCH_OPS = [
    (
        ADAPTER,
        "replace",
        "      self._unknown_seen.pop(fast_dev.mac,None)\n"
        "      return self._publish_object_pairs(fast_dev,f_objs,rssi,source,pdid=f_pdid)",
        "      self._unknown_seen.pop(fast_dev.mac,None)\n"
        "      if not f_objs:\n"
        "       _zobjs=self._recover_zero_len_pairs(raw_b,fast_dev)\n"
        "       if _zobjs:\n"
        "        return self._publish_object_pairs(fast_dev,_zobjs,rssi,source,pdid=f_pdid)\n"
        "      return self._publish_object_pairs(fast_dev,f_objs,rssi,source,pdid=f_pdid)",
        1,
    ),
    (
        ADAPTER,
        "replace",
        "parse_objects(plain)",
        "_parse_objects_incl_zero(plain)",
        2,
    ),
    (
        ADAPTER,
        "replace",
        " def _publish_object_pairs(self,dev,pairs,rssi,source,*,pdid=None):",
        " def _recover_zero_len_pairs(self,raw_b,dev):\n"
        "  try:\n"
        "   _fr=parse_frame(raw_b,dev.mac)\n"
        "   if not _fr.has_object:\n"
        "    return []\n"
        "   _pl,_c=decrypt_payload(_fr,dev.key or b\"\")\n"
        "   return [(o.eid,o.data) for o in _parse_objects_incl_zero(_pl)]\n"
        "  except Exception:\n"
        "   return []\n"
        "\n"
        " def _publish_object_pairs(self,dev,pairs,rssi,source,*,pdid=None):",
        1,
    ),
    (
        ADAPTER,
        "append",
        "",
        "from . import protocol_core as _pc_zl\n"
        "\n"
        "def _parse_objects_incl_zero(plain):\n"
        " try:\n"
        "  return [MiBeaconObject(eid,d) for eid,d in _pc_zl.parse_mibeacon_objects(plain,stop_on_zero_len=False)]\n"
        " except Exception:\n"
        "  return []\n",
        1,
    ),
    (
        HUB,
        "replace",
        "  ev_key=(did,_BLE_BUTTON_VIRTUAL_SIID,_BLE_BUTTON_VIRTUAL_EIID)",
        "  ev_key=(did,getattr(ev,\"siid\",None),getattr(ev,\"eiid\",None))",
        1,
    ),
    (
        HUB,
        "replace",
        '    raw_p=a.get("press")or a.get("action")',
        '    raw_p=a.get("press")or a.get("action")or(a.get("value")if a.get("piid")==1 and isinstance(a.get("value"),str)else None)',
        1,
    ),
    (
        HUB,
        "replace",
        "  if ev_siid==_BLE_BUTTON_VIRTUAL_SIID and ev_eiid==_BLE_BUTTON_VIRTUAL_EIID:\n"
        "   self._bridge_ble_button_event(did,ev)\n"
        "   return\n"
        "  if ev_siid!=S400_EVENT_SIID or ev_eiid!=S400_EVENT_EIID:",
        "  if ev_siid==_BLE_BUTTON_VIRTUAL_SIID and ev_eiid==_BLE_BUTTON_VIRTUAL_EIID:\n"
        "   self._bridge_ble_button_event(did,ev)\n"
        "   return\n"
        "  if ev_siid==6 and ev_eiid==2:\n"
        "   self._bridge_ble_button_event(did,ev)\n"
        "  if ev_siid!=S400_EVENT_SIID or ev_eiid!=S400_EVENT_EIID:",
        1,
    ),
]

ANCHOR_TARGETS = sorted({ADAPTER, HUB})


class PatchError(RuntimeError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_patch_text(member: str, text: str) -> str:
    for m, mode, old, new, expected in PATCH_OPS:
        if m != member:
            continue
        if mode == "replace":
            cnt = text.count(old)
            if cnt != expected:
                raise PatchError(
                    f"Anchor mismatch in {member}: expected {expected} occurrence(s) of "
                    f"{old[:90]!r}, found {cnt}. Refusing to build an unverified package."
                )
            text = text.replace(old, new)
        elif mode == "append":
            text = text + new
        else:
            raise PatchError(f"Unknown patch op mode: {mode}")
    ast.parse(text, filename=member)
    return text


def compile_source_overrides(repo_root: Path) -> dict[str, bytes]:
    if str(repo_root / "scripts") not in sys.path:
        sys.path.insert(0, str(repo_root / "scripts"))
    from build_release_zip import strip_python  # noqa: E402

    compiled: dict[str, bytes] = {}
    for src_rel, zip_member in SOURCE_OVERRIDES.items():
        src_path = repo_root / src_rel
        if not src_path.is_file():
            raise PatchError(f"Missing fork source file for override: {src_path}")
        src_text = src_path.read_text(encoding="utf-8")
        ast.parse(src_text, filename=str(src_path))
        stripped = strip_python(src_text, prune_imports=("compile(" not in src_text))
        ast.parse(stripped, filename=zip_member)
        compiled[zip_member] = stripped.encode("utf-8")
    return compiled


def patch_zip_bytes(raw_zip: bytes, repo_root: Path | None = None) -> bytes:
    root_dir = repo_root or ROOT
    midea_overrides = compile_source_overrides(root_dir)
    expected_targets = sorted(set(ANCHOR_TARGETS) | set(midea_overrides))
    src = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    try:
        names = src.namelist()
        for member in expected_targets:
            if member not in names:
                raise PatchError(f"Base zip is missing required member {member}")
        # Guard: refuse to overwrite upstream Midea edits on newer bases without manual merge.
        drifted = [
            m for m, base_h in MIDEA_V125_BASE_HASHES.items()
            if sha256(src.read(m)) != base_h
        ]
        if drifted:
            raise PatchError(
                "Upstream modified Midea platform file(s) relative to v1.2.5 in this base zip: "
                f"{drifted}. Refusing to overwrite upstream Midea changes blindly — merge fork "
                "fan-light driver into the new upstream Midea source first and update MIDEA_V125_BASE_HASHES."
            )
        orig_hashes = {n: sha256(src.read(n)) for n in names}
        infos = [copy.copy(i) for i in src.infolist()]
        datas = []
        for n in names:
            if n in ANCHOR_TARGETS:
                patched = apply_patch_text(n, src.read(n).decode("utf-8")).encode("utf-8")
            elif n in midea_overrides:
                patched = midea_overrides[n]
            else:
                patched = None
            if patched is not None:
                if sha256(patched) == orig_hashes[n]:
                    raise PatchError(f"Patched {n} is identical to upstream (patch not applied?)")
                datas.append(patched)
            else:
                datas.append(src.read(n))
    finally:
        src.close()

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w") as dst:
        for info, data in zip(infos, datas):
            dst.writestr(info, data)
    out_bytes = out_buf.getvalue()

    check = zipfile.ZipFile(io.BytesIO(out_bytes), "r")
    try:
        assert check.namelist() == names, "zip entry list changed"
        changed = sorted(n for n in names if sha256(check.read(n)) != orig_hashes[n])
        if changed != expected_targets:
            raise PatchError(f"Unexpected changed zip entries: {changed}")
    finally:
        check.close()
    return out_bytes


def download_upstream_zip(base_tag: str) -> bytes:
    url = f"https://github.com/elvin-li/unihome/releases/download/{base_tag}/unihome.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "linp-fork-patcher"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-tag", default="v1.2.5")
    ap.add_argument("--base-zip", default="", help="Local official unihome.zip path")
    ap.add_argument("--out", default="dist/unihome.zip")
    args = ap.parse_args()

    if args.base_zip:
        raw = Path(args.base_zip).read_bytes()
    else:
        raw = download_upstream_zip(args.base_tag)
    patched = patch_zip_bytes(raw)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(patched)
    sums = out_path.with_name("SHA256SUMS.txt")
    zip_sha = sha256(patched)
    sums.write_text(f"{zip_sha}  unihome.zip\n", encoding="utf-8")
    print(f"OK: patched {args.base_tag} -> {out_path} ({len(patched)} bytes) sha256={zip_sha}")


if __name__ == "__main__":
    main()
