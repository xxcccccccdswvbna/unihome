#!/usr/bin/env python3
"""Apply the Linptech MiBeacon button fix onto an official upstream unihome.zip.

Upstream absorbed the zero-length button fix natively (Issue #140) starting from
the official v1.2.6 release (internally developed on the v1.2.9 commit line).
When the base zip already includes that native fix, this script passes the
official zip through completely unchanged (0 entries modified).

For older bases without the native fix, small exact-anchor edits are applied to
the upstream zip's own compressed adapter.py / hub.py. Only those two target
members may change; every native library and other file stays byte-identical.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import io
import urllib.request
import zipfile
from pathlib import Path

ADAPTER = "_lib/unihome/ble/adapter.py"
HUB = "_lib/unihome/core/hub.py"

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


def has_native_button_fix(zf: zipfile.ZipFile) -> bool:
    """True when upstream already includes the Issue #140 native button fix."""
    try:
        ad = zf.read(ADAPTER).decode("utf-8")
        hub = zf.read(HUB).decode("utf-8")
        mib = zf.read("_lib/unihome/ble/mibeacon.py").decode("utf-8")
    except KeyError:
        return False
    compact_ad = "".join(ad.split())
    return (
        "parse_objects(plain,stop_on_zero_len=False)" in compact_ad
        and "_BLE_BUTTON_VIRTUAL_EIIDS" in hub
        and "0x560c" in mib.lower()
    )


def patch_zip_bytes(raw_zip: bytes) -> bytes:
    expected_targets = sorted(ANCHOR_TARGETS)
    src = zipfile.ZipFile(io.BytesIO(raw_zip), "r")
    try:
        if has_native_button_fix(src):
            print(
                "Upstream base already includes native zero-length button fix (Issue #140); "
                "passing official unihome.zip through unchanged (0 files modified)."
            )
            return raw_zip
        names = src.namelist()
        for member in expected_targets:
            if member not in names:
                raise PatchError(f"Base zip is missing required member {member}")
        orig_hashes = {n: sha256(src.read(n)) for n in names}
        infos = [copy.copy(i) for i in src.infolist()]
        datas = []
        for n in names:
            if n in ANCHOR_TARGETS:
                patched = apply_patch_text(n, src.read(n).decode("utf-8")).encode("utf-8")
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
