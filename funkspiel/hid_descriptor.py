"""Pure-Python USB HID Report Descriptor parser + Jabra Evolve defaults.

Decodes input button bit positions (Telephony Hook Switch, Line Busy, Phone Mute,
Flash, Redial, Reject Call, Programmable Button, Consumer Volume +/-) and output
LED bit positions (Off-Hook, Ring, Mute, Hold, Mic Mute) directly from
`/sys/class/hidraw/hidrawX/device/report_descriptor`.

Supports both standard USB HID Telephony/LED pages (`0x0B` / `0x08`, Report `0x02`)
and Jabra GN vendor Telephony/LED/Button/GNP pages (`0xFF30` / `0xFF40` / `0xFF99` /
`0xFF00`, Reports `0x04` & `0x05`) used by the 4-button Jabra Evolve 20 / 30 / 40 / 80
inline puck (`0b0e:0300` ENC010) as well as newer `HSC016` models.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# USB HID Usage Pages (Standard + Jabra GN Vendor)
UP_LEDS = 0x08
UP_TELEPHONY = 0x0B
UP_CONSUMER = 0x0C
UP_GN_PROTOCOL = 0xFF00
UP_GN_TELEPHONY = 0xFF30
UP_GN_LEDS = 0xFF40
UP_GN_BUTTON = 0xFF99

VENDOR_INPUT_PAGES = (UP_GN_TELEPHONY, UP_GN_BUTTON)

# Relevant Input Usages: (usage_page, usage) -> logical button/state name
INPUT_USAGE_NAMES: Dict[Tuple[int, int], str] = {
    # Standard Telephony Page (0x0B)
    (UP_TELEPHONY, 0x20): "hook_switch",   # Handset / Call button ('📞')
    (UP_TELEPHONY, 0x97): "line_busy",     # Active call state echo from puck
    (UP_TELEPHONY, 0x2F): "phone_mute",    # Mute button ('🔇')
    (UP_TELEPHONY, 0x21): "flash",         # Long press on Call button ('📞')
    (UP_TELEPHONY, 0x24): "redial",        # Double press on Call button ('📞')
    (UP_TELEPHONY, 0x50): "speed_dial",
    (UP_TELEPHONY, 0x07): "prog_button",   # Programmable / Teams button
    # Jabra GN Vendor Telephony & Button Pages (0xFF30 / 0xFF99)
    (UP_GN_TELEPHONY, 0x20): "hook_switch",
    (UP_GN_TELEPHONY, 0x97): "line_busy",
    (UP_GN_TELEPHONY, 0x2F): "phone_mute",
    (UP_GN_TELEPHONY, 0x21): "flash",
    (UP_GN_TELEPHONY, 0x24): "redial",
    (UP_GN_TELEPHONY, 0xFFFD): "reject_call",
    (UP_GN_TELEPHONY, 0x50): "speed_dial",
    (UP_GN_BUTTON, 0x04): "prog_button",
    # Consumer Page (0x0C)
    (UP_CONSUMER, 0xE9): "vol_up",         # '+' button on Jabra puck
    (UP_CONSUMER, 0xEA): "vol_down",       # '-' button on Jabra puck
}

# Relevant Output Usages (LEDs on the Jabra puck): (usage_page, usage) -> logical LED name
OUTPUT_LED_NAMES: Dict[Tuple[int, int], str] = {
    (UP_LEDS, 0x17): "off_hook",       # Green Call LED steady (+ active call state)
    (UP_LEDS, 0x18): "ring",           # Green Call LED ringing
    (UP_LEDS, 0x09): "mute",           # Red Mute LED
    (UP_LEDS, 0x20): "hold",           # Hold indicator (do not pulse: puts call on hold!)
    (UP_LEDS, 0x21): "mic_mute",       # Microphone mute indicator
    (UP_LEDS, 0x2A): "online",
    (UP_GN_LEDS, 0x17): "off_hook",
    (UP_GN_LEDS, 0x18): "ring",
    (UP_GN_LEDS, 0x09): "mute",
    (UP_GN_LEDS, 0x20): "hold",
    (UP_GN_LEDS, 0x21): "mic_mute",
    (UP_GN_LEDS, 0x2A): "online",
}


@dataclass(frozen=True)
class BitFieldLocation:
    """Exact bit location of a usage inside a specific HID Report ID."""

    report_id: int
    bit_offset: int
    bit_size: int = 1
    is_relative: bool = False


@dataclass
class HidReportMap:
    """Parsed input buttons, output LEDs, and report payload byte lengths."""

    inputs: Dict[str, BitFieldLocation] = field(default_factory=dict)
    leds: Dict[str, BitFieldLocation] = field(default_factory=dict)
    std_leds: Dict[str, BitFieldLocation] = field(default_factory=dict)
    gn_leds: Dict[str, BitFieldLocation] = field(default_factory=dict)
    gnp_report_id: Optional[int] = None
    input_report_bits: Dict[int, int] = field(default_factory=dict)
    output_report_bits: Dict[int, int] = field(default_factory=dict)
    input_bindings: List[Tuple[str, BitFieldLocation]] = field(default_factory=list)

    @property
    def uses_telephony_call_state(self) -> bool:
        """True if the puck uses stateful USB HID Telephony (`off_hook` + `line_busy` / relative mute)."""
        if "line_busy" in self.inputs:
            return True
        pm = self.inputs.get("phone_mute")
        return bool(pm is not None and pm.is_relative)

    def select_led_bank(self, use_gn_telephony: bool) -> None:
        """Switch active LED output bank between Jabra `GN_LED` (0xFF40) and `STD_LED` (0x08)."""
        if use_gn_telephony and self.gn_leds:
            self.leds = dict(self.gn_leds)
        elif self.std_leds:
            self.leds = dict(self.std_leds)

    @property
    def active_telephony_report_id(self) -> Optional[int]:
        """Report ID currently driven for `off_hook` LED / call state (e.g. `0x02` or `0x04`)."""
        loc = self.leds.get("off_hook")
        return loc.report_id if loc is not None else None

    def output_report_byte_length(self, report_id: int) -> int:
        """Payload byte count (excluding report_id byte) for an output report."""
        bits = self.output_report_bits.get(report_id, 0)
        return max(1, (bits + 7) // 8)

    def decode_input_report_with_meta(
        self, raw: bytes
    ) -> Tuple[int, Dict[str, Tuple[int, bool]]]:
        """Decode a single raw hidraw packet into `(report_id, {name: (value, is_relative)})`."""
        if not raw:
            return 0, {}

        uses_report_ids = any(rid != 0 for rid in self.input_report_bits)
        if uses_report_ids or (0 not in self.input_report_bits and len(raw) >= 2):
            report_id = raw[0]
            payload = raw[1:]
        else:
            report_id = 0
            payload = raw

        bindings = self.input_bindings or list(self.inputs.items())
        result: Dict[str, Tuple[int, bool]] = {}
        total_payload_bits = len(payload) * 8
        for name, loc in bindings:
            if loc.report_id != report_id:
                continue
            if loc.bit_offset + loc.bit_size > total_payload_bits:
                continue
            val = _extract_bits(payload, loc.bit_offset, loc.bit_size)
            result[name] = (val, loc.is_relative)
        return report_id, result

    def decode_input_report(self, raw: bytes) -> Dict[str, int]:
        """Extract all known button states present in a single raw hidraw packet."""
        _, meta = self.decode_input_report_with_meta(raw)
        return {name: val for name, (val, _) in meta.items()}

    def build_led_reports(self, desired_leds: Dict[str, bool]) -> List[bytes]:
        """Build raw hidraw output report packets to update puck LEDs."""
        by_report: Dict[int, bytearray] = {}
        for led_name, loc in self.leds.items():
            if loc.report_id not in by_report:
                length = self.output_report_byte_length(loc.report_id)
                by_report[loc.report_id] = bytearray(length)
            if desired_leds.get(led_name, False):
                byte_idx = loc.bit_offset // 8
                bit_idx = loc.bit_offset % 8
                if byte_idx < len(by_report[loc.report_id]):
                    by_report[loc.report_id][byte_idx] |= 1 << bit_idx

        packets: List[bytes] = []
        for report_id, payload in sorted(by_report.items()):
            if report_id > 0:
                packets.append(bytes([report_id]) + bytes(payload))
            else:
                packets.append(bytes(payload))
        return packets


def _extract_bits(payload: bytes, bit_offset: int, bit_size: int) -> int:
    val = 0
    for b in range(bit_size):
        pos = bit_offset + b
        byte_idx = pos // 8
        bit_idx = pos % 8
        if payload[byte_idx] & (1 << bit_idx):
            val |= 1 << b
    return val


def default_jabra_evolve_map() -> HidReportMap:
    """Verified fallback map for Jabra Evolve 20 / 30 (0x0b0e)."""
    inputs = {
        "vol_down": BitFieldLocation(report_id=0x01, bit_offset=0, bit_size=1),
        "vol_up": BitFieldLocation(report_id=0x01, bit_offset=1, bit_size=1),
        "hook_switch": BitFieldLocation(report_id=0x02, bit_offset=0, bit_size=1),
        "phone_mute": BitFieldLocation(report_id=0x02, bit_offset=1, bit_size=1),
        "flash": BitFieldLocation(report_id=0x02, bit_offset=2, bit_size=1),
    }
    leds = {
        "off_hook": BitFieldLocation(report_id=0x02, bit_offset=0, bit_size=1),
        "mute": BitFieldLocation(report_id=0x02, bit_offset=1, bit_size=1),
        "ring": BitFieldLocation(report_id=0x02, bit_offset=2, bit_size=1),
    }
    return HidReportMap(
        inputs=inputs,
        leds=dict(leds),
        std_leds=dict(leds),
        input_report_bits={0x01: 16, 0x02: 16},
        output_report_bits={0x02: 16},
        input_bindings=list(inputs.items()),
    )


def parse_hid_report_descriptor(desc: bytes) -> HidReportMap:
    """Parse a binary USB HID Report Descriptor into a HidReportMap."""
    if not desc:
        return default_jabra_evolve_map()

    rmap = HidReportMap()

    # Global state
    usage_page = 0
    report_size = 0
    report_count = 0
    report_id = 0
    global_stack: List[Tuple[int, int, int, int]] = []

    # Local state (cleared after each Main item)
    usages: List[Tuple[int, int]] = []
    usage_min: int | None = None
    usage_max: int | None = None
    local_usage_page: int | None = None

    def clear_local() -> None:
        nonlocal usages, usage_min, usage_max, local_usage_page
        usages = []
        usage_min = None
        usage_max = None
        local_usage_page = None

    idx = 0
    n = len(desc)
    while idx < n:
        prefix = desc[idx]
        idx += 1

        if prefix == 0xFE:
            if idx + 2 > n:
                break
            data_len = desc[idx]
            idx += 2 + data_len
            continue

        size_code = prefix & 0x03
        data_len = 4 if size_code == 3 else size_code
        item_type = (prefix >> 2) & 0x03
        tag = (prefix >> 4) & 0x0F

        if idx + data_len > n:
            break
        raw_val = desc[idx : idx + data_len]
        idx += data_len
        uval = int.from_bytes(raw_val, "little", signed=False) if data_len else 0

        if item_type == 1:  # Global
            if tag == 0x0:
                usage_page = uval
            elif tag == 0x7:
                report_size = uval
            elif tag == 0x8:
                report_id = uval
            elif tag == 0x9:
                report_count = uval
            elif tag == 0xA:
                global_stack.append((usage_page, report_size, report_count, report_id))
            elif tag == 0xB and global_stack:
                usage_page, report_size, report_count, report_id = global_stack.pop()

        elif item_type == 2:  # Local
            if tag == 0x0:  # Usage
                if data_len == 4:
                    up = (uval >> 16) & 0xFFFF
                    u = uval & 0xFFFF
                else:
                    up = usage_page
                    u = uval
                usages.append((up, u))
            elif tag == 0x1:  # Usage Minimum
                if data_len == 4:
                    local_usage_page = (uval >> 16) & 0xFFFF
                    usage_min = uval & 0xFFFF
                else:
                    local_usage_page = usage_page
                    usage_min = uval
            elif tag == 0x2:  # Usage Maximum
                if data_len == 4:
                    local_usage_page = (uval >> 16) & 0xFFFF
                    usage_max = uval & 0xFFFF
                else:
                    local_usage_page = usage_page
                    usage_max = uval

        elif item_type == 0:  # Main
            if tag in (0x8, 0x9):  # Input (0x8) or Output (0x9)
                is_input = tag == 0x8
                is_const = bool(uval & 0x01)
                is_variable = bool(uval & 0x02)
                is_relative = bool(uval & 0x04)

                bits_dict = rmap.input_report_bits if is_input else rmap.output_report_bits
                start_bit = bits_dict.get(report_id, 0)

                expanded: List[Tuple[int, int]] = list(usages)
                if not expanded and usage_min is not None and usage_max is not None and usage_max >= usage_min:
                    up = local_usage_page if local_usage_page is not None else usage_page
                    expanded = [(up, u) for u in range(usage_min, usage_max + 1)]

                if not is_input and any(up == UP_GN_PROTOCOL and u == 0x01 for up, u in expanded):
                    rmap.gnp_report_id = report_id

                allow_vendor_const = is_input and bool(expanded) and any(
                    up in VENDOR_INPUT_PAGES for up, _ in expanded
                )
                if (not is_const or allow_vendor_const) and is_variable and report_size > 0 and report_count > 0:
                    for field_idx in range(report_count):
                        if not expanded:
                            break
                        up_u = expanded[field_idx] if field_idx < len(expanded) else expanded[-1]
                        bit_pos = start_bit + field_idx * report_size
                        if is_input and up_u in INPUT_USAGE_NAMES:
                            name = INPUT_USAGE_NAMES[up_u]
                            loc = BitFieldLocation(
                                report_id=report_id,
                                bit_offset=bit_pos,
                                bit_size=report_size,
                                is_relative=is_relative,
                            )
                            rmap.input_bindings.append((name, loc))
                            if name not in rmap.inputs:
                                rmap.inputs[name] = loc
                        elif not is_input and up_u in OUTPUT_LED_NAMES:
                            name = OUTPUT_LED_NAMES[up_u]
                            loc = BitFieldLocation(
                                report_id=report_id,
                                bit_offset=bit_pos,
                                bit_size=report_size,
                                is_relative=is_relative,
                            )
                            if up_u[0] == UP_GN_LEDS:
                                if name not in rmap.gn_leds:
                                    rmap.gn_leds[name] = loc
                            else:
                                if name not in rmap.std_leds:
                                    rmap.std_leds[name] = loc
                            if name not in rmap.leds:
                                rmap.leds[name] = loc

                bits_dict[report_id] = start_bit + report_size * report_count
            clear_local()

    if not rmap.inputs:
        return default_jabra_evolve_map()
    return rmap
