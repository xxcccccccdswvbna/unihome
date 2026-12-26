"""UniHome LAN-direct transport for Midea 0xAC and 0xCC air conditioners."""
from __future__ import annotations

from collections.abc import Callable, Sequence
import asyncio
import contextlib
import time
from typing import Any

from unihome.core.bus import EventBus
from unihome.core.types import PropValue, TransportKind
from unihome.platforms._lan_common import BaseLanPlatformTransport, ManagedLanDevice

from . import converter as C
from . import protocol as P
from .client import MideaConfig, MideaLanClient


class MideaTransport(BaseLanPlatformTransport):
    """Polled + 0.4s post-write readback LAN transport for Midea V2/V3 devices."""

    kind = TransportKind.MIIO_LAN
    platform_name = "midea"
    _close_on_offline = True

    def __init__(
        self,
        bus: EventBus,
        configs: MideaConfig | Sequence[MideaConfig],
        *,
        spec_loader: Any = None,
        poll_interval: float = 4.0,
        readback_delay: float = 0.4,
        confirm_window: float = 6.0,
        open_connection: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        cfg_list = self._init_configs(
            bus,
            configs,
            MideaConfig,
            spec_loader=spec_loader,
            confirm_window=confirm_window,
            poll_interval=poll_interval,
            readback_delay=readback_delay,
            clock=clock,
        )
        self._register_spec(C.URN_AC, C._build_spec_doc_ac, C.MODEL_AC)
        self._register_spec(C.URN_CC, C._build_spec_doc_cc, C.MODEL_CC)
        self._register_spec(C.URN_FANLIGHT, C._build_spec_doc_fanlight, C.MODEL_FANLIGHT)

        for cfg in cfg_list:
            client = MideaLanClient(
                cfg.host,
                cfg.port,
                device_id=cfg.device_id,
                device_type=cfg.device_type,
                version=cfg.version,
                token=cfg.token,
                key=cfg.key,
                timeout=cfg.timeout,
                is_fe=cfg.is_fe,
                open_connection=open_connection,
            )
            info = C.device_info(
                cfg.device_id,
                device_type=cfg.device_type,
                host=cfg.host,
                name=cfg.name,
                sn=cfg.sn,
                ssid=cfg.ssid,
                version=client.version,
            )
            self._register_device(
                info,
                meta={"client": client, "config": cfg, "last_state": None},
            )

    async def _poll_device(self, dev: ManagedLanDevice) -> None:
        client: MideaLanClient = dev.meta["client"]
        if int(client.device_type) == int(P.DeviceType.FAN_LIGHT):
            t0 = self._clock()
            state = await client.query_fanlight()
            self._record_rtt_since(t0)
            dev.meta["last_state"] = state
            self._apply_reported(dev, C.fanlight_state_to_props(state))
            return
        t0 = self._clock()
        state = await client.query_state()
        self._record_rtt_since(t0)

        dev.meta["last_state"] = state
        if isinstance(state, P.CCState):
            dev.info.extra["is_fe"] = state.is_fe_format
            reported = C.cc_state_to_props(state)
        else:
            reported = C.ac_state_to_props(state)
        self._apply_reported(dev, reported)

    async def _write_props(
        self,
        dev: ManagedLanDevice,
        items: list[PropValue],
    ) -> dict[tuple[int, int], int | None]:
        client: MideaLanClient = dev.meta["client"]
        if int(client.device_type) == int(P.DeviceType.FAN_LIGHT):
            updates = {(pv.key.siid, pv.key.piid): pv.value for pv in items}
            base = dev.meta.get("last_state")
            if base is None:
                with contextlib.suppress(Exception):
                    base = await client.query_fanlight()
            frames = C.build_fanlight_updates(updates, base)
            t0 = self._clock()
            for frame in frames:
                # Leave >=0.65s between commands so the lamp MCU finishes executing each one
                await client.send_t_uart(frame, collect_s=0.65)
            self._record_rtt_since(t0)
            # Optimistically update baseline dict; BaseLanPlatformTransport.set_props handles
            # pending confirmation and schedules readback polling automatically.
            if isinstance(base, dict):
                cur = dict(base)
                if C.FL_FAN_ON in updates:
                    cur["fan_on"] = bool(updates[C.FL_FAN_ON])
                if C.FL_FAN_LEVEL in updates and not (C.FL_FAN_ON in updates and not updates[C.FL_FAN_ON]):
                    cur["fan_speed"] = max(1, min(100, int(updates[C.FL_FAN_LEVEL])))
                if C.FL_LED_ON in updates:
                    cur["led_on"] = bool(updates[C.FL_LED_ON])
                if C.FL_BRIGHTNESS in updates:
                    cur["brightness_pct"] = max(1, min(100, int(updates[C.FL_BRIGHTNESS])))
                if C.FL_COLOR_TEMP in updates:
                    cur["ct_kelvin"] = int(updates[C.FL_COLOR_TEMP])
                dev.meta["last_state"] = cur
            return {(pv.key.siid, pv.key.piid): 0 for pv in items}

        last_state = dev.meta.get("last_state")
        requires_baseline = not (
            client.device_type == P.DeviceType.COMMERCIAL_AC and bool(client.is_fe_format)
        )
        if last_state is None and not dev.values:
            if requires_baseline:
                last_state = await client.query_state()
                dev.meta["last_state"] = last_state
            else:
                with contextlib.suppress(Exception):
                    last_state = await client.query_state()
                    dev.meta["last_state"] = last_state

        updates = {(pv.key.siid, pv.key.piid): pv.value for pv in items}
        base = last_state if last_state is not None else dev.values

        if client.device_type == P.DeviceType.COMMERCIAL_AC:
            is_fe = bool(client.is_fe_format)
            frame = C.encode_cc_set(updates, current=base, is_fe=is_fe)
        else:
            frame = C.encode_ac_set(updates, current=base)

        t0 = self._clock()
        responses = await client.send_frame(frame)
        self._record_rtt_since(t0)

        for raw in reversed(responses):
            with contextlib.suppress(Exception):
                if client.device_type == P.DeviceType.COMMERCIAL_AC:
                    st = P.decode_cc_state(raw)
                    client.is_fe_format = st.is_fe_format
                    dev.meta["last_state"] = st
                    dev.info.extra["is_fe"] = st.is_fe_format
                else:
                    dev.meta["last_state"] = P.decode_ac_state(raw)
                break

        return {(pv.key.siid, pv.key.piid): 0 for pv in items}

    def snapshot(self) -> dict[str, Any]:
        """Return redacted diagnostics summary for the transport."""
        devices = []
        for dev in self._devices.values():
            cfg: MideaConfig = dev.meta["config"]
            client: MideaLanClient = dev.meta["client"]
            devices.append(
                {
                    "did": dev.info.did,
                    "host": cfg.host,
                    "port": cfg.port,
                    "device_id": cfg.device_id,
                    "device_type": cfg.device_type,
                    "version": client.version,
                    "has_token": bool(cfg.token),
                    "has_key": bool(cfg.key),
                    "is_fe": client.is_fe_format,
                    "online": dev.online,
                }
            )
        return {"devices": devices}
