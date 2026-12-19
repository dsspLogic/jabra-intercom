"""Automatic discovery & deterministic pairing of 2 identical Jabra USB headsets.

Pairs each headset's ALSA audio card (`plughw:X,0`), `/dev/hidrawY` node
(including its binary HID report descriptor), and `/dev/input/eventZ` node by
resolving their shared physical USB parent directory in `/sys`.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

LOG = logging.getLogger("funkspiel.usb")

JABRA_VENDOR_ID = "0b0e"


@dataclass
class UsbHeadsetDevice:
    """Represents one physical composite USB headset (Audio + HID + Input)."""

    usb_sys_path: str
    usb_port: str
    vendor_id: str
    product_id: str
    product_name: str
    serial: str
    alsa_card_index: int
    alsa_id: str
    hidraw_path: Optional[str] = None
    hid_descriptor: bytes = b""
    evdev_paths: List[str] = field(default_factory=list)

    @property
    def alsa_pcm_device(self) -> str:
        """ALSA device string with automatic rate/channel conversion."""
        return f"plughw:{self.alsa_card_index},0"

    @property
    def display_label(self) -> str:
        ser = f" [SN:{self.serial}]" if self.serial else ""
        return f"{self.product_name} (Port {self.usb_port}, card {self.alsa_card_index}){ser}"


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _find_usb_device_root(sys_node_path: str) -> Optional[str]:
    """Walk parent directories of a resolved sysfs path until `idVendor` exists."""
    try:
        cur = os.path.realpath(sys_node_path)
    except OSError:
        return None

    for _ in range(10):
        if not cur or cur == "/":
            return None
        if os.path.isfile(os.path.join(cur, "idVendor")) and os.path.isfile(
            os.path.join(cur, "idProduct")
        ):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return None


def discover_usb_headsets(
    sys_root: str = "/sys",
    dev_root: str = "/dev",
    prefer_jabra_only: bool = False,
    headset1_pin: str = "",
    headset2_pin: str = "",
) -> List[UsbHeadsetDevice]:
    """Discover USB headsets and pair their ALSA, hidraw, and evdev interfaces.

    Args:
        sys_root: Root of sysfs (default `/sys`, overridable for unit tests).
        dev_root: Root of devfs (default `/dev`, overridable for unit tests).
        prefer_jabra_only: If True, only return GN Audio / Jabra (`0b0e`) devices.
        headset1_pin: Optional USB serial or port substring to pin as Headset 1.
        headset2_pin: Optional USB serial or port substring to pin as Headset 2.

    Returns:
        Ordered list of discovered USB headsets (index 0 = Headset 1, index 1 = Headset 2).
    """
    sound_class = os.path.join(sys_root, "class", "sound")
    by_usb_root: Dict[str, UsbHeadsetDevice] = {}

    if os.path.isdir(sound_class):
        for entry in sorted(os.listdir(sound_class)):
            if not entry.startswith("card"):
                continue
            suffix = entry[4:]
            if not suffix.isdigit():
                continue
            card_idx = int(suffix)
            card_dir = os.path.join(sound_class, entry)
            dev_link = os.path.join(card_dir, "device")
            if not os.path.exists(dev_link):
                continue

            usb_root = _find_usb_device_root(dev_link)
            if not usb_root:
                continue

            vid = _read_text(os.path.join(usb_root, "idVendor")).lower()
            pid = _read_text(os.path.join(usb_root, "idProduct")).lower()
            if prefer_jabra_only and vid != JABRA_VENDOR_ID:
                continue

            product_name = (
                _read_text(os.path.join(usb_root, "product"))
                or _read_text(os.path.join(card_dir, "id"))
                or f"USB Headset {vid}:{pid}"
            )
            serial = _read_text(os.path.join(usb_root, "serial"))
            alsa_id = _read_text(os.path.join(card_dir, "id")) or f"card{card_idx}"
            usb_port = os.path.basename(usb_root)

            by_usb_root[usb_root] = UsbHeadsetDevice(
                usb_sys_path=usb_root,
                usb_port=usb_port,
                vendor_id=vid,
                product_id=pid,
                product_name=product_name,
                serial=serial,
                alsa_card_index=card_idx,
                alsa_id=alsa_id,
            )

    if not by_usb_root:
        return []

    # Pair hidraw nodes by shared physical USB root
    hidraw_class = os.path.join(sys_root, "class", "hidraw")
    if os.path.isdir(hidraw_class):
        for entry in sorted(os.listdir(hidraw_class)):
            if not entry.startswith("hidraw"):
                continue
            h_dir = os.path.join(hidraw_class, entry)
            dev_link = os.path.join(h_dir, "device")
            usb_root = _find_usb_device_root(dev_link)
            if usb_root and usb_root in by_usb_root:
                dev_node = os.path.join(dev_root, entry)
                desc_bytes = _read_bytes(os.path.join(dev_link, "report_descriptor"))
                hs = by_usb_root[usb_root]
                if hs.hidraw_path is None:
                    hs.hidraw_path = dev_node
                    hs.hid_descriptor = desc_bytes

    # Pair evdev input nodes by shared physical USB root
    input_class = os.path.join(sys_root, "class", "input")
    if os.path.isdir(input_class):
        for entry in sorted(os.listdir(input_class)):
            if not entry.startswith("event"):
                continue
            e_dir = os.path.join(input_class, entry)
            dev_link = os.path.join(e_dir, "device")
            usb_root = _find_usb_device_root(dev_link)
            if usb_root and usb_root in by_usb_root:
                dev_node = os.path.join(dev_root, "input", entry)
                by_usb_root[usb_root].evdev_paths.append(dev_node)

    all_devices = list(by_usb_root.values())

    # Prioritize genuine Jabra (0b0e) devices first, then deterministic serial/port sort
    jabra_devices = [d for d in all_devices if d.vendor_id == JABRA_VENDOR_ID]
    other_devices = [d for d in all_devices if d.vendor_id != JABRA_VENDOR_ID]

    def sort_key(d: UsbHeadsetDevice) -> tuple:
        return (d.usb_port, d.serial, d.alsa_card_index)

    ordered = sorted(jabra_devices, key=sort_key) + sorted(other_devices, key=sort_key)
    return _apply_pins(ordered, headset1_pin, headset2_pin)


def _matches_pin(dev: UsbHeadsetDevice, pin: str) -> bool:
    if not pin:
        return False
    p = pin.strip().lower()
    return (
        (bool(dev.serial) and p == dev.serial.lower())
        or p == dev.usb_port.lower()
        or p in dev.usb_sys_path.lower()
    )


def _apply_pins(
    devices: List[UsbHeadsetDevice], pin1: str, pin2: str
) -> List[UsbHeadsetDevice]:
    if len(devices) < 2 or (not pin1 and not pin2):
        return devices

    remaining = list(devices)
    slot1: Optional[UsbHeadsetDevice] = None
    slot2: Optional[UsbHeadsetDevice] = None

    if pin1:
        for d in remaining:
            if _matches_pin(d, pin1):
                slot1 = d
                remaining.remove(d)
                break
    if pin2:
        for d in remaining:
            if _matches_pin(d, pin2):
                slot2 = d
                remaining.remove(d)
                break

    result: List[UsbHeadsetDevice] = []
    if slot1:
        result.append(slot1)
    elif remaining:
        result.append(remaining.pop(0))

    if slot2:
        result.append(slot2)
    elif remaining:
        result.append(remaining.pop(0))

    result.extend(remaining)
    return result


def configure_safe_alsa_mixer(
    card_index: int, playback_percent: int = 75, capture_percent: int = 85
) -> None:
    """Set safe hardware ALSA mixer levels and unmute Speaker/PCM & Mic on a Jabra card."""
    for ctl in ("PCM", "Speaker", "Headphone", "Headset"):
        subprocess.run(
            ["amixer", "-c", str(card_index), "-q", "sset", ctl, f"{playback_percent}%", "unmute"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    for ctl in ("Mic", "Capture", "Headset"):
        subprocess.run(
            ["amixer", "-c", str(card_index), "-q", "sset", ctl, f"{capture_percent}%", "cap", "unmute"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
