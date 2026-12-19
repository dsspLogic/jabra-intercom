"""Automated unit & integration tests for Jabra Funkspiel."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.request
from typing import List, Tuple

import numpy as np

from funkspiel.audio_engine import IntercomAudioEngine
from funkspiel.dsp import FRAME_SAMPLES, SAMPLE_RATE, VoiceProcessor, kid_safe_limit
from funkspiel.game_logic import FunkspielController
from funkspiel.hid_descriptor import parse_hid_report_descriptor
from funkspiel.jabra_controller import JabraPuckController
from funkspiel.usb_discovery import UsbHeadsetDevice, discover_usb_headsets
from funkspiel.web_ui import WebSoundboardServer

ASSETS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "assets"))

# Realistic composite USB HID descriptor matching Jabra Evolve inline puck:
# - Report ID 0x01 (Consumer Page 0x0C): Vol Down (0xEA), Vol Up (0xE9)
# - Report ID 0x02 (Telephony Page 0x0B Input): Hook Switch (0x20), Phone Mute (0x2F), Flash (0x21)
# - Report ID 0x02 (LED Page 0x08 Output): Off-Hook (0x17), Mute (0x09), Ring (0x18)
SYNTHETIC_JABRA_HID_DESCRIPTOR = bytes(
    [
        0x05, 0x0C,        # Usage Page (Consumer)
        0x09, 0x01,        # Usage (Consumer Control)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x01,        #   Report ID (1)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x09, 0xEA,        #   Usage (Volume Decrement)
        0x09, 0xE9,        #   Usage (Volume Increment)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x02,        #   Report Count (2)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0x75, 0x06,        #   Report Size (6)
        0x95, 0x01,        #   Report Count (1)
        0x81, 0x01,        #   Input (Const)
        0xC0,              # End Collection
        0x05, 0x0B,        # Usage Page (Telephony)
        0x09, 0x05,        # Usage (Headset)
        0xA1, 0x01,        # Collection (Application)
        0x85, 0x02,        #   Report ID (2)
        0x15, 0x00,        #   Logical Minimum (0)
        0x25, 0x01,        #   Logical Maximum (1)
        0x09, 0x20,        #   Usage (Hook Switch)
        0x09, 0x2F,        #   Usage (Phone Mute)
        0x09, 0x21,        #   Usage (Flash)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x03,        #   Report Count (3)
        0x81, 0x02,        #   Input (Data,Var,Abs)
        0x75, 0x0D,        #   Report Size (13)
        0x95, 0x01,        #   Report Count (1)
        0x81, 0x01,        #   Input (Const) -> total 16 bits (2 payload bytes)
        0x05, 0x08,        #   Usage Page (LEDs)
        0x09, 0x17,        #   Usage (Off-Hook)
        0x09, 0x09,        #   Usage (Mute)
        0x09, 0x18,        #   Usage (Ring)
        0x75, 0x01,        #   Report Size (1)
        0x95, 0x03,        #   Report Count (3)
        0x91, 0x02,        #   Output (Data,Var,Abs)
        0x75, 0x0D,        #   Report Size (13)
        0x95, 0x01,        #   Report Count (1)
        0x91, 0x01,        #   Output (Const) -> total 16 bits (2 payload bytes)
        0xC0,              # End Collection
    ]
)


class TestHidDescriptorParser(unittest.TestCase):
    def test_parses_jabra_telephony_consumer_and_leds(self) -> None:
        rmap = parse_hid_report_descriptor(SYNTHETIC_JABRA_HID_DESCRIPTOR)
        self.assertIn("hook_switch", rmap.inputs)
        self.assertIn("phone_mute", rmap.inputs)
        self.assertIn("vol_up", rmap.inputs)
        self.assertIn("vol_down", rmap.inputs)
        self.assertEqual(rmap.inputs["hook_switch"].report_id, 0x02)
        self.assertEqual(rmap.inputs["hook_switch"].bit_offset, 0)

        # Verify real captured Jabra center-button packets: 02 01 00 (press) & 02 00 00 (release)
        pressed = rmap.decode_input_report(bytes([0x02, 0x01, 0x00]))
        self.assertEqual(pressed["hook_switch"], 1)
        self.assertEqual(pressed["phone_mute"], 0)

        released = rmap.decode_input_report(bytes([0x02, 0x00, 0x00]))
        self.assertEqual(released["hook_switch"], 0)

        vol_plus = rmap.decode_input_report(bytes([0x01, 0x02]))
        self.assertEqual(vol_plus["vol_up"], 1)
        self.assertEqual(vol_plus["vol_down"], 0)

        # Verify output LED report generation
        pkts = rmap.build_led_reports({"off_hook": True, "mute": False, "ring": True})
        self.assertEqual(pkts, [bytes([0x02, 0b00000101, 0x00])])


class TestDualIdenticalJabraDiscovery(unittest.TestCase):
    def test_pairs_two_identical_hsc016_by_usb_port_and_serial_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = os.path.join(tmp, "sys")
            dev_root = os.path.join(tmp, "dev")
            os.makedirs(os.path.join(sys_root, "class", "sound"))
            os.makedirs(os.path.join(sys_root, "class", "hidraw"))
            os.makedirs(os.path.join(sys_root, "class", "input"))
            os.makedirs(os.path.join(dev_root, "input"))

            # Create two identical Jabra HSC016 USB devices on ports 1-1.2 and 1-1.4
            ports = [("1-1.2", "SN_PAPA_01", 2, 1, 5), ("1-1.4", "SN_MIA_02", 1, 0, 3)]
            for port, serial, card_n, hid_n, ev_n in ports:
                usb_dev = os.path.join(sys_root, "devices", "usb1", port)
                if_audio = os.path.join(usb_dev, f"{port}:1.0")
                if_hid = os.path.join(usb_dev, f"{port}:1.3", f"0003:0B0E:0314.000{hid_n}")
                os.makedirs(if_audio)
                os.makedirs(if_hid)

                with open(os.path.join(usb_dev, "idVendor"), "w") as f:
                    f.write("0b0e\n")
                with open(os.path.join(usb_dev, "idProduct"), "w") as f:
                    f.write("0314\n")
                with open(os.path.join(usb_dev, "product"), "w") as f:
                    f.write("Jabra EVOLVE 20 MS\n")
                with open(os.path.join(usb_dev, "serial"), "w") as f:
                    f.write(f"{serial}\n")
                with open(os.path.join(if_hid, "report_descriptor"), "wb") as f:
                    f.write(SYNTHETIC_JABRA_HID_DESCRIPTOR)

                card_dir = os.path.join(sys_root, "class", "sound", f"card{card_n}")
                os.makedirs(card_dir)
                os.symlink(if_audio, os.path.join(card_dir, "device"))

                hid_dir = os.path.join(sys_root, "class", "hidraw", f"hidraw{hid_n}")
                os.makedirs(hid_dir)
                os.symlink(if_hid, os.path.join(hid_dir, "device"))

                ev_dir = os.path.join(sys_root, "class", "input", f"event{ev_n}")
                os.makedirs(ev_dir)
                os.symlink(if_hid, os.path.join(ev_dir, "device"))

            found = discover_usb_headsets(sys_root=sys_root, dev_root=dev_root)
            self.assertEqual(len(found), 2)

            # Port 1-1.2 must cleanly pair card2 + hidraw1 + event5!
            self.assertEqual(found[0].usb_port, "1-1.2")
            self.assertEqual(found[0].alsa_card_index, 2)
            self.assertTrue(found[0].hidraw_path.endswith("hidraw1"))
            self.assertTrue(found[0].evdev_paths[0].endswith("event5"))

            # Port 1-1.4 must cleanly pair card1 + hidraw0 + event3!
            self.assertEqual(found[1].usb_port, "1-1.4")
            self.assertEqual(found[1].alsa_card_index, 1)
            self.assertTrue(found[1].hidraw_path.endswith("hidraw0"))
            self.assertTrue(found[1].evdev_paths[0].endswith("event3"))

            # Test pinning Daughter's serial to Slot 1 even if swapped
            swapped = discover_usb_headsets(
                sys_root=sys_root,
                dev_root=dev_root,
                headset1_pin="SN_MIA_02",
            )
            self.assertEqual(swapped[0].serial, "SN_MIA_02")
            self.assertEqual(swapped[1].serial, "SN_PAPA_01")


class TestButtonGestures(unittest.TestCase):
    def test_short_double_long_and_dedup(self) -> None:
        events: List[Tuple[int, str]] = []
        dev = UsbHeadsetDevice(
            usb_sys_path="/sim/1",
            usb_port="1-1.2",
            vendor_id="0b0e",
            product_id="0314",
            product_name="Jabra HSC016",
            serial="SN1",
            alsa_card_index=1,
            alsa_id="Jabra",
            hid_descriptor=SYNTHETIC_JABRA_HID_DESCRIPTOR,
        )
        ctrl = JabraPuckController(slot=1, device=dev, on_button=lambda s, e: events.append((s, e)))
        ctrl.DOUBLE_CLICK_SEC = 0.12
        ctrl.LONG_PRESS_SEC = 0.20

        # 1. Double-tap center button
        t0 = 100.0
        ctrl.process_raw_hid_packet(bytes([0x02, 0x01, 0x00]), now=t0)
        ctrl.process_raw_hid_packet(bytes([0x02, 0x00, 0x00]), now=t0 + 0.04)
        ctrl.process_raw_hid_packet(bytes([0x02, 0x01, 0x00]), now=t0 + 0.09)
        ctrl.process_raw_hid_packet(bytes([0x02, 0x00, 0x00]), now=t0 + 0.13)
        self.assertIn((1, "center_double"), events)
        self.assertNotIn((1, "center_short"), events)

        # 2. Long hold center button
        events.clear()
        t1 = 200.0
        ctrl.process_raw_hid_packet(bytes([0x02, 0x01, 0x00]), now=t1)
        ctrl.process_raw_hid_packet(bytes([0x02, 0x00, 0x00]), now=t1 + 0.30)
        self.assertIn((1, "center_long"), events)

        # 3. '+' deduplication across hidraw + evdev within 80 ms
        events.clear()
        ctrl.process_raw_hid_packet(bytes([0x01, 0x02]), now=300.0)
        ctrl.process_raw_hid_packet(bytes([0x01, 0x00]), now=300.01)
        ctrl.process_raw_hid_packet(bytes([0x01, 0x02]), now=300.03)
        ctrl.process_raw_hid_packet(bytes([0x01, 0x00]), now=300.04)
        plus_count = sum(1 for _, e in events if e == "plus_press")
        self.assertEqual(plus_count, 1)


# Exact 339-byte binary HID Report Descriptor captured from real Jabra EVOLVE 20 MS (0b0e:0300, FW 4.3.1)
REAL_JABRA_EVOLVE20_0300_HID_DESCRIPTOR = bytes.fromhex(
    "0699ff0901a1010903859a150026ff007508953fb202010904859b15002501750195018106750195"
    "0f8101c0050b0905a1018502050b1500250109200997750195028122092f09210924095075019504"
    "810609070509750195018102050b0906a10219b029bb1500250b750495018100c075019505810105"
    "081500250109170909091809200921750195059122050b15002501099e7501950191227501950a91"
    "01c00600ff0905a10185040630ff1500250109200997750195028123092f092109240afdff095075"
    "01950581070906a10219b029bb1500250c750495018100c07501950581010640ff15002501091709"
    "090918092009217501950591220630ff15002501099e7501950191227501950a910185050600ff09"
    "01150026ff00750895209202010901150026ff0075089520820201c0050c0901a1018501050c1500"
    "250109ea09e97501950281027501950e8101c0"
)


class TestRealJabraEvolve20Ms0300Puck(unittest.TestCase):
    """Tests against exact captured packets & descriptor of 4-button Jabra EVOLVE 20 MS (0b0e:0300)."""

    def _make_ctrl(self, events: List[Tuple[int, str]], mode: str = "open") -> JabraPuckController:
        dev = UsbHeadsetDevice(
            usb_sys_path="/sim/0300",
            usb_port="1-1.3",
            vendor_id="0b0e",
            product_id="0300",
            product_name="Jabra EVOLVE 20 MS",
            serial="A00469E238EA0A",
            alsa_card_index=1,
            alsa_id="MS",
            hid_descriptor=REAL_JABRA_EVOLVE20_0300_HID_DESCRIPTOR,
        )
        ctrl = JabraPuckController(
            slot=0,
            device=dev,
            on_button=lambda s, e: events.append((s, e)),
            initial_mode=mode,
        )
        ctrl.DOUBLE_CLICK_SEC = 0.08
        return ctrl

    def test_4_button_puck_echo_suppression_mute_tap_double_hold_and_ptt(self) -> None:
        events: List[Tuple[int, str]] = []
        ctrl = self._make_ctrl(events, mode="open")
        ctrl.OFF_HOOK_REARM_DELAY_SEC = 0.20
        self.assertTrue(ctrl.report_map.uses_telephony_call_state)
        self.assertIn("reject_call", ctrl.report_map.inputs)

        # Match user's real headset NVRAM (`preferredSoftphone=0x06` -> GN_TELEPHONY Report 0x04)
        ctrl.report_map.select_led_bank(use_gn_telephony=True)
        self.assertEqual(ctrl.report_map.active_telephony_report_id, 0x04)

        # 1. Startup `off_hook=True` handshake echoes (`04 01 00`, `02 02 00`, `04 03 00`) must NOT fire events!
        ctrl.set_leds(off_hook=True, ring=False, mute=False, now=10.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("040100"), now=10.01)
        ctrl.process_raw_hid_packet(bytes.fromhex("020200"), now=10.02)
        ctrl.process_raw_hid_packet(bytes.fromhex("040300"), now=10.03)
        self.assertTrue(ctrl._puck_actual_off_hook)
        self.assertEqual(events, [])

        # 2. Repeated presses on top Mute button ('🔇') send relative `phone_mute=1` (`04 07 00`) without `0` between!
        ctrl.process_raw_hid_packet(bytes.fromhex("040700"), now=20.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("040700"), now=21.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("020700"), now=22.0)
        self.assertEqual(events, [(0, "aux_press"), (0, "aux_press"), (0, "aux_press")])
        self.assertFalse(ctrl._led_state["mute"])

        # 3. Single short press on bottom Handset button ('📞'):
        #    Puck drops `1 -> 0` (`04 02 00`, then `04 00 00` after 250ms), re-arms after cooldown, echoes `04 03 00`
        events.clear()
        ctrl.process_raw_hid_packet(bytes.fromhex("040200"), now=30.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("040000"), now=30.05)
        time.sleep(0.12)
        self.assertEqual(events, [(0, "center_short")])
        # Watchdog re-arms after cooldown and absorbs `04 03 00` echo without extra tap!
        ctrl._check_off_hook_watchdog(now=30.30)
        ctrl.process_raw_hid_packet(bytes.fromhex("040300"), now=30.32)
        self.assertTrue(ctrl._puck_actual_off_hook)
        self.assertEqual(events, [(0, "center_short")])

        # 4. Real hardware double-click on '📞':
        #    1st tap drops `1 -> 0` (`04 02 00`), 2nd tap (while momentarily On-Hook!) rises `0 -> 1` (`04 01 00`)!
        events.clear()
        ctrl.process_raw_hid_packet(bytes.fromhex("040200"), now=40.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("040100"), now=40.05)
        time.sleep(0.12)
        self.assertEqual(events, [(0, "center_double")])
        ctrl.process_raw_hid_packet(bytes.fromhex("040300"), now=40.40)

        # 5. Long hold (~1s) on bottom Handset button ('📞') sends `flash=1` + `hook_switch=0` (`04 0a 00`) -> `center_long`
        events.clear()
        ctrl.process_raw_hid_packet(bytes.fromhex("040a00"), now=50.0)
        time.sleep(0.12)
        self.assertEqual(events, [(0, "center_long")])
        ctrl._check_off_hook_watchdog(now=50.30)
        ctrl.process_raw_hid_packet(bytes.fromhex("040300"), now=50.32)

        # 6. Walkie-Talkie (`ptt`) mode: 1st press ('📞') = `center_down`, 2nd press ('📞') = `center_up`
        events.clear()
        ctrl.set_intercom_mode("ptt", now=60.0)
        ctrl.process_raw_hid_packet(bytes.fromhex("040000"), now=60.02)  # swallowed off_hook=0 echo
        self.assertEqual(events, [])

        ctrl.process_raw_hid_packet(bytes.fromhex("040100"), now=65.0)  # user presses '📞' -> Talk ON
        ctrl.set_ptt_active(True, now=65.005)
        ctrl.process_raw_hid_packet(bytes.fromhex("040300"), now=65.02)  # swallowed off_hook=1 echo
        self.assertEqual(events, [(0, "center_down")])

        ctrl.process_raw_hid_packet(bytes.fromhex("040200"), now=68.0)  # user presses '📞' -> Talk OFF
        ctrl.set_ptt_active(False, now=68.005)
        ctrl.process_raw_hid_packet(bytes.fromhex("040000"), now=68.26)
        self.assertEqual(events, [(0, "center_down"), (0, "center_up")])
        ctrl.stop()


class TestRealTimeVoiceDsp(unittest.TestCase):
    def test_pitch_shifters_and_hearing_protection(self) -> None:
        # Feed 1 second of 400 Hz tone in 20 ms streaming frames
        n_frames = 50
        t = np.arange(n_frames * FRAME_SAMPLES, dtype=np.float32) / SAMPLE_RATE
        sine_400 = 0.35 * np.sin(2 * np.pi * 400.0 * t)

        def dominant_freq(mode: str) -> float:
            vp = VoiceProcessor(SAMPLE_RATE)
            vp.set_mode(mode)
            chunks = []
            for i in range(n_frames):
                seg = sine_400[i * FRAME_SAMPLES : (i + 1) * FRAME_SAMPLES]
                out = vp.process(seg, ptt_active=True, walkie_talkie_color=False)
                self.assertFalse(np.any(np.isnan(out)))
                self.assertFalse(np.any(np.isinf(out)))
                chunks.append(out)
            steady = np.concatenate(chunks[10:])
            spec = np.abs(np.fft.rfft(steady * np.hanning(len(steady))))
            freqs = np.fft.rfftfreq(len(steady), 1.0 / SAMPLE_RATE)
            return float(freqs[int(np.argmax(spec))])

        f_normal = dominant_freq("normal")
        f_maus = dominant_freq("maus")
        f_baer = dominant_freq("baer")
        _ = dominant_freq("roboter")
        _ = dominant_freq("funk")

        self.assertAlmostEqual(f_normal, 400.0, delta=8.0)
        self.assertGreater(f_maus, 540.0)  # 400 * 1.45 ~= 580 Hz
        self.assertLess(f_baer, 310.0)     # 400 * 0.72 ~= 288 Hz

        # Verify strict Kid-Safe PeakStop ceiling under heavy clipping input
        loud = np.ones(FRAME_SAMPLES, dtype=np.float32) * 5.0
        safe = kid_safe_limit(loud, max_volume=0.55)
        self.assertLessEqual(float(np.max(np.abs(safe))), 0.5501)


class TestEndToEndGameAndWebServer(unittest.TestCase):
    def test_assets_and_web_soundboard_api(self) -> None:
        self.assertTrue(os.path.isfile(os.path.join(ASSETS_DIR, "sfx", "sirene.wav")))
        self.assertTrue(os.path.isfile(os.path.join(ASSETS_DIR, "voices", "riddle_katze.wav")))

        engine = IntercomAudioEngine(assets_dir=ASSETS_DIR, simulate=True, kid_safe_max_volume=0.65)
        game = FunkspielController(audio=engine, player_names=["Papa", "Tochter"], initial_mode="open")
        srv = WebSoundboardServer(game=game, host="127.0.0.1", port=0)
        port = srv.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("Unsere Funk-Station", html)

            # Trigger voice change for Daughter via REST API
            req = urllib.request.Request(
                f"{base}/api/action",
                data=json.dumps({"action": "voice", "slot": 1, "key": "maus"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                snap = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(snap["slots"][1]["voice_key"], "maus")

            # Verify kid-safe volume cap cannot be exceeded via API
            req_vol = urllib.request.Request(
                f"{base}/api/action",
                data=json.dumps({"action": "volume", "slot": 1, "volume": 0.99}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_vol) as resp:
                snap2 = json.loads(resp.read().decode("utf-8"))
                self.assertLessEqual(snap2["slots"][1]["volume"], 0.65)

            # Trigger riddle and confirm audio mixes cleanly into both slots
            game.handle_puck_button(1, "center_double")
            mixed_child = engine.mix_output_frame(1, np.zeros(FRAME_SAMPLES, dtype=np.float32))
            self.assertGreater(float(np.max(np.abs(mixed_child))), 0.01)
            self.assertLessEqual(float(np.max(np.abs(mixed_child))), 0.6501)
        finally:
            srv.stop()
            engine.stop()


class TestTwoWirelessBeltpacksOverUdp(unittest.TestCase):
    def test_two_portable_units_stream_pitch_shifted_voice_and_sync_sirens(self) -> None:
        from funkspiel.main import FunkspielDaemon, load_config

        cfg_papa = load_config("")
        cfg_papa.update(
            {
                "topology": "portable",
                "role": "papa",
                "udp_port": 0,  # OS assigns ephemeral UDP port
                "enable_broadcast": False,
            }
        )
        cfg_kind = load_config("")
        cfg_kind.update(
            {
                "topology": "portable",
                "role": "kind",
                "kid_safe_max_volume": 0.60,
                "udp_port": 0,
                "enable_broadcast": False,
            }
        )

        unit_papa = FunkspielDaemon(cfg_papa, ASSETS_DIR, simulate=False, enable_web=False)
        unit_kind = FunkspielDaemon(cfg_kind, ASSETS_DIR, simulate=False, enable_web=False)

        assert unit_papa.net_link is not None and unit_kind.net_link is not None
        port_papa = unit_papa.net_link.start()
        port_kind = unit_kind.net_link.start()

        try:
            # Point units at each other's ephemeral loopback ports (simulates LAN / Direct Hotspot)
            unit_papa.net_link.peer_host = "127.0.0.1"
            unit_papa.net_link.peer_port = port_kind
            unit_kind.net_link.peer_host = "127.0.0.1"
            unit_kind.net_link.peer_port = port_papa
            unit_papa.net_link._send_hello()
            unit_kind.net_link._send_hello()

            # Wait up to 1.0s for bidirectional wireless discovery
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if unit_papa.net_link.peer_connected and unit_kind.net_link.peer_connected:
                    break
                time.sleep(0.02)

            self.assertTrue(unit_papa.net_link.peer_connected)
            self.assertTrue(unit_kind.net_link.peer_connected)

            # Clear startup greeting clips so we measure pure live UDP voice frequency
            with unit_papa.audio._clip_lock:
                unit_papa.audio._slot_clips = [[], []]
            with unit_kind.audio._clip_lock:
                unit_kind.audio._slot_clips = [[], []]

            # Daughter switches her beltpack voice changer to 'maus' (Pieps-Maus)
            unit_kind.game.set_voice_changer(1, "maus")
            with unit_kind.audio._clip_lock:
                unit_kind.audio._slot_clips = [[], []]

            # Daughter speaks 35 frames (700 ms) of 400 Hz into her beltpack mic
            n_frames = 35
            t = np.arange(n_frames * FRAME_SAMPLES, dtype=np.float32) / SAMPLE_RATE
            voice_400 = 0.35 * np.sin(2 * np.pi * 400.0 * t)

            received_at_papa = []
            for i in range(n_frames):
                seg = voice_400[i * FRAME_SAMPLES : (i + 1) * FRAME_SAMPLES]
                unit_kind.audio.process_captured_frame(1, seg)
                time.sleep(0.003)
                if i >= 4:
                    received_at_papa.append(unit_papa.audio.pull_output_frame(0))

            rx_wave = np.concatenate(received_at_papa[6:])
            self.assertGreater(float(np.max(np.abs(rx_wave))), 0.05)
            spec = np.abs(np.fft.rfft(rx_wave * np.hanning(len(rx_wave))))
            freqs = np.fft.rfftfreq(len(rx_wave), 1.0 / SAMPLE_RATE)
            dom_hz = float(freqs[int(np.argmax(spec))])
            self.assertGreater(dom_hz, 535.0)  # 400 Hz shifted by 1.45x -> ~580 Hz over UDP!

            # Daughter presses '+' on her Jabra puck -> Papa's beltpack receives synced 'sirene'!
            unit_kind.game.handle_puck_button(1, "plus_press")
            deadline = time.monotonic() + 0.8
            papa_got_siren = False
            while time.monotonic() < deadline:
                if any("Polizei-Sirene" in str(e.get("text", "")) for e in unit_papa.game.event_log):
                    papa_got_siren = True
                    break
                time.sleep(0.02)
            self.assertTrue(papa_got_siren)

            # Confirm Daughter's beltpack enforces her 0.60 hearing-protection limit
            kind_out = unit_kind.audio.pull_output_frame(1)
            self.assertLessEqual(float(np.max(np.abs(kind_out))), 0.6001)
        finally:
            unit_papa.stop()
            unit_kind.stop()


if __name__ == "__main__":
    unittest.main()
