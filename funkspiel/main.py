#!/usr/bin/python3
"""Main daemon for Jabra Funkspiel (2x Portable Pi Zero 2 W Beltpacks or Dual-USB).

In `portable` mode (default):
- Each person carries their own Raspberry Pi Zero 2 W + Mini-Powerbank + 1 Jabra HSC016.
- Unit 1 (`--role papa`, slot 0) and Unit 2 (`--role kind`, slot 1 with PeakStop hearing
  protection) automatically discover each other over Wi-Fi (Home WLAN or Direct Hotspot)
  and stream low-latency voice + synchronized sirens, LEDs, and German sound riddles.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal as os_signal
import subprocess
import sys
import threading
from typing import Dict, List, Optional

from .audio_engine import IntercomAudioEngine
from .game_logic import FunkspielController
from .jabra_controller import JabraPuckController
from .net_link import DEFAULT_UDP_PORT, WirelessIntercomLink
from .usb_discovery import UsbHeadsetDevice, discover_usb_headsets
from .web_ui import WebSoundboardServer

LOG = logging.getLogger("funkspiel.main")


def load_config(path: str) -> Dict[str, object]:
    defaults: Dict[str, object] = {
        "topology": "portable",
        "role": "papa",
        "player_names": ["Papa", "Tochter"],
        "intercom_mode": "open",
        "headset1_volume": 0.78,
        "headset2_volume": 0.58,
        "kid_safe_max_volume": 0.70,
        "walkie_talkie_color": True,
        "prefer_jabra_only": False,
        "headset1_pin": "",
        "headset2_pin": "",
        "udp_port": DEFAULT_UDP_PORT,
        "peer_host": "",
        "peer_port": DEFAULT_UDP_PORT,
        "web_host": "0.0.0.0",
        "web_port": 8080,
    }
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                defaults.update(loaded)
        except Exception as exc:
            LOG.warning("Could not parse config %s: %s", path, exc)
    return defaults


def release_desktop_pulse_jabra_cards() -> None:
    """If running on a desktop OS with PipeWire/PulseAudio, release Jabra cards to ALSA."""
    try:
        res = subprocess.run(
            ["pactl", "list", "short", "cards"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode != 0:
            return
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and any(k in parts[1].lower() for k in ("jabra", "gn_", "0b0e")):
                subprocess.run(
                    ["pactl", "set-card-profile", parts[1], "off"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    check=False,
                )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass


class FunkspielDaemon:
    """Supervises USB hotplug discovery, audio routing, wireless UDP link, and Web UI."""

    def __init__(
        self,
        config: Dict[str, object],
        assets_dir: str,
        simulate: bool = False,
        enable_web: bool = True,
    ) -> None:
        self.config = config
        self.simulate = simulate
        self.enable_web = enable_web

        self.topology = str(config.get("topology", "portable")).lower()
        role_str = str(config.get("role", "papa")).lower()
        self.local_slot: Optional[int] = (
            (1 if role_str in ("kind", "tochter", "child", "2", "unit2") else 0)
            if self.topology == "portable"
            else None
        )

        names_raw = config.get("player_names", ["Papa", "Tochter"])
        names = (
            [str(names_raw[0]), str(names_raw[1])]
            if isinstance(names_raw, list) and len(names_raw) >= 2
            else ["Papa", "Tochter"]
        )

        self.net_link: Optional[WirelessIntercomLink] = None
        if self.local_slot is not None:
            self.net_link = WirelessIntercomLink(
                local_slot=self.local_slot,
                unit_name=names[self.local_slot],
                udp_port=int(config.get("udp_port", DEFAULT_UDP_PORT)),
                peer_host=str(config.get("peer_host", "")),
                peer_port=int(config.get("peer_port", DEFAULT_UDP_PORT)),
                enable_broadcast=bool(config.get("enable_broadcast", True)),
            )

        self.audio = IntercomAudioEngine(
            assets_dir=assets_dir,
            simulate=simulate,
            kid_safe_max_volume=float(config.get("kid_safe_max_volume", 0.70)),
            local_slot=self.local_slot,
            net_link=self.net_link,
        )
        self.audio.walkie_talkie_color = bool(config.get("walkie_talkie_color", True))
        self.audio.set_volume(0, float(config.get("headset1_volume", 0.78)))
        self.audio.set_volume(1, float(config.get("headset2_volume", 0.58)))
        self.audio.on_slot_error = self._on_audio_slot_error

        self.game = FunkspielController(
            audio=self.audio,
            player_names=names,
            initial_mode=str(config.get("intercom_mode", "open")),
            local_slot=self.local_slot,
            net_link=self.net_link,
        )

        self.web: Optional[WebSoundboardServer] = None
        if enable_web:
            self.web = WebSoundboardServer(
                game=self.game,
                host=str(config.get("web_host", "0.0.0.0")),
                port=int(config.get("web_port", 8080)),
            )

        self._stop_event = threading.Event()
        self._bound_usb_paths: List[Optional[str]] = [None, None]
        self._pucks: List[Optional[JabraPuckController]] = [None, None]
        self._announced_both_ready = False

    def _on_audio_slot_error(self, slot: int, err: str) -> None:
        LOG.info("Slot %d disconnected (%s) – waiting for hotplug...", slot, err)
        self._teardown_slot(slot)

    def _teardown_slot(self, slot: int) -> None:
        if self._pucks[slot] is not None:
            self._pucks[slot].stop()
            self._pucks[slot] = None
        self.game.attach_puck(slot, None)
        self.audio.unbind_slot(slot)
        self._bound_usb_paths[slot] = None
        self._announced_both_ready = False

    def start(self) -> None:
        self._stop_event.clear()
        self.audio.start()
        if self.net_link is not None:
            self.net_link.start()
        if self.web is not None:
            self.web.start()

        if self.simulate:
            slots = [self.local_slot] if self.local_slot is not None else [0, 1]
            for slot in slots:
                sim_dev = UsbHeadsetDevice(
                    usb_sys_path=f"/sim/usb/1-1.{slot + 2}",
                    usb_port=f"1-1.{slot + 2}",
                    vendor_id="0b0e",
                    product_id="0314",
                    product_name="Jabra EVOLVE 20 MS (HSC016 Sim)",
                    serial=f"SIM000{slot + 1}",
                    alsa_card_index=slot + 1,
                    alsa_id=f"Jabra{slot + 1}",
                )
                self.audio.bind_slot(slot, sim_dev)
            LOG.info(
                "Running in --simulate mode (topology=%s, local_slot=%s).",
                self.topology,
                self.local_slot,
            )
            return

        release_desktop_pulse_jabra_cards()
        self.poll_usb_once()

    def poll_usb_once(self) -> None:
        """Check connected USB headset(s) and bind local slot(s)."""
        if self.simulate:
            return

        found = discover_usb_headsets(
            prefer_jabra_only=bool(self.config.get("prefer_jabra_only", False)),
            headset1_pin=str(self.config.get("headset1_pin", "")),
            headset2_pin=str(self.config.get("headset2_pin", "")),
        )

        if self.local_slot is not None:
            # Portable beltpack: bind first connected USB headset to our unit's role slot!
            slot = self.local_slot
            dev = found[0] if found else None
            cur_path = self._bound_usb_paths[slot]
            if dev is None:
                if cur_path is not None:
                    LOG.info("Beltpack USB headset unplugged.")
                    self._teardown_slot(slot)
                return
            if cur_path == dev.usb_sys_path and self.audio.devices[slot] is not None:
                return
            self._teardown_slot(slot)
            release_desktop_pulse_jabra_cards()
            LOG.info(
                "Beltpack (%s) binding Jabra headset -> %s",
                self.game.player_names[slot],
                dev.display_label,
            )
            if self.audio.bind_slot(slot, dev):
                puck = JabraPuckController(
                    slot=slot,
                    device=dev,
                    on_button=self.game.handle_puck_button,
                    grab_volume_keys=True,
                    initial_mode=self.audio.intercom_mode,
                )
                puck.start()
                self._pucks[slot] = puck
                self.game.attach_puck(slot, puck)
                self._bound_usb_paths[slot] = dev.usb_sys_path
                self.audio.play_clip(
                    "voices/headset_connected.wav", tag=f"conn_{slot}", slots=(slot,), gain=0.80
                )
            return

        # Classic Dual-USB on 1 stationary Pi
        selected: List[Optional[UsbHeadsetDevice]] = [
            found[0] if len(found) >= 1 else None,
            found[1] if len(found) >= 2 else None,
        ]
        newly_bound: List[int] = []
        for slot in (0, 1):
            dev = selected[slot]
            cur_path = self._bound_usb_paths[slot]
            if dev is None:
                if cur_path is not None:
                    self._teardown_slot(slot)
                continue
            if cur_path == dev.usb_sys_path and self.audio.devices[slot] is not None:
                continue
            self._teardown_slot(slot)
            release_desktop_pulse_jabra_cards()
            if self.audio.bind_slot(slot, dev):
                puck = JabraPuckController(
                    slot=slot,
                    device=dev,
                    on_button=self.game.handle_puck_button,
                    grab_volume_keys=True,
                    initial_mode=self.audio.intercom_mode,
                )
                puck.start()
                self._pucks[slot] = puck
                self.game.attach_puck(slot, puck)
                self._bound_usb_paths[slot] = dev.usb_sys_path
                newly_bound.append(slot)

        if (
            self._bound_usb_paths[0] is not None
            and self._bound_usb_paths[1] is not None
            and not self._announced_both_ready
        ):
            self._announced_both_ready = True
            self.audio.play_clip("voices/ready.wav", tag="startup", slots=(0, 1), gain=0.82)
            for p in self._pucks:
                if p is not None:
                    p.flash_ring_leds(1.5)
        else:
            for s in newly_bound:
                self.audio.play_clip(
                    "voices/headset_connected.wav", tag=f"conn_{s}", slots=(s,), gain=0.80
                )

    def run_forever(self) -> None:
        self.start()
        try:
            while not self._stop_event.wait(timeout=1.5):
                self.poll_usb_once()
        finally:
            self.stop()

    def stop(self) -> None:
        self._stop_event.set()
        if self.web is not None:
            self.web.stop()
        if self.net_link is not None:
            self.net_link.stop()
        for s in (0, 1):
            self._teardown_slot(s)
        self.audio.stop()


def main() -> None:
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    parser = argparse.ArgumentParser(description="Jabra Funkspiel – Tragbares Intercom & Soundboard")
    parser.add_argument("--config", default=os.path.join(root_dir, "config.json"))
    parser.add_argument("--assets-dir", default=os.path.join(root_dir, "assets"))
    parser.add_argument(
        "--topology",
        choices=["portable", "dual-usb"],
        default="",
        help="portable = 2x Pi Zero 2 W beltpacks over Wi-Fi; dual-usb = 2 headsets on 1 Pi",
    )
    parser.add_argument(
        "--role",
        choices=["papa", "kind"],
        default="",
        help="Role of this portable unit: papa (Unit 1) or kind (Unit 2 with hearing protection)",
    )
    parser.add_argument("--udp-port", type=int, default=0, help="UDP intercom port (default 50054)")
    parser.add_argument("--peer-host", default="", help="Optional direct IP of partner beltpack")
    parser.add_argument("--peer-port", type=int, default=0, help="Optional UDP port of partner")
    parser.add_argument("--simulate", action="store_true", help="Simulate hardware headset")
    parser.add_argument("--no-web", action="store_true", help="Disable optional web soundboard")
    parser.add_argument("--port", type=int, default=0, help="Override web UI port (default 8080)")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    cfg = load_config(args.config)
    if args.topology:
        cfg["topology"] = args.topology
    if args.role:
        cfg["role"] = args.role
    if args.udp_port > 0:
        cfg["udp_port"] = args.udp_port
    if args.peer_host:
        cfg["peer_host"] = args.peer_host
    if args.peer_port > 0:
        cfg["peer_port"] = args.peer_port
    if args.port > 0:
        cfg["web_port"] = args.port

    daemon = FunkspielDaemon(
        config=cfg,
        assets_dir=args.assets_dir,
        simulate=args.simulate,
        enable_web=not args.no_web,
    )

    def _sig_handler(signum: int, _frame: object) -> None:
        LOG.info("Signal %d received, shutting down cleanly...", signum)
        daemon._stop_event.set()

    os_signal.signal(os_signal.SIGINT, _sig_handler)
    os_signal.signal(os_signal.SIGTERM, _sig_handler)

    daemon.run_forever()


if __name__ == "__main__":
    sys.exit(main() or 0)
