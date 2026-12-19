#!/usr/bin/python3
"""Live hardware diagnosis & headset identifier for 2 Jabra HSC016 USB headsets.

Run this on your Raspberry Pi / Mini-PC after plugging in both Jabra headsets:
  python3 tools/diagnose_jabra.py

It prints both USB ports, serial numbers, ALSA cards, hidraw/evdev nodes,
flashes the puck LEDs, plays an identification greeting in each headset so you
can stick a sticker on your daughter's headset, and shows live button presses.
"""

from __future__ import annotations

import os
import sys
import time

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from funkspiel.hid_descriptor import parse_hid_report_descriptor
from funkspiel.jabra_controller import JabraPuckController
from funkspiel.usb_discovery import discover_usb_headsets


def main() -> int:
    print("=" * 68)
    print(" Jabra Funkspiel – Hardware-Diagnose & Headset-Zuordnung")
    print("=" * 68)

    devices = discover_usb_headsets()
    if not devices:
        print("\n[!] Keine USB-Headsets gefunden!")
        print("    Bitte stecke beide Jabra Evolve 20 (HSC016) per USB ein")
        print("    und prüfe ggf. mit `lsusb` und `aplay -l`.")
        return 1

    print(f"\nGefundene USB-Headsets: {len(devices)}\n")
    for idx, dev in enumerate(devices[:2]):
        role = "Slot 1 (Papa / Erwachsener)" if idx == 0 else "Slot 2 (Tochter – mit Kinder-Gehörschutz)"
        rmap = parse_hid_report_descriptor(dev.hid_descriptor)
        print(f"--- Headset {idx + 1}: {role} ---")
        print(f"  Modell      : {dev.product_name} (VID:PID = {dev.vendor_id}:{dev.product_id})")
        print(f"  USB-Port    : {dev.usb_port}")
        print(f"  Seriennr.   : {dev.serial or '(keine Seriennummer gemeldet)'}")
        print(f"  ALSA-Audio  : {dev.alsa_pcm_device} ({dev.alsa_id})")
        print(f"  HID-Knoten  : {dev.hidraw_path or '(nicht gefunden – udev-Regel prüfen)'}")
        print(f"  Evdev-Input : {', '.join(dev.evdev_paths) or '(keine)'}")
        print(f"  HID-Tasten  : {', '.join(sorted(rmap.inputs.keys()))}")
        print(f"  HID-LEDs    : {', '.join(sorted(rmap.leds.keys()))}")
        print()

    if len(devices) >= 2 and devices[1].serial:
        print("Tipp: Klebe einen Aufkleber (z. B. Stern ⭐) auf Headset 2 für deine Tochter")
        print(f'      und trage in config.json `"headset2_pin": "{devices[1].serial}"` ein.')
        print("      Dann erkennt der Raspberry Pi ihr Headset immer, egal an welchem USB-Port!\n")

    print("Starte 15-Sekunden Live-Tastentest (drücke Mitte, +, - oder Stumm an den Kabeln)...")
    controllers = []

    def _on_btn(slot: int, ev: str) -> None:
        print(f"  -> [Headset {slot + 1}] Taste erkannt: {ev}")

    for idx, dev in enumerate(devices[:2]):
        c = JabraPuckController(slot=idx, device=dev, on_button=_on_btn, grab_volume_keys=False)
        c.start()
        if idx == 0:
            c.flash_ring_leds(1.5)
        else:
            c.flash_police_leds(2.0)
        controllers.append(c)

    try:
        time.sleep(15.0)
    except KeyboardInterrupt:
        pass
    finally:
        for c in controllers:
            c.stop()

    print("\nDiagnose beendet.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
