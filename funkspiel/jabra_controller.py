"""Jabra Evolve inline USB puck button & LED controller (`hidraw` + `evdev`).

Supports both Jabra Evolve inline puck variants:
1. 4-button rim puck (`Jabra EVOLVE 20 MS` `0b0e:0300` / `ENC010` with stateful USB
   HID Telephony on Standard Report `0x02` or Jabra `GN_TELEPHONY` Report `0x04`):
   - Automatically queries the puck's `CONFIG.preferredSoftphone` over GNP (read-only)
     so `off_hook` is driven on `GN_LED` (`0x04`) or `STD_LED` (`0x02`) matching the
     headset's configured softphone mode!
   - Respects the hardware's ~260 ms hangup teardown cooldown before re-arming
     `off_hook=True` (420 ms timer + 250 ms self-healing loop watchdog), so `📞` and
     `🔇` never get stuck `On-Hook` and double-clicks are never swallowed!
   - Never asserts the `hold` output bit during LED animations (which would otherwise
     put Jabra firmware into Call-On-Hold and lock out `🔇`).
2. Momentary center-button puck (`HSC016` / `evdev` `KEY_PHONE`):
   - Raw momentary button down/up, short press, double press, and long hold.
"""

from __future__ import annotations

import logging
import os
import select
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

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

# Jabra `CONFIG.preferredSoftphone` IDs that route Phone Mute & Flash via GN_TELEPHONY (Report 0x04)
GN_TELEPHONY_SOFTPHONE_IDS = frozenset({1, 2, 3, 5, 6, 7, 10, 11, 12})


class JabraPuckController:
    """Monitors buttons and controls LEDs for one physical Jabra USB puck."""

    LONG_PRESS_SEC = 0.55
    DOUBLE_CLICK_SEC = 0.38
    DEDUP_WINDOW_SEC = 0.08
    CROSS_REPORT_HOOK_DEDUP_SEC = 0.04
    HOOK_ECHO_WINDOW_SEC = 0.35
    OFF_HOOK_REARM_DELAY_SEC = 0.43

    def __init__(
        self,
        slot: int,
        device: UsbHeadsetDevice,
        on_button: ButtonCallback,
        grab_volume_keys: bool = True,
        initial_mode: str = "open",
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

        # Intercom & call-state tracking (for stateful Jabra 0b0e:0300 pucks)
        self._intercom_mode = "ptt" if initial_mode == "ptt" else "open"
        self._ptt_active = False
        self._base_off_hook = bool(
            self.report_map.uses_telephony_call_state and self._intercom_mode == "open"
        )
        self._puck_actual_off_hook: bool = False
        self._puck_line_busy: bool = False
        self._rearm_not_before: float = 0.0
        self._rearm_timer: Optional[threading.Timer] = None
        self._expected_hook_echo: Optional[int] = None
        self._expected_hook_echo_until: float = 0.0
        self._last_long_ts: float = -999.0
        self._last_hook_action_ts: float = -999.0

        # Button state tracking
        self._state_lock = threading.Lock()
        self._hook_pressed = False
        self._hook_down_ts = 0.0
        self._hook_long_fired = False
        self._pending_single_timer: Optional[threading.Timer] = None
        self._last_tap_ts = 0.0
        self._last_button_ts: Dict[str, float] = {}
        self._prev_hid_states: Dict[Tuple[int, str], int] = {}

        # LED animation state
        self._led_state: Dict[str, bool] = {
            "off_hook": self._base_off_hook,
            "ring": False,
            "mute": False,
            "hold": False,
            "mic_mute": False,
        }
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
        self._led_anim_token += 1
        if self._pending_single_timer is not None:
            self._pending_single_timer.cancel()
        if self._rearm_timer is not None:
            self._rearm_timer.cancel()
        self._base_off_hook = False
        self._rearm_not_before = 0.0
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
    # Intercom mode & PTT state sync
    # ------------------------------------------------------------------

    def set_intercom_mode(self, mode: str, now: Optional[float] = None) -> None:
        """Sync puck call-state (`off_hook`) with `open` (Dauer-Funk) or `ptt` mode."""
        ts = time.monotonic() if now is None else now
        self._intercom_mode = "ptt" if mode == "ptt" else "open"
        if self._rearm_timer is not None:
            self._rearm_timer.cancel()
            self._rearm_timer = None
        self._rearm_not_before = 0.0

        if self._intercom_mode == "open":
            self._ptt_active = False
            self._base_off_hook = self.report_map.uses_telephony_call_state
        else:
            self._base_off_hook = False
            self._ptt_active = False
        self.set_leds(off_hook=self._base_off_hook, ring=False, mute=False, now=ts)

    def set_ptt_active(self, active: bool, now: Optional[float] = None) -> None:
        """Update green Call LED & active call state during Walkie-Talkie PTT."""
        ts = time.monotonic() if now is None else now
        self._ptt_active = active
        if self._intercom_mode == "ptt":
            self._base_off_hook = active
        if not active and self.report_map.uses_telephony_call_state:
            # Respect hardware hangup cooldown when ending PTT transmission
            self._rearm_not_before = ts + 0.30
        else:
            self._rearm_not_before = 0.0
        self.set_leds(off_hook=active, mute=False, now=ts)

    # ------------------------------------------------------------------
    # LED control, Off-Hook cooldown re-arm, and echo-free animations
    # ------------------------------------------------------------------

    def set_leds(
        self,
        off_hook: Optional[bool] = None,
        ring: Optional[bool] = None,
        mute: Optional[bool] = None,
        hold: Optional[bool] = None,
        now: Optional[float] = None,
    ) -> None:
        """Update green (`off_hook`/`ring`) and red (`mute`) LEDs on the puck.

        Note: Never sets `hold` (which puts Jabra firmware on hold and disables `🔇`),
        and respects `_rearm_not_before` so `off_hook=True` is never sent during the
        puck's 260 ms hangup teardown cooldown.
        """
        ts = time.monotonic() if now is None else now
        if off_hook is not None:
            self._led_state["off_hook"] = off_hook
        if ring is not None:
            self._led_state["ring"] = ring
        if mute is not None:
            self._led_state["mute"] = mute
        self._led_state["hold"] = False
        self._led_state["mic_mute"] = False

        hw_state = dict(self._led_state)
        if (
            self.report_map.uses_telephony_call_state
            and hw_state.get("off_hook")
            and ts < self._rearm_not_before
        ):
            # Do not prematurely send off_hook=1 while puck is tearing down previous hangup
            hw_state["off_hook"] = False

        desired_off_hook = bool(hw_state.get("off_hook", False))
        if self.report_map.uses_telephony_call_state and desired_off_hook != self._puck_actual_off_hook:
            self._expected_hook_echo = 1 if desired_off_hook else 0
            self._expected_hook_echo_until = ts + self.HOOK_ECHO_WINDOW_SEC

        packets = self.report_map.build_led_reports(hw_state)
        with self._hid_write_lock:
            if self._hidraw_fd is None:
                return
            for pkt in packets:
                try:
                    os.write(self._hidraw_fd, pkt)
                except OSError:
                    pass

    def _schedule_off_hook_rearm(self, ts: float, delay: Optional[float] = None) -> None:
        """Re-arm `off_hook=True` after the puck's ~260 ms hangup cooldown & double-tap window."""
        wait = self.OFF_HOOK_REARM_DELAY_SEC if delay is None else delay
        self._rearm_not_before = ts + wait
        if self._rearm_timer is not None:
            self._rearm_timer.cancel()

        def _rearm() -> None:
            if self._stop_event.is_set() or not self._base_off_hook:
                return
            now_t = time.monotonic()
            if now_t < self._rearm_not_before:
                self._rearm_not_before = now_t
            self.set_leds(off_hook=True, mute=False, now=now_t)

        t = threading.Timer(wait + 0.02, _rearm)
        t.daemon = True
        self._rearm_timer = t
        t.start()

    def _check_off_hook_watchdog(self, now: Optional[float] = None) -> None:
        """Self-heal if the puck ever sits On-Hook while Dauer-Funk (`_base_off_hook`) is active."""
        if not self.report_map.uses_telephony_call_state or not self._base_off_hook:
            return
        ts = time.monotonic() if now is None else now
        if not self._puck_actual_off_hook and ts >= self._rearm_not_before:
            if self._expected_hook_echo == 1 and ts < self._expected_hook_echo_until:
                return
            self.set_leds(off_hook=True, mute=False, now=ts)

    def _restore_base_leds(self) -> None:
        self.set_leds(off_hook=self._base_off_hook, ring=False, mute=False)

    def flash_police_leds(self, duration_sec: float = 2.4) -> None:
        """Alternate green and red LEDs on the round Jabra puck without changing `off_hook`!"""
        self._led_anim_token += 1
        token = self._led_anim_token

        def _worker() -> None:
            end_t = time.monotonic() + duration_sec
            toggle = False
            while not self._stop_event.is_set() and time.monotonic() < end_t:
                if self._led_anim_token != token:
                    return
                toggle = not toggle
                if self.report_map.uses_telephony_call_state:
                    self.set_leds(
                        off_hook=self._base_off_hook,
                        ring=toggle,
                        mute=not toggle,
                    )
                else:
                    self.set_leds(off_hook=toggle, ring=toggle, mute=not toggle)
                time.sleep(0.16)
            if self._led_anim_token == token:
                self._restore_base_leds()

        threading.Thread(target=_worker, daemon=True).start()

    def flash_ring_leds(self, duration_sec: float = 1.4) -> None:
        """Blink the green Call LED for an incoming walkie-talkie call without losing `off_hook`."""
        self._led_anim_token += 1
        token = self._led_anim_token

        def _worker() -> None:
            end_t = time.monotonic() + duration_sec
            toggle = False
            while not self._stop_event.is_set() and time.monotonic() < end_t:
                if self._led_anim_token != token:
                    return
                toggle = not toggle
                self.set_leds(
                    off_hook=self._base_off_hook,
                    ring=toggle,
                    mute=False,
                )
                time.sleep(0.18)
            if self._led_anim_token == token:
                self._restore_base_leds()

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Read-only GNP Softphone Mode Detection (`Report 0x04` vs `0x02`)
    # ------------------------------------------------------------------

    def _detect_jabra_softphone_bank(self, fd: int) -> None:
        """Query `CONFIG.preferredSoftphone` (read-only GNP) to match `GN_LED` vs `STD_LED`."""
        gnp_rid = self.report_map.gnp_report_id
        if gnp_rid is None or not self.report_map.gn_leds:
            return
        try:
            payload_len = self.report_map.output_report_byte_length(gnp_rid)
            # GNP READ (0x40 | len 6 = 0x46), dest=0x01 (BASE), src=0x00 (PC), cmd=19 (CONFIG), sub=34
            gnp_pkt = bytes([0x01, 0x00, 0x11, 0x46, 19, 34]).ljust(payload_len, b"\x00")
            with self._hid_write_lock:
                os.write(fd, bytes([gnp_rid]) + gnp_pkt)

            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                rlist, _, _ = select.select([fd], [], [], 0.04)
                if not rlist:
                    continue
                raw = os.read(fd, 64)
                if (
                    len(raw) >= 8
                    and raw[0] == gnp_rid
                    and raw[3] == 0x11
                    and (raw[4] & 0xC0) == 0xC0
                    and raw[5] == 19
                    and raw[6] == 34
                ):
                    pref_id = raw[7]
                    use_gn = pref_id in GN_TELEPHONY_SOFTPHONE_IDS
                    self.report_map.select_led_bank(use_gn)
                    LOG.info(
                        "Slot %d: Jabra preferredSoftphone=0x%02x -> using %s (Report 0x%02x)",
                        self.slot,
                        pref_id,
                        "GN_TELEPHONY" if use_gn else "STD_TELEPHONY",
                        self.report_map.active_telephony_report_id or 0,
                    )
                    return
        except OSError as exc:
            LOG.debug("Slot %d: GNP preferredSoftphone probe skipped: %s", self.slot, exc)

    # ------------------------------------------------------------------
    # Raw input processing (testable without real hardware devices)
    # ------------------------------------------------------------------

    def process_raw_hid_packet(self, raw: bytes, now: Optional[float] = None) -> None:
        """Decode a raw hidraw packet and emit semantic button events."""
        ts = time.monotonic() if now is None else now
        if self.report_map.gnp_report_id is not None and raw and raw[0] == self.report_map.gnp_report_id:
            return

        report_id, decoded_meta = self.report_map.decode_input_report_with_meta(raw)
        if not decoded_meta:
            return

        active_tel_rid = self.report_map.active_telephony_report_id
        if "hook_switch" in decoded_meta and (
            active_tel_rid is None or report_id == active_tel_rid
        ):
            self._puck_actual_off_hook = bool(decoded_meta["hook_switch"][0])
        if "line_busy" in decoded_meta and (
            active_tel_rid is None or report_id == active_tel_rid
        ):
            self._puck_line_busy = bool(decoded_meta["line_busy"][0])

        changed: Dict[str, int] = {}
        for name, (val, is_relative) in decoded_meta.items():
            key = (report_id, name)
            prev = self._prev_hid_states.get(key, 0)
            self._prev_hid_states[key] = val
            if is_relative:
                if val != 0:
                    changed[name] = val
            else:
                if val != prev:
                    changed[name] = val

        # If hangup teardown just finished (`line_busy` dropped to 0) and cooldown passed, re-arm now!
        if (
            self.report_map.uses_telephony_call_state
            and self._base_off_hook
            and changed.get("line_busy") == 0
            and not self._puck_actual_off_hook
            and ts >= self._rearm_not_before
        ):
            self.set_leds(off_hook=True, mute=False, now=ts)

        if not changed:
            return

        LOG.info(
            "Slot %d HID report 0x%02x [%s] -> %s",
            self.slot,
            report_id,
            raw.hex(),
            changed,
        )

        # Volume '+' / '-' (Consumer Page 0x0C) works identically on all Jabra pucks
        if changed.get("vol_up"):
            self._emit_deduped("plus_press", ts)
        if changed.get("vol_down"):
            self._emit_deduped("minus_press", ts)

        # Stateful USB HID Telephony puck (e.g. 4-button Jabra EVOLVE 20 MS 0b0e:0300)
        if self.report_map.uses_telephony_call_state:
            self._process_telephony_stateful_events(report_id, changed, ts)
            return

        # Momentary center-button puck (HSC016 / synthetic raw button descriptors)
        if "hook_switch" in changed:
            if changed["hook_switch"]:
                self._handle_center_down(ts)
            else:
                self._handle_center_up(ts)
        if any(changed.get(k) for k in ("phone_mute", "flash", "redial", "speed_dial", "prog_button", "reject_call")):
            self._emit_deduped("aux_press", ts)

    def _process_telephony_stateful_events(
        self, report_id: int, changed: Dict[str, int], ts: float
    ) -> None:
        """Handle `📞` (Hook/Flash/Redial) and `🔇` (Phone Mute) on stateful Jabra pucks."""
        # 1. Top Mute button ('🔇') or auxiliary programmable button -> Riddles!
        if any(changed.get(k) for k in ("phone_mute", "prog_button", "speed_dial")):
            # Re-assert mute=False immediately so puck microphone never mutes
            self.set_leds(off_hook=self._base_off_hook, mute=False, now=ts)
            self._emit_deduped("aux_press", ts)

        # 2. Long hold on bottom Handset button ('📞' ~1s sends `flash=1` or `reject_call=1`)
        long_hold_fired = bool(changed.get("flash") or changed.get("reject_call"))
        if long_hold_fired:
            self._cancel_pending_tap()
            self._last_long_ts = ts
            if self._base_off_hook and not self._puck_actual_off_hook:
                self._schedule_off_hook_rearm(ts)
            else:
                self.set_leds(off_hook=self._base_off_hook, mute=False, now=ts)
            if self._intercom_mode == "open":
                self._emit_deduped("center_long", ts)

        # 3. Hardware redial gesture ('📞' double-tap when on-hook)
        if changed.get("redial"):
            self._cancel_pending_tap()
            if self._base_off_hook and not self._puck_actual_off_hook:
                self._schedule_off_hook_rearm(ts)
            self._emit_deduped("center_double", ts)

        # 4. Bottom Handset button ('📞' `hook_switch`)
        if "hook_switch" in changed:
            val = changed["hook_switch"]
            if (
                self._expected_hook_echo is not None
                and ts <= self._expected_hook_echo_until
                and val == self._expected_hook_echo
            ):
                return
            # Real user action arrived -> clear any stale opposite echo expectation
            self._expected_hook_echo = None
            if ts - self._last_hook_action_ts < self.CROSS_REPORT_HOOK_DEDUP_SEC:
                return
            self._last_hook_action_ts = ts

            if self._intercom_mode == "open":
                if val == 0:
                    # Puck hung up due to user pressing '📞' -> wait 430 ms cooldown before re-arming!
                    self._schedule_off_hook_rearm(ts)
                else:
                    # User pressed '📞' while puck was momentarily On-Hook (e.g. 2nd tap of double-click!)
                    # Schedule confirmation after 320 ms so call stays Off-Hook without swallowing clicks.
                    self._schedule_off_hook_rearm(ts, delay=0.32)

                if long_hold_fired or (ts - self._last_long_ts <= 0.28):
                    return
                self._register_call_tap(ts)
            else:
                # Walkie-Talkie (`ptt`) mode: 1st press ('📞') -> talk ON, 2nd press ('📞') -> talk OFF!
                if not self._ptt_active and val == 1:
                    self._ptt_active = True
                    self._base_off_hook = True
                    self._rearm_not_before = 0.0
                    self._safe_emit("center_down")
                elif self._ptt_active and val == 0:
                    self._ptt_active = False
                    self._base_off_hook = False
                    self._rearm_not_before = ts + 0.30
                    self._safe_emit("center_up")

    def _cancel_pending_tap(self) -> None:
        with self._state_lock:
            if self._pending_single_timer is not None:
                self._pending_single_timer.cancel()
                self._pending_single_timer = None
            self._last_tap_ts = 0.0

    def _register_call_tap(self, ts: float) -> None:
        """Single-tap (`center_short`) vs double-tap (`center_double`) detector for `📞`."""
        emit_double = False
        with self._state_lock:
            if self._pending_single_timer is not None:
                self._pending_single_timer.cancel()
                self._pending_single_timer = None
            if ts - self._last_tap_ts <= self.DOUBLE_CLICK_SEC:
                self._last_tap_ts = 0.0
                emit_double = True
            else:
                self._last_tap_ts = ts

        if emit_double:
            self._safe_emit("center_double")
            return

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

            # Auto-select GN_LED (Report 0x04) vs STD_LED (Report 0x02) based on headset NVRAM
            self._detect_jabra_softphone_bank(fd)

            # Establish active intercom call state (enables '🔇' button on 0b0e:0300) + greeting flash
            self.set_leds(off_hook=self._base_off_hook, ring=False, mute=False)
            self.flash_ring_leds(0.7)

            while not self._stop_event.is_set():
                rlist, _, _ = select.select([fd], [], [], 0.25)
                if not rlist:
                    self._check_off_hook_watchdog()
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
                        getattr(ecodes, "BTN_0", 256),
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
