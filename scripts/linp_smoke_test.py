#!/usr/bin/env python3
"""Offline functional smoke test for the patched unihome.zip.

Runs without Home Assistant and without real credentials. Uses a synthetic random
test bindkey and synthetic MiBeacon button frames (0x560c / 0x560d / 0x560e).

Checks:
1. Rust native core loads (so fast ingest path is actually exercised).
2. Fast path returns empty objects for button frames, and our zero-length recovery
   re-decrypts and publishes (6, 2) values: single / double / hold.
3. hub._on_event bridges (6, 2) into click / double-click / long-press virtual events
   on spec target events (siid=5, eiid=1012/1013/1014).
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

        published.clear()
        expected = [("0c5600", "single"), ("0d5600", "double"), ("0e5600", "hold")]
        for idx, (hx, _want) in enumerate(expected):
            frame = build_frame(
                version=5, product_id=0x520B, frame_cnt=20 + idx, mac=mac,
                objects=bytes.fromhex(hx), bindkey=bk, ext_cnt=100 + idx,
            )
            adapter.ingest_mibeacon(
                frame, -45, fallback_mac=mac, source=TransportKind.BLE, source_node="ci-proxy"
            )

        btn_vals = [
            a.get("value")
            for e in published
            if getattr(e, "siid", None) == 6 and getattr(e, "eiid", None) == 2
            for a in (getattr(e, "args", None) or [])
            if isinstance(a, dict) and a.get("piid") == 1
        ]
        print("adapter (6,2) button values from fast path:", btn_vals)
        for _hx, want in expected:
            if want not in btn_vals:
                raise SystemExit(f"FAIL: adapter did not emit button value {want!r}; got {btn_vals}")

        # Bridge verification on Hub._on_event without constructing a full Hub.
        published.clear()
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

        for val in ("single", "double", "hold"):
            ev = Event(
                did=did, siid=6, eiid=2,
                args=[{"piid": 1, "value": val}], source=TransportKind.BLE,
            )
            hub._on_event(ev)

        bridged = sorted({(e.siid, e.eiid) for e in published})
        print("hub bridged target (siid, eiid):", bridged)
        for want_pair in [(5, 1012), (5, 1013), (5, 1014)]:
            if want_pair not in bridged:
                raise SystemExit(f"FAIL: hub bridge missing target {want_pair}; got {bridged}")


        # Fan-light 0x13 offline protocol + spec checks (always present in fork builds)
        import unihome.platforms.midea as midea_pkg
        import unihome.platforms.midea.protocol as midea_p
        import unihome.platforms.midea.converter as midea_c
        from unihome.core.spec import parse_spec as _parse_spec
        from unihome.core.entities import build_entities as _build_entities

        assert midea_p.build_fanlight_query().hex() == "aa0f13000000000000032400000000b7"
        assert midea_p.build_fanlight_control("led_power", "on").hex() == "aa0f13000000000000020101000000da"
        assert midea_p.build_fanlight_control("fan_speed", 30).hex() == "aa0f1300000000000002341e0000008a"
        assert midea_p.build_fanlight_control("brightness", 50).hex() == "aa0f1300000000000002048000000058"

        fl_spec = _parse_spec(midea_c._build_spec_doc_fanlight())
        fl_descs = _build_entities(fl_spec, midea_c.MODEL_FANLIGHT, overrides={}, hide_non_standard=False)
        plats = sorted(str(getattr(getattr(d, "platform", None), "value", getattr(d, "platform", ""))) for d in fl_descs)
        assert plats == ["fan", "light"], f"fan-light spec should build fan+light, got {plats}"
        plat_inst = midea_pkg.MideaPlatform()
        assert "midea_fanlight" in plat_inst.converters()
        assert midea_c.model_for_device_type(0x13) == midea_c.MODEL_FANLIGHT
        assert midea_c.model_for_device_type(0xAC) == midea_c.MODEL_AC
        print("fan-light 0x13 offline protocol + fan/light spec entity checks PASSED.")

        print("SMOKE TEST PASSED: native fast path + zero-len recovery + hub bridge all verified.")


if __name__ == "__main__":
    main()
