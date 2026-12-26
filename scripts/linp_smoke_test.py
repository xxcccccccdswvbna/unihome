#!/usr/bin/env python3
"""Offline functional smoke test for the patched unihome.zip.

Runs without Home Assistant and without real credentials. Uses a synthetic random
test bindkey and synthetic MiBeacon button frames (0x560c / 0x560d / 0x560e).

Checks:
1. Rust native core loads (so fast ingest path is actually exercised).
2. Each zero-length MiBeacon button frame (0x560c / 0x560d / 0x560e) is emitted by the
   adapter as a virtual button event (native upstream uses (6,1), legacy fork patch used (6,2)).
3. hub._on_event bridges each frame exactly once to its exact MIoT spec event on siid=5:
   click=(5,1012), double-click=(5,1013), long-press=(5,1014).
Works for both official upstream v1.2.6+ (native fix) and legacy anchor-patched bases.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import types
import zipfile
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", default="dist/unihome.zip")
    args = ap.parse_args()
    zpath = Path(args.zip).resolve()
    if not zpath.is_file():
        raise SystemExit(f"zip not found: {zpath}")

    with tempfile.TemporaryDirectory(prefix="linp_smoke_") as td:
        tmp = Path(td)
        with zipfile.ZipFile(zpath) as zf:
            zf.extractall(tmp)
        os_env_native = tmp / "_native"
        import os
        os.environ["UNIHOME_NATIVE_DIR"] = str(os_env_native)
        sys.path.insert(0, str(tmp / "_lib"))

        from unihome.core.native import get_native_core, native_diagnostics
        core = get_native_core()
        print("native core loaded:", type(core).__name__, native_diagnostics())

        import unihome.ble.adapter as ad
        from unihome.ble.mibeacon import build_frame
        from unihome.core import bus as busmod
        from unihome.core.types import Event, TransportKind
        import unihome.core.hub as hubmod

        bk = bytes.fromhex("00112233445566778899aabbccddeeff")
        bk_hex = bk.hex()
        mac = "A4:C1:38:AA:BB:CC"
        did = "blt.3.smoketestlinp01"

        bus = busmod.EventBus()
        published = []
        bus.subscribe(busmod.EVENT, lambda e: published.append(e))
        keys = ad.CachedKeyProvider([
            ad.BleKeyInfo.from_hex(mac, bk_hex, did=did, model="linp.sensor_ht.ks2bb", name="Linptech")
        ])
        adapter = ad.BleAdapter(bus, keys, ad.BleSettings())

        # Seed a frame so device is known and native fast-ingest path becomes active.
        seed = build_frame(
            version=5, product_id=0x520B, frame_cnt=1, mac=mac,
            objects=bytes.fromhex("01480433373341"), bindkey=bk, ext_cnt=1,
        )
        adapter.ingest_mibeacon(seed, -55, fallback_mac=mac, source=TransportKind.BLE, source_node="ci-proxy")
        if not getattr(adapter, "_devs", None):
            raise SystemExit("FAIL: device was not registered by adapter")
        if getattr(adapter, "_fast_ingest_fn", None) is None:
            raise SystemExit("FAIL: native fast_ingest_fn is not active")

        # Bridge verification on Hub._on_event without constructing a full Hub.
        hub = hubmod.Hub.__new__(hubmod.Hub)
        events_spec = {
            1012: types.SimpleNamespace(siid=5, eiid=1012, name="click", arguments=()),
            1013: types.SimpleNamespace(siid=5, eiid=1013, name="double-click", arguments=()),
            1014: types.SimpleNamespace(siid=5, eiid=1014, name="long-press", arguments=()),
        }
        svc = types.SimpleNamespace(name="switch-sensor", events=events_spec)
        spec = types.SimpleNamespace(services={1: svc})
        hub._bridging_events = set()
        hub._dev_specs = {did: spec}
        hub.bus = bus

        expected = [("0c5600", (5, 1012)), ("0d5600", (5, 1013)), ("0e5600", (5, 1014))]
        for idx, (hx, want_pair) in enumerate(expected):
            published.clear()
            frame = build_frame(
                version=5, product_id=0x520B, frame_cnt=20 + idx, mac=mac,
                objects=bytes.fromhex(hx), bindkey=bk, ext_cnt=100 + idx,
            )
            adapter.ingest_mibeacon(
                frame, -45, fallback_mac=mac, source=TransportKind.BLE, source_node="ci-proxy"
            )
            raw_btn = [e for e in published if getattr(e, "siid", None) == 6]
            print(f"frame {hx} adapter emitted virtual button events:",
                  [(e.siid, e.eiid, getattr(e, "args", None)) for e in raw_btn])
            if not raw_btn:
                raise SystemExit(f"FAIL: adapter did not emit any button event for frame {hx}")

            published.clear()
            for ev in raw_btn:
                hub._on_event(ev)
            bridge_pairs = [
                (e.siid, e.eiid) for e in published if getattr(e, "siid", None) == 5
            ]
            print(f"frame {hx} hub bridged (siid, eiid):", bridge_pairs)
            if bridge_pairs != [want_pair]:
                raise SystemExit(
                    f"FAIL: frame {hx} expected exactly one bridge to {want_pair}, got {bridge_pairs}"
                )

        print("SMOKE TEST PASSED: native fast path + zero-len recovery + hub bridge all verified.")


if __name__ == "__main__":
    main()
