"""Protocol engine and device wrapper for Zengge HagallBjarkan BLE devices."""

from __future__ import annotations

import asyncio
import colorsys
import json
import logging
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

try:
    from bleak_retry_connector import establish_connection, BleakClientWithServiceCache
    HAVE_BLEAK_RETRY_CONNECTOR = True
except ImportError:
    HAVE_BLEAK_RETRY_CONNECTOR = False

from .const import (
    CARRIER_WAVE_EFFECT_BY_KEY,
    CARRIER_WAVE_EFFECT_TEMPLATES,
    CARRIER_WAVE_MODE_TO_DEFAULT_NAME,
    CARRIER_WAVE_PRODUCT_IDS,
    CMD_ID_APP,
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_CONNECTION_TIMEOUT,
    INTER_FRAME_DELAY,
    MARKER_MIN_VALUE,
    NOTIFY_UUID,
    SCENE_PRESETS,
    WRITE_UUID,
    ZENGGE_SERVICE_DATA_UUIDS,
)

_LOGGER = logging.getLogger(__name__)


def parse_service_data_product_info(
    service_data: Optional[dict[Any, bytes]],
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Extract (product_id, firmware_ver, led_version) from Zengge 0x5Axx BLE service data."""
    if not service_data:
        return (None, None, None)

    for uuid_key, raw_val in service_data.items():
        uuid_str = str(uuid_key).lower()
        if not (
            uuid_str in ZENGGE_SERVICE_DATA_UUIDS
            or any(prefix in uuid_str for prefix in ("00005a00", "00005a01", "00005a02", "00005b", "00005c"))
        ):
            continue
        if isinstance(raw_val, (bytes, bytearray)) and len(raw_val) >= 12:
            product_id = (raw_val[8] << 8) | raw_val[9]
            firmware_ver = raw_val[10]
            led_version = raw_val[11]
            return (product_id, firmware_ver, led_version)

    return (None, None, None)


@dataclass
class UpperTransportLayer:
    """Represents an application-level transport packet."""

    ack: bool = False
    protect: bool = False
    type: int = 0
    seq: int = 1
    cmd_id: int = CMD_ID_APP
    payload: bytes = b""


class LowerTransportLayerEncoder:
    """Encapsulates upper payloads into Lower Transport Layer frames."""

    @staticmethod
    def _create_ctrl(protect: bool, ack: bool, is_fragmented: bool, version: int = 0) -> int:
        ctrl = 0
        if is_fragmented:
            ctrl |= (1 << 6)
        if protect:
            ctrl |= (1 << 5)
        if ack:
            ctrl |= (1 << 4)
        ctrl |= (version & 0x03)
        return ctrl & 0xFF

    @classmethod
    def generate(cls, upper: UpperTransportLayer, max_length: int = 244) -> list[bytes]:
        payload = upper.payload
        total_len = len(payload)

        # Standard unfragmented frame (matches real HagallBjarkan app packet captures up to MTU)
        if total_len <= (max_length - 8):
            frame = bytearray(8 + total_len)
            frame[0] = cls._create_ctrl(upper.protect, upper.ack, False, upper.type)
            frame[1] = upper.seq & 0xFF
            frame[2] = 0x80
            frame[3] = 0x00
            frame[4] = (total_len >> 8) & 0xFF
            frame[5] = total_len & 0xFF
            frame[6] = (total_len + 1) & 0xFF
            frame[7] = upper.cmd_id & 0xFF
            frame[8:] = payload
            return [bytes(frame)]

        # Multi-segment fragmentation for oversized payloads
        max_inner = max_length - 8
        rem_len = len(payload) - max_inner
        step = max_length - 5
        seg_count = 2 if rem_len <= step else ((rem_len // step) + 1 if rem_len % step == 0 else (rem_len // step) + 2)

        segments = []
        offset = 0
        for i in range(seg_count):
            if i == 0:
                frame = bytearray(max_length)
                frame[0] = cls._create_ctrl(upper.protect, upper.ack, True, 0)
                frame[1] = upper.seq & 0xFF
                frame[2] = 0x00
                frame[3] = 0x00
                frame[4] = (len(payload) >> 8) & 0xFF
                frame[5] = len(payload) & 0xFF
                frame[6] = (max_length - 7) & 0xFF
                frame[7] = upper.cmd_id & 0xFF
                frame[8:max_length] = payload[0:max_inner]
                offset = max_inner
                segments.append(bytes(frame))
            else:
                chunk_len = min(len(payload) - offset, max_length - 5)
                seg_marker = (0x8000 | i) if (i == seg_count - 1) else i
                frame = bytearray(chunk_len + 5)
                frame[0] = cls._create_ctrl(upper.protect, upper.ack, True, 0)
                frame[1] = upper.seq & 0xFF
                frame[2] = (seg_marker >> 8) & 0xFF
                frame[3] = seg_marker & 0xFF
                frame[4] = chunk_len & 0xFF
                frame[5:] = payload[offset:offset + chunk_len]
                offset += chunk_len
                segments.append(bytes(frame))

        return segments


class LowerTransportLayerDecoder:
    """Reassembles single and segmented frames into UpperTransportLayer."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.receive_seq = -1
        self.total_length = -1
        self.prev_segment_num = -1
        self.cmd_id = -1
        self.prev_index = -1
        self.buffer = bytearray()

    def decode(self, raw: bytes) -> Optional[UpperTransportLayer]:
        if not raw:
            return None

        ctrl = raw[0]
        is_fragmented = bool(ctrl & 0x40)
        is_protect = bool(ctrl & 0x20)
        is_ack = bool(ctrl & 0x10)
        pkt_type = (ctrl & 0x0C) >> 2

        if not is_fragmented:
            if len(raw) < 7:
                return None
            marker = (raw[2] << 8) | raw[3]
            if marker != 0x8000:
                return None
            total_len = (raw[4] << 8) | raw[5]
            seq = raw[1]
            cmd_id = raw[7] if len(raw) > 7 else 0
            payload = raw[8:8 + total_len]
            self.reset()
            return UpperTransportLayer(
                ack=is_ack,
                protect=is_protect,
                type=pkt_type,
                seq=seq,
                cmd_id=cmd_id,
                payload=payload,
            )

        # Fragmented handling
        if len(raw) < 4:
            self.reset()
            return None

        seg_ctrl = ((raw[2] & 0x7F) << 8) | raw[3]
        is_last = bool(raw[2] & 0x80)

        if ((raw[2] << 8) | raw[3]) == 0:
            # First segment
            self.reset()
            if len(raw) < 8:
                return None
            self.receive_seq = raw[1]
            self.total_length = (raw[4] << 8) | raw[5]
            self.buffer = bytearray(self.total_length)
            self.prev_segment_num = seg_ctrl
            self.cmd_id = raw[7]
            chunk = raw[8:]
            self.buffer[0:len(chunk)] = chunk
            self.prev_index = len(chunk)
            return None
        elif self.receive_seq == raw[1] and self.prev_segment_num == seg_ctrl - 1:
            # Intermediate / final segment
            chunk_len = raw[4]
            chunk = raw[5:5 + chunk_len]
            self.buffer[self.prev_index:self.prev_index + len(chunk)] = chunk
            self.prev_segment_num = seg_ctrl
            self.prev_index += len(chunk)

            if is_last:
                seq = self.receive_seq
                cmd_id = self.cmd_id
                payload = bytes(self.buffer)
                self.reset()
                return UpperTransportLayer(
                    ack=is_ack,
                    protect=is_protect,
                    type=pkt_type,
                    seq=seq,
                    cmd_id=cmd_id,
                    payload=payload,
                )
            return None
        else:
            self.reset()
            return None


@dataclass
class ZenggeDeviceStatus:
    """Parsed lamp telemetry state from 26/27-byte status payload."""

    raw_hex: str
    power: bool
    mode_id: int
    mode_name: str
    channel_mode: str  # "RGB" or "WHITE"
    hue: int           # 0..360 deg
    saturation: int    # 0..100%
    brightness: int    # 0..100%
    warm_white: int    # 0..100%
    cool_white: int    # 0..100%
    rgb_approx: tuple[int, int, int]
    product_id: int = 0
    led_version: int = 0
    sub_mode_id: int = 0
    speed: int = 0
    point_count: int = 0

    @property
    def is_scene_mode(self) -> bool:
        """Returns True if the current operating mode is a preset scene or dynamic effect."""
        if self.product_id in CARRIER_WAVE_PRODUCT_IDS:
            return (
                self.mode_id in (0x25, 0x62, 0x66)
                or (self.mode_id == 0x24 and self.sub_mode_id == 0x01)
            )
        return self.mode_id in SCENE_PRESETS

    @classmethod
    def from_hex_payload(cls, hex_str: str) -> Optional[ZenggeDeviceStatus]:
        """Parses 26/27-byte status payload (e.g. 'EA8100000E0A...' or 'EA810000C508...')."""
        try:
            b = bytes.fromhex(hex_str.strip().replace(" ", ""))
            if len(b) < 14:
                return None

            product_id = ((b[3] << 8) | b[4]) if (b[0] == 0xEA and b[1] == 0x81) else 0
            led_version = b[5] if (b[0] == 0xEA and b[1] == 0x81) else 0
            power = (b[6] == 0x23)
            mode_id = b[7]
            sub_mode_id = b[8] if len(b) > 8 else 0
            speed = b[9] if len(b) > 9 else 0

            if product_id in CARRIER_WAVE_PRODUCT_IDS:
                hue_div2 = b[11]
                sat_packed = b[12]
                hue_lsb = (sat_packed >> 7) & 0x01
                hue = min(359, (hue_div2 << 1) | hue_lsb)
                saturation = min(100, sat_packed & 0x7F)
                brightness = max(0, min(100, b[13]))
                point_count = b[18] if len(b) > 18 else 0

                if mode_id == 0x25:
                    eff = CARRIER_WAVE_MODE_TO_DEFAULT_NAME.get((0x25, sub_mode_id))
                    mode_name = f"Effect: {eff}" if eff else f"Effect: 0x{sub_mode_id:02X}"
                elif mode_id == 0x62:
                    mode_name = CARRIER_WAVE_MODE_TO_DEFAULT_NAME.get(
                        (0x62, sub_mode_id), f"Music: 0x{sub_mode_id:02X}"
                    )
                elif mode_id == 0x66:
                    mode_name = "Custom Smudge"
                elif mode_id == 0x24 and sub_mode_id == 0x01:
                    mode_name = "String Preset"
                elif mode_id == 0x24:
                    mode_name = "Static Color"
                else:
                    mode_name = f"Mode 0x{mode_id:02X}"

                r_f, g_f, b_f = colorsys.hsv_to_rgb(
                    hue / 360.0, saturation / 100.0, max(0.01, brightness / 100.0)
                )
                rgb_approx = (int(r_f * 255), int(g_f * 255), int(b_f * 255))

                return cls(
                    raw_hex=hex_str,
                    power=power,
                    mode_id=mode_id,
                    mode_name=mode_name,
                    channel_mode="RGB",
                    hue=hue,
                    saturation=saturation,
                    brightness=brightness,
                    warm_white=0,
                    cool_white=0,
                    rgb_approx=rgb_approx,
                    product_id=product_id,
                    led_version=led_version,
                    sub_mode_id=sub_mode_id,
                    speed=speed,
                    point_count=point_count,
                )

            mode_name = "Unknown"
            if mode_id in SCENE_PRESETS:
                mode_name = f"Scene: {SCENE_PRESETS[mode_id][0]}"
            elif mode_id == 0x70 and sub_mode_id in SCENE_PRESETS:
                mode_name = f"Scene: {SCENE_PRESETS[sub_mode_id][0]}"
                mode_id = sub_mode_id
            elif mode_id == 0x61:
                mode_name = "Color / CCT"
            elif mode_id == 0x70:
                mode_name = "White / Static"

            channel_flag = b[10]
            is_rgb = (channel_flag == 0xF0)
            channel_mode = "RGB" if is_rgb else "WHITE"

            hue_div2 = b[11]
            hue = min(360, hue_div2 * 2)
            saturation = b[12]

            if is_rgb:
                brightness = b[13]
                warm_white = b[14] if len(b) > 14 else 0
                cool_white = b[15] if len(b) > 15 else 0
            else:
                # In White/CCT mode, b[14] is warm white, b[15] is cool white / white brightness
                warm_white = b[14] if len(b) > 14 else 0
                cool_white = b[15] if len(b) > 15 else 0
                brightness = b[15] if (len(b) > 15 and b[15] > 0) else (b[14] if (len(b) > 14 and b[14] > 0) else 100)

            # Compute approximate RGB
            if is_rgb:
                r_f, g_f, b_f = colorsys.hsv_to_rgb(hue / 360.0, saturation / 100.0, max(0.01, brightness / 100.0))
                rgb_approx = (int(r_f * 255), int(g_f * 255), int(b_f * 255))
            else:
                rgb_approx = (255, 240, 220)

            return cls(
                raw_hex=hex_str,
                power=power,
                mode_id=mode_id,
                mode_name=mode_name,
                channel_mode=channel_mode,
                hue=hue,
                saturation=saturation,
                brightness=brightness,
                warm_white=warm_white,
                cool_white=cool_white,
                rgb_approx=rgb_approx,
                product_id=product_id,
                led_version=led_version,
                sub_mode_id=sub_mode_id,
                speed=speed,
            )
        except Exception as err:
            _LOGGER.debug("Failed to parse status hex %s: %s", hex_str, err)
            return None


class ZenggePayloadBuilder:
    """Builds inner payloads for Zengge HagallBjarkan commands."""

    @staticmethod
    def _checksum(payload: bytes) -> int:
        return sum(payload) & 0xFF

    @classmethod
    def power_on(cls) -> bytes:
        return bytes([0x71, 0x23])

    @classmethod
    def power_off(cls) -> bytes:
        return bytes([0x71, 0x24])

    @classmethod
    def query_status(cls) -> bytes:
        """Non-destructive HagallBjarkan status query (EA 81 8A 8B 59)."""
        return bytes.fromhex("EA818A8B59")

    @classmethod
    def query_status_v2(cls) -> bytes:
        """Non-destructive HagallBjarkan v2 status query (EA 81 8A 8B 59)."""
        return cls.query_status()

    @classmethod
    def power_on_v2(cls) -> bytes:
        """Unified Command 2.0 Power ON (Carrier-Wave / common2_0)."""
        return bytes.fromhex("E001002300000000000000000000")

    @classmethod
    def power_off_v2(cls) -> bytes:
        """Unified Command 2.0 Power OFF (Carrier-Wave / common2_0)."""
        return bytes.fromhex("E001002400000000000000000000")

    @classmethod
    def set_hsv_carrier_wave(cls, hue: int, saturation: int, brightness: int) -> bytes:
        """Carrier-Wave Symphony 0xC1 solid color command with 9-bit Hue packing."""
        hue_clamped = int(round(hue)) % 360
        h_div2 = hue_clamped >> 1
        sat_val = max(0, min(100, int(round(saturation))))
        s_packed = ((hue_clamped & 1) << 7) | sat_val
        bri = max(1, min(100, int(round(brightness))))
        return bytes([0xE0, 0x01, 0x00, 0xC1, h_div2, s_packed, bri, 0x00, 0x00, 0x00, 0x00, 0x14, 0x00, 0x00])

    @classmethod
    def set_rgb_carrier_wave(
        cls, r: int, g: int, b: int, brightness: Optional[int] = None
    ) -> bytes:
        """Convert RGB to 9-bit HSV for Carrier-Wave 0xC1 solid color command."""
        r_f = max(0, min(255, int(r))) / 255.0
        g_f = max(0, min(255, int(g))) / 255.0
        b_f = max(0, min(255, int(b))) / 255.0
        h, s, v = colorsys.rgb_to_hsv(r_f, g_f, b_f)
        hue_deg = int(round(h * 360)) % 360
        sat_pct = int(round(s * 100))
        bri_pct = max(1, min(100, int(round(brightness)))) if brightness is not None else max(1, int(round(v * 100)))
        return cls.set_hsv_carrier_wave(hue_deg, sat_pct, bri_pct)

    @classmethod
    def build_carrier_wave_effect(cls, effect_name: str, brightness: int = 100) -> Optional[bytes]:
        """Build E1 21 / EC 07 / EC 03 command payload for a Carrier-Wave effect or preset."""
        canonical = CARRIER_WAVE_EFFECT_BY_KEY.get(effect_name.strip().lower())
        if not canonical:
            return None
        prefix_hex, tail_hex = CARRIER_WAVE_EFFECT_TEMPLATES[canonical]
        bri = max(1, min(100, int(round(brightness))))
        return bytes.fromhex(prefix_hex) + bytes([bri]) + bytes.fromhex(tail_hex)

    @classmethod
    def set_rgb(cls, r: int, g: int, b: int) -> bytes:
        """Converts RGB to HagallBjarkan HSV format (0xA1)."""
        r_f = max(0, min(255, int(r))) / 255.0
        g_f = max(0, min(255, int(g))) / 255.0
        b_f = max(0, min(255, int(b))) / 255.0
        h, s, v = colorsys.rgb_to_hsv(r_f, g_f, b_f)
        hue_deg = int(round(h * 360)) % 360
        sat_pct = int(round(s * 100))
        bri_pct = int(round(v * 100))
        if bri_pct == 0:
            bri_pct = 1
        return cls.set_hsv(hue_deg, sat_pct, bri_pct)

    @classmethod
    def set_rgb_legacy(cls, r: int, g: int, b: int) -> bytes:
        """Legacy 0x31 RGB frame."""
        r = max(0, min(255, int(r)))
        g = max(0, min(255, int(g)))
        b = max(0, min(255, int(b)))
        cmd = bytearray([0x31, r, g, b, 0x00, 0x00, 0x0F])
        cmd.append(cls._checksum(cmd))
        return bytes(cmd)

    @classmethod
    def set_hsv(cls, hue: int, saturation: int, brightness: int) -> bytes:
        """Extended HagallBjarkan 0xA1 HSV command."""
        h_div2 = max(0, min(180, int(hue // 2)))
        sat = max(0, min(100, int(saturation)))
        bri = max(0, min(100, int(brightness)))
        return bytes([0xE0, 0x01, 0x00, 0xA1, h_div2, sat, bri, 0x00, 0x00, 0x00, 0x00, 0x14, 0x00, 0x00])

    @classmethod
    def set_cct(cls, cct_percent: int, brightness: int = 100) -> bytes:
        """HagallBjarkan 0xB1 CCT command matching live app captures."""
        cct = max(0, min(100, int(cct_percent)))
        bri = max(1, min(100, int(brightness)))
        return bytes([0xE0, 0x01, 0x00, 0xB1, 0x00, 0x00, 0x00, cct, bri, 0x00, 0x00, 0x14, 0x00, 0x00])

    @classmethod
    def set_white(cls, warm: int, cold: int) -> bytes:
        warm = max(0, min(255, int(warm)))
        cold = max(0, min(255, int(cold)))
        cmd = bytearray([0x31, 0x00, 0x00, 0x00, warm, cold, 0x0F])
        cmd.append(cls._checksum(cmd))
        return bytes(cmd)

    @classmethod
    def set_scene(cls, scene_id: int, speed: int = 16) -> bytes:
        """HagallBjarkan native firmware scene activation frame matching live app captures."""
        return bytes([0xE0, 0x02, 0x00, scene_id & 0xFF, 0xFF, 0xFF])

    @classmethod
    def build_breathing_pattern(cls, hue: int, sat: int = 100, bri: int = 100, speed: int = 100) -> bytes:
        """Constructs a dynamic 2-step breathing pattern in the given color."""
        h_div2 = max(0, min(180, int(hue // 2)))
        sat_val = max(0, min(100, int(sat)))
        bri_high = max(10, min(100, int(bri)))
        bri_low = max(5, int(round(bri_high * 0.15)))
        return bytes([
            0xE0, 0x04, 0x00, speed & 0xFF, 0x02,
            0x01, 0x03, 0xA1, h_div2, sat_val, bri_high, 0x01, 0x00, 0x20, 0x00, 0x40, 0x00, 0x00,
            0x02, 0x03, 0xA1, h_div2, sat_val, bri_low, 0x01, 0x00, 0x20, 0x00, 0x40, 0x00, 0x00,
        ])


# Multi-step color patterns for HagallBjarkan dynamic hardware animations
SCENE_PATTERNS: dict[int, bytes] = {
    # 0x2C: Authentic Warm Amber & Red Flame Pattern (8 steps from bugreport capture)
    0x2C: bytes.fromhex(
        "E004006408"
        "0103A106646401001400530000"
        "0203A100641401002100690000"
        "0303A100644E01003200620000"
        "0403A106E41B01001E00670000"
        "0503A105644701001400690000"
        "0603A1006434010014009A0000"
        "0703A107645101001400660000"
        "0803A107E42701001400660000"
    ),
    # 0x25: 3-Color Dynamic Gradient (Red -> Green -> Blue)
    0x25: bytes.fromhex(
        "E004006403"
        "0103A100646401002000500000"
        "0203A13C646401002000500000"
        "0303A178646401002000500000"
    ),
    # 0x26: 5-Color Dynamic Jump (Red -> Yellow -> Green -> Cyan -> Blue)
    0x26: bytes.fromhex(
        "E004006405"
        "0103A100646401001000300000"
        "0203A11E646401001000300000"
        "0303A13C646401001000300000"
        "0403A15A646401001000300000"
        "0503A178646401001000300000"
    ),
    # 0x27: Colorful Breath (Red -> Blue -> Green breathing)
    0x27: bytes.fromhex(
        "E004006403"
        "0103A100646401003000300000"
        "0203A178646401003000300000"
        "0303A13C646401003000300000"
    ),
    # 0x28: Heartbeat Pulse
    0x28: bytes.fromhex(
        "E004006402"
        "0103A100646401001000100000"
        "0203A100641401001000100000"
    ),
    # 0x29: Lightning Strobe
    0x29: bytes.fromhex(
        "E004006402"
        "0103A178206401000800080000"
        "0203A100000001000800080000"
    ),
}


class ZenggeLampDevice:
    """Asynchronous device controller interfacing with BleakClient and BLEDevice."""

    def __init__(
        self,
        ble_device: Optional[BLEDevice] = None,
        address: Optional[str] = None,
        product_id: Optional[int] = None,
        led_version: Optional[int] = None,
    ) -> None:
        self._ble_device = ble_device
        self._address = (ble_device.address if ble_device else address) or ""
        self._product_id: Optional[int] = product_id
        self._led_version: Optional[int] = led_version
        self._active_carrier_effect: Optional[str] = None
        self._active_carrier_bri: int = 100
        self.client: Optional[BleakClient] = None
        self._write_char: Optional[BleakGATTCharacteristic] = None
        self._notify_char: Optional[BleakGATTCharacteristic] = None
        self._seq = 1
        self._decoder = LowerTransportLayerDecoder()
        self._status_future: Optional[asyncio.Future[ZenggeDeviceStatus]] = None
        self._latest_status: Optional[ZenggeDeviceStatus] = None
        self._callbacks: list[Callable[[ZenggeDeviceStatus], None]] = []
        self._lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()

    @property
    def product_id(self) -> Optional[int]:
        return self._product_id

    @property
    def led_version(self) -> Optional[int]:
        return self._led_version

    @property
    def is_carrier_wave(self) -> bool:
        """True if device uses the Gen-3 Carrier-Wave Symphony protocol (e.g. PID 0x00C5)."""
        return self._product_id in CARRIER_WAVE_PRODUCT_IDS

    @property
    def active_carrier_effect(self) -> Optional[str]:
        return self._active_carrier_effect

    @property
    def active_carrier_brightness(self) -> int:
        return self._active_carrier_bri

    def set_product_info(self, product_id: Optional[int], led_version: Optional[int] = None) -> None:
        """Set detected hardware product ID and LED protocol version."""
        if product_id is not None and product_id > 0:
            self._product_id = product_id
        if led_version is not None and led_version > 0:
            self._led_version = led_version

    @property
    def address(self) -> str:
        return self._address

    @property
    def name(self) -> str:
        if self._ble_device and self._ble_device.name:
            return self._ble_device.name
        return f"Zengge Lamp {self._address}"

    @property
    def is_connected(self) -> bool:
        return self.client is not None and self.client.is_connected

    @property
    def status(self) -> Optional[ZenggeDeviceStatus]:
        return self._latest_status

    @property
    def next_seq(self) -> int:
        s = self._seq
        self._seq = (self._seq + 1) & 0xFF
        if self._seq == 0:
            self._seq = 1
        return s

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        """Update underlying BLEDevice object (e.g., when advertisement updates from proxy)."""
        self._ble_device = ble_device
        self._address = ble_device.address

    def register_status_callback(self, cb: Callable[[ZenggeDeviceStatus], None]) -> Callable[[], None]:
        """Register a callback for telemetry updates and return an unregister function."""
        self._callbacks.append(cb)
        return lambda: self.unregister_status_callback(cb)

    def unregister_status_callback(self, cb: Callable[[ZenggeDeviceStatus], None]) -> None:
        """Remove a previously registered status callback."""
        if cb in self._callbacks:
            self._callbacks.remove(cb)

    def _resolve_gatt_characteristics(self) -> bool:
        """Dynamically resolve write and notify characteristics across 16-bit and 128-bit UUID formats."""
        if not self.client or not self.client.services:
            return False

        self._write_char = None
        self._notify_char = None

        for service in self.client.services:
            for char in service.characteristics:
                uuid_str = str(char.uuid).lower()
                
                # Check for write characteristic (FF01 or write properties on FFFF service)
                if "ff01" in uuid_str:
                    self._write_char = char
                elif not self._write_char and any(p in char.properties for p in ("write-without-response", "write")):
                    if "ffff" in str(service.uuid).lower():
                        self._write_char = char

                # Check for notify characteristic (FF02 or notify properties on FFFF service)
                if "ff02" in uuid_str:
                    self._notify_char = char
                elif not self._notify_char and "notify" in char.properties:
                    if "ffff" in str(service.uuid).lower():
                        self._notify_char = char

        _LOGGER.debug(
            "Resolved GATT on %s: write_char=%s, notify_char=%s",
            self._address,
            self._write_char.uuid if self._write_char else "None",
            self._notify_char.uuid if self._notify_char else "None",
        )
        return self._write_char is not None

    async def connect(self, timeout: float = DEFAULT_CONNECTION_TIMEOUT) -> bool:
        """Connects to the lamp and enables telemetry notifications."""
        async with self._lock:
            if self.is_connected:
                return True

            target: BLEDevice | str = self._ble_device if self._ble_device is not None else self._address
            if not target:
                _LOGGER.error("Cannot connect: No BLEDevice or address specified")
                return False

            _LOGGER.debug("Connecting to Zengge lamp %s (timeout=%.1fs)", self._address, timeout)
            try:
                if HAVE_BLEAK_RETRY_CONNECTOR and isinstance(target, BLEDevice):
                    client_cls = BleakClientWithServiceCache if "BleakClientWithServiceCache" in globals() else BleakClient
                    self.client = await establish_connection(
                        client_cls,
                        target,
                        self.name,
                        max_attempts=3,
                    )
                else:
                    self.client = BleakClient(target, timeout=timeout)
                    await self.client.connect()

                if not self.client.is_connected:
                    _LOGGER.warning("Failed to establish BLE connection to %s", self._address)
                    return False

                # Resolve write and notify characteristics dynamically
                self._resolve_gatt_characteristics()

                # Subscribe to notifications if notify characteristic exists
                if self._notify_char:
                    try:
                        await self.client.start_notify(self._notify_char, self._on_notification)
                        _LOGGER.debug("Subscribed to telemetry notifications (%s) on %s", self._notify_char.uuid, self._address)
                    except Exception as notif_err:
                        _LOGGER.debug("Notification subscription on %s: %s", self._address, notif_err)
                else:
                    # Fallback subscription attempt on NOTIFY_UUID
                    try:
                        await self.client.start_notify(NOTIFY_UUID, self._on_notification)
                    except Exception:
                        pass

                return True
            except Exception as err:
                _LOGGER.error("BLE connection error on %s: %s", self._address, err)
                if self.client:
                    try:
                        await self.client.disconnect()
                    except Exception:
                        pass
                    self.client = None
                return False

    async def disconnect(self) -> None:
        """Disconnects cleanly from the lamp."""
        async with self._lock:
            if self.client and self.client.is_connected:
                if self._notify_char:
                    try:
                        await self.client.stop_notify(self._notify_char)
                    except Exception:
                        pass
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
            self.client = None
            self._write_char = None
            self._notify_char = None

    def _on_notification(self, sender: Any, data: bytearray) -> None:
        """Handle incoming GATT notifications on 0xFF02."""
        raw = bytes(data)
        _LOGGER.debug("Inbound GATT notification raw on %s (len=%d): %s", self._address, len(raw), raw.hex())
        upper = self._decoder.decode(raw)
        if upper and upper.payload:
            try:
                payload_str = upper.payload.decode("utf-8")
                _LOGGER.debug("Decoded Upper payload on %s: %s", self._address, payload_str)
                res = json.loads(payload_str)
                hex_payload = res.get("payload", "")
                status = ZenggeDeviceStatus.from_hex_payload(hex_payload)
                if status:
                    if status.product_id > 0 and self._product_id is None:
                        self._product_id = status.product_id
                    if status.led_version > 0 and self._led_version is None:
                        self._led_version = status.led_version
                    if status.product_id in CARRIER_WAVE_PRODUCT_IDS and not status.is_scene_mode:
                        self._active_carrier_effect = None
                    self._latest_status = status
                    _LOGGER.debug("Parsed telemetry status on %s: power=%s, mode=%s, bri=%s", self._address, status.power, status.mode_name, status.brightness)
                    if self._status_future and not self._status_future.done():
                        self._status_future.set_result(status)
                    for cb in list(self._callbacks):
                        try:
                            cb(status)
                        except Exception as cb_err:
                            _LOGGER.error("Error in status callback: %s", cb_err)
            except Exception as parse_err:
                _LOGGER.debug("Error parsing notification JSON: %s", parse_err)
        elif upper is None:
            _LOGGER.debug("Failed to decode LowerTransportLayer frame from raw: %s", raw.hex())

    async def send_command(
        self,
        payload: bytes,
        wait_response: bool = False,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> Optional[ZenggeDeviceStatus]:
        """Wrap inner payload into transport frames and transmit over write characteristic."""
        async with self._cmd_lock:
            if not self.is_connected or self.client is None:
                connected = await self.connect()
                if not connected or self.client is None:
                    raise BleakError(f"Device {self._address} not connected")

            # Ensure write characteristic is resolved
            if not self._write_char:
                self._resolve_gatt_characteristics()

            char_specifier = self._write_char or WRITE_UUID

            upper = UpperTransportLayer(
                ack=False,
                protect=False,
                type=0,
                seq=self.next_seq,
                cmd_id=CMD_ID_APP,
                payload=payload,
            )
            frames = LowerTransportLayerEncoder.generate(upper)

            if wait_response:
                loop = asyncio.get_running_loop()
                self._status_future = loop.create_future()

            for frame in frames:
                await self.client.write_gatt_char(char_specifier, frame, response=False)
                if len(frames) > 1:
                    await asyncio.sleep(INTER_FRAME_DELAY)

            if wait_response and self._status_future:
                try:
                    status = await asyncio.wait_for(self._status_future, timeout=timeout)
                    return status
                except asyncio.TimeoutError:
                    _LOGGER.debug("Timed out waiting for response on %s; returning cached state", self._address)
                    return self._latest_status
                finally:
                    self._status_future = None

            return self._latest_status

    async def power_on(self) -> Optional[ZenggeDeviceStatus]:
        if self.is_carrier_wave:
            return await self.send_command(ZenggePayloadBuilder.power_on_v2(), wait_response=True)
        return await self.send_command(ZenggePayloadBuilder.power_on(), wait_response=True)

    async def power_off(self) -> Optional[ZenggeDeviceStatus]:
        if self.is_carrier_wave:
            # Carrier-Wave devices turn off cleanly via E0010024 without emitting an 0xFF02 notification
            await self.send_command(ZenggePayloadBuilder.power_off_v2(), wait_response=False)
            if self._latest_status is not None:
                self._latest_status = replace(self._latest_status, power=False)
                for cb in list(self._callbacks):
                    try:
                        cb(self._latest_status)
                    except Exception as cb_err:
                        _LOGGER.error("Error in status callback: %s", cb_err)
            return self._latest_status
        return await self.send_command(ZenggePayloadBuilder.power_off(), wait_response=True)

    async def query_status(self) -> Optional[ZenggeDeviceStatus]:
        """Query current device status without altering power state."""
        return await self.send_command(ZenggePayloadBuilder.query_status(), wait_response=True)

    async def set_rgb(
        self, r: int, g: int, b: int, brightness: Optional[int] = None
    ) -> Optional[ZenggeDeviceStatus]:
        if self.is_carrier_wave:
            self._active_carrier_effect = None
            payload = ZenggePayloadBuilder.set_rgb_carrier_wave(r, g, b, brightness=brightness)
            return await self.send_command(payload, wait_response=True)
        return await self.send_command(ZenggePayloadBuilder.set_rgb(r, g, b), wait_response=True)

    async def set_hsv(self, hue: int, sat: int, bri: int) -> Optional[ZenggeDeviceStatus]:
        if self.is_carrier_wave:
            self._active_carrier_effect = None
            self._active_carrier_bri = max(1, min(100, int(round(bri))))
            return await self.send_command(
                ZenggePayloadBuilder.set_hsv_carrier_wave(hue, sat, bri),
                wait_response=True,
            )
        return await self.send_command(ZenggePayloadBuilder.set_hsv(hue, sat, bri), wait_response=True)

    async def set_hs(self, hue: float, saturation: float, brightness: Optional[int] = None) -> Optional[ZenggeDeviceStatus]:
        bri = brightness if brightness is not None else (self._latest_status.brightness if self._latest_status else 100)
        return await self.set_hsv(int(round(hue)) % 360, int(round(saturation)), int(round(bri)))

    async def set_cct(self, cct_percent: int, brightness: int = 100) -> Optional[ZenggeDeviceStatus]:
        if self.is_carrier_wave:
            # Map CCT 0% (warm amber) -> 100% (pure white) to Carrier-Wave 0xC1 color
            cct = max(0, min(100, int(cct_percent)))
            hue = 21
            sat = int(round((100 - cct) * 0.95))
            return await self.set_hsv(hue, sat, brightness)
        return await self.send_command(ZenggePayloadBuilder.set_cct(cct_percent, brightness), wait_response=True)

    async def set_effect_by_name(
        self, effect_name: str, brightness: int = 100
    ) -> Optional[ZenggeDeviceStatus]:
        """Activate a Carrier-Wave built-in effect, multi-color string preset, or music mode by name."""
        canonical = CARRIER_WAVE_EFFECT_BY_KEY.get(effect_name.strip().lower())
        payload = ZenggePayloadBuilder.build_carrier_wave_effect(effect_name, brightness=brightness)
        if payload is None or canonical is None:
            _LOGGER.warning("Unknown Carrier-Wave effect %s on %s", effect_name, self._address)
            return await self.power_on()
        self._active_carrier_effect = canonical
        self._active_carrier_bri = max(1, min(100, int(round(brightness))))
        return await self.send_command(payload, wait_response=True)

    async def set_brightness(self, brightness_percent: int) -> Optional[ZenggeDeviceStatus]:
        bri = max(1, min(100, int(round(brightness_percent))))
        status = self._latest_status or await self.query_status()
        if self.is_carrier_wave:
            self._active_carrier_bri = bri
            active_effect = self._active_carrier_effect
            if not active_effect and status and status.is_scene_mode:
                active_effect = CARRIER_WAVE_MODE_TO_DEFAULT_NAME.get((status.mode_id, status.sub_mode_id))
            if active_effect:
                return await self.set_effect_by_name(active_effect, brightness=bri)
            hue = status.hue if status else 0
            sat = status.saturation if status else 0
            return await self.set_hsv(hue, sat, bri)

        if status and status.channel_mode == "RGB":
            return await self.set_hsv(status.hue, status.saturation, bri)
        elif status and status.channel_mode == "WHITE":
            return await self.set_cct(status.cool_white, bri)
        else:
            return await self.set_cct(0, bri)

    async def set_scene(
        self,
        scene_id: int,
        speed: int = 16,
        current_hue: Optional[int] = None,
        current_sat: Optional[int] = None,
        current_bri: Optional[int] = None,
    ) -> Optional[ZenggeDeviceStatus]:
        """Activate scene with multi-step color sequence upload if defined."""
        pattern = None
        exec_mode = scene_id

        if scene_id in [0x01, 0x27] and current_hue is not None:
            # Custom breathing in the currently active light color
            pattern = ZenggePayloadBuilder.build_breathing_pattern(
                current_hue,
                current_sat if current_sat is not None else 100,
                current_bri if current_bri is not None else 100,
            )
            exec_mode = 0x25  # Execute custom uploaded pattern via 0x25
        elif scene_id in SCENE_PATTERNS:
            pattern = SCENE_PATTERNS[scene_id]
            exec_mode = 0x25  # Execute custom uploaded pattern via 0x25

        if pattern:
            try:
                await self.send_command(pattern, wait_response=False)
                await asyncio.sleep(0.04)
            except Exception as pat_err:
                _LOGGER.debug("Pattern upload on %s: %s", self._address, pat_err)

        return await self.send_command(ZenggePayloadBuilder.set_scene(exec_mode, speed), wait_response=True)

    async def set_scene_magichome(self, mode_id: int, speed: int = 16) -> Optional[ZenggeDeviceStatus]:
        return await self.send_command(ZenggePayloadBuilder.set_scene_magichome(mode_id, speed), wait_response=True)
