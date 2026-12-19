"""Jabra HSC016 inline USB puck button & LED controller (`hidraw` + `evdev`).

Reads all physical buttons on the round Jabra Evolve 20 controller:
- Center Call button (short press, double press, long hold, raw down/up for PTT)
- '+' button (mapped to kid-friendly sound effects; grabbed so OS volume stays safe!)
- '-' button (mapped to voice changer cycling; grabbed so OS volume stays safe!)
- Mute / Teams button (mapped to interactive voice riddle / dispatch)

Also drives the green (Off-Hook / Ring) and red (Mute) status LEDs on the puck.
"""

from __future__ import annotations

import logging
import os
import select
import threading
import time
from typing import Callable, Dict, List, Optional

from .hid_descriptor import HidReportMap, parse_hid_report_descriptor
from .usb_discovery import UsbHeadsetDevice

LOG = logging.getLogger("funkspiel.controller")

try:
    import evdev
    from evdev import ecodes
except ImportError:  # pragma: no cover
    evdev = None  # type: ignore
    ecodes = None  # type: ignore

# Button event callback signature: (slot_index: int, event_name: str) -> None
ButtonCallback = Callable[[int, str], None]


class JabraPuckController:
    """Monitors buttons and controls LEDs for one physical Jabra HSC016 USB puck."""

    LONG_PRESS_SEC = 0.55
    DOUBLE_CLICK_SEC = 0.36
    DEDUP_WINDOW_SEC = 0.08

    def __init__(
        self,
        slot: int,
        device: UsbHeadsetDevice,
        on_button: ButtonCallback,
        grab_volume_keys: bool = True,
    ) -> None:
        self.slot = slot
        self.device = device
        self.on_button = on_button
        self.grab_volume_keys = grab_volume_keys
        self.report_map: HidReportMap = parse_hid_report_descriptor(device.hid_descriptor)

        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._hidraw_fd: Optional[int] = None
        self._hid_write_lock = threading.Lock()

        # Button state tracking
        self._state_lock = threading.Lock()
        self._hook_pressed = False
        self._hook_down_ts = 0.0
        self._hook_long_fired = False
        self._pending_single_timer: Optional[threading.Timer] = None
        self._last_tap_ts = 0.0
        self._last_button_ts: Dict[str, float] = {}
        self._prev_hid_states: Dict[str, int] = {}

        # LED animation state
        self._led_state: Dict[str, bool] = {"off_hook": False, "ring": False, "mute": False}
        self._led_anim_token = 0

    def start(self) -> None:
        """Open hidraw + evdev nodes and spawn reader threads."""
        self._stop_event.clear()

        if self.device.hidraw_path and os.path.exists(self.device.hidraw_path):
            t_hid = threading.Thread(
                target=self._hidraw_loop,
                name=f"jabra-hidraw-{self.slot}",
                daemon=True,
            )
            self._threads.append(t_hid)
            t_hid.start()
        else:
            LOG.info("Slot %d: no hidraw node (%s)", self.slot, self.device.hidraw_path)

        if evdev is not None and self.device.evdev_paths:
            for idx, ev_path in enumerate(self.device.evdev_paths):
                if os.path.exists(ev_path):
                    t_ev = threading.Thread(
                        target=self._evdev_loop,
                        args=(ev_path,),
                        name=f"jabra-evdev-{self.slot}-{idx}",
                        daemon=True,
                    )
                    self._threads.append(t_ev)
                    t_ev.start()

    def stop(self) -> None:
        """Stop reader threads and turn off puck LEDs cleanly."""
        self._stop_event.set()
        if self._pending_single_timer is not None:
            self._pending_single_timer.cancel()
        self.set_leds(off_hook=False, ring=False, mute=False)
        for t in self._threads:
            t.join(timeout=0.5)
        self._threads.clear()
        with self._hid_write_lock:
            if self._hidraw_fd is not None:
                try:
                    os.close(self._hidraw_fd)
                except OSError:
                    pass
                self._hidraw_fd = None

    # ------------------------------------------------------------------
    # LED control & playful police/ring animations on the Jabra puck
    # ------------------------------------------------------------------

    def set_leds(
        self,
        off_hook: Optional[bool] = None,
        ring: Optional[bool] = None,
        mute: Optional[bool] = None,
    ) -> None:
        """Update green (off_hook / ring) and red (mute) LEDs on the Jabra puck."""
        if off_hook is not None:
            self._led_state["off_hook"] = off_hook
        if ring is not None:
            self._led_state["ring"] = ring
        if mute is not None:
            self._led_state["mute"] = mute

        packets = self.report_map.build_led_reports(self._led_state)
        with self._hid_write_lock:
            if self._hidraw_fd is None:
                return
            for pkt in packets:
                try:
                    os.write(self._hidraw_fd, pkt)
                except OSError:
                    pass

    def flash_police_leds(self, duration_sec: float = 2.4) -> None:
        """Alternate green and red LEDs on the round Jabra puck like police lights!"""
        self._led_anim_token += 1
        token = self._led_anim_token

        def _worker() -> None:
            end_t = time.monotonic() + duration_sec
            toggle = False
            while not self._stop_event.is_set() and time.monotonic() < end_t:
                if self._led_anim_token != token:
                    return
                toggle = not toggle
                self.set_leds(off_hook=toggle, ring=toggle, mute=not toggle)
                time.sleep(0.16)
            if self._led_anim_token == token:
                self.set_leds(off_hook=False, ring=False, mute=False)

        threading.Thread(target=_worker, daemon=True).start()

    def flash_ring_leds(self, duration_sec: float = 1.4) -> None:
        """Blink the green Call LED for an incoming walkie-talkie call."""
        self._led_anim_token += 1
        token = self._led_anim_token

        def _worker() -> None:
            end_t = time.monotonic() + duration_sec
            toggle = False
            while not self._stop_event.is_set() and time.monotonic() < end_t:
                if self._led_anim_token != token:
                    return
                toggle = not toggle
                self.set_leds(off_hook=False, ring=toggle, mute=False)
                time.sleep(0.18)
            if self._led_anim_token == token:
                self.set_leds(off_hook=False, ring=False, mute=False)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Raw input processing (testable without real hardware devices)
    # ------------------------------------------------------------------

    def process_raw_hid_packet(self, raw: bytes, now: Optional[float] = None) -> None:
        """Decode a raw hidraw packet and emit semantic button events."""
        ts = time.monotonic() if now is None else now
        decoded = self.report_map.decode_input_report(raw)
        if not decoded:
            return

        for name, val in decoded.items():
            prev = self._prev_hid_states.get(name, 0)
            self._prev_hid_states[name] = val
            if val == prev:
                continue

            if name == "hook_switch":
                if val:
                    self._handle_center_down(ts)
                else:
                    self._handle_center_up(ts)
            elif name == "vol_up" and val:
                self._emit_deduped("plus_press", ts)
            elif name == "vol_down" and val:
                self._emit_deduped("minus_press", ts)
            elif name in ("phone_mute", "flash", "redial", "speed_dial") and val:
                self._emit_deduped("aux_press", ts)

    def _handle_center_down(self, ts: float) -> None:
        with self._state_lock:
            if self._hook_pressed:
                return
            self._hook_pressed = True
            self._hook_down_ts = ts
            self._hook_long_fired = False
            if self._pending_single_timer is not None:
                self._pending_single_timer.cancel()
                self._pending_single_timer = None

        self._safe_emit("center_down")

        # Schedule long-hold check while button remains held
        def _check_long() -> None:
            fire = False
            with self._state_lock:
                if self._hook_pressed and not self._hook_long_fired:
                    if time.monotonic() - self._hook_down_ts >= self.LONG_PRESS_SEC - 0.03:
                        self._hook_long_fired = True
                        fire = True
            if fire:
                self._safe_emit("center_long")

        timer = threading.Timer(self.LONG_PRESS_SEC, _check_long)
        timer.daemon = True
        timer.start()

    def _handle_center_up(self, ts: float) -> None:
        emit_double = False
        schedule_single = False
        emit_long = False

        with self._state_lock:
            if not self._hook_pressed:
                return
            self._hook_pressed = False
            held_sec = ts - self._hook_down_ts
            was_long = self._hook_long_fired

            if not was_long and held_sec >= self.LONG_PRESS_SEC:
                self._hook_long_fired = True
                was_long = True
                emit_long = True

            if not was_long:
                if ts - self._last_tap_ts <= self.DOUBLE_CLICK_SEC:
                    self._last_tap_ts = 0.0
                    emit_double = True
                else:
                    self._last_tap_ts = ts
                    schedule_single = True

        self._safe_emit("center_up")
        if emit_long:
            self._safe_emit("center_long")
        elif emit_double:
            self._safe_emit("center_double")
        elif schedule_single:
            def _fire_single() -> None:
                with self._state_lock:
                    self._pending_single_timer = None
                    if self._last_tap_ts == 0.0:
                        return
                    self._last_tap_ts = 0.0
                self._safe_emit("center_short")

            t = threading.Timer(self.DOUBLE_CLICK_SEC, _fire_single)
            t.daemon = True
            with self._state_lock:
                self._pending_single_timer = t
            t.start()

    def _emit_deduped(self, event_name: str, ts: float) -> None:
        with self._state_lock:
            last = self._last_button_ts.get(event_name, -999.0)
            if ts - last < self.DEDUP_WINDOW_SEC:
                return
            self._last_button_ts[event_name] = ts
        self._safe_emit(event_name)

    def _safe_emit(self, event_name: str) -> None:
        try:
            self.on_button(self.slot, event_name)
        except Exception:  # pragma: no cover
            LOG.exception("Error in button callback (%d, %s)", self.slot, event_name)

    # ------------------------------------------------------------------
    # Background OS reader loops
    # ------------------------------------------------------------------

    def _hidraw_loop(self) -> None:
        path = self.device.hidraw_path
        if not path:
            return
        fd: Optional[int] = None
        try:
            try:
                fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            except PermissionError:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                LOG.warning("Opened %s read-only (install udev rule for LED support)", path)

            with self._hid_write_lock:
                self._hidraw_fd = fd

            # Greeting flash on puck connect
            self.flash_ring_leds(0.7)

            while not self._stop_event.is_set():
                rlist, _, _ = select.select([fd], [], [], 0.25)
                if not rlist:
                    continue
                try:
                    data = os.read(fd, 64)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not data:
                    break
                self.process_raw_hid_packet(data)
        except OSError as exc:
            LOG.warning("Slot %d hidraw (%s) unavailable: %s", self.slot, path, exc)
        finally:
            with self._hid_write_lock:
                if self._hidraw_fd == fd and fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    self._hidraw_fd = None

    def _evdev_loop(self, ev_path: str) -> None:
        if evdev is None or ecodes is None:
            return
        dev = None
        grabbed = False
        try:
            dev = evdev.InputDevice(ev_path)
            if self.grab_volume_keys:
                try:
                    dev.grab()
                    grabbed = True
                except OSError:
                    LOG.debug("Could not EVIOCGRAB %s", ev_path)

            while not self._stop_event.is_set():
                rlist, _, _ = select.select([dev.fd], [], [], 0.25)
                if not rlist:
                    continue
                for event in dev.read():
                    if event.type != ecodes.EV_KEY:
                        continue
                    now = time.monotonic()
                    code = event.code
                    val = event.value  # 1 = press, 0 = release, 2 = hold
                    if code == ecodes.KEY_VOLUMEUP and val == 1:
                        self._emit_deduped("plus_press", now)
                    elif code == ecodes.KEY_VOLUMEDOWN and val == 1:
                        self._emit_deduped("minus_press", now)
                    elif code in (
                        ecodes.KEY_MICMUTE,
                        ecodes.KEY_MUTE,
                        getattr(ecodes, "BTN_6", 262),
                    ) and val == 1:
                        self._emit_deduped("aux_press", now)
                    elif code in (ecodes.KEY_PHONE, getattr(ecodes, "KEY_PICKUP_PHONE", 445)):
                        if val == 1:
                            self._handle_center_down(now)
                        elif val == 0:
                            self._handle_center_up(now)
        except OSError as exc:
            LOG.warning("Slot %d evdev (%s) closed: %s", self.slot, ev_path, exc)
        finally:
            if dev is not None:
                if grabbed:
                    try:
                        dev.ungrab()
                    except OSError:
                        pass
                try:
                    dev.close()
                except OSError:
                    pass
