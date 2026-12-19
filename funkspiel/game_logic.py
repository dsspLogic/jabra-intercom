"""Game & Intercom state machine (Portable Wireless Beltpacks + Dual-USB modes)."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Deque, Dict, List, Optional

from .audio_engine import IntercomAudioEngine
from .dsp import VOICE_PRESET_MAP, VOICE_PRESETS
from .jabra_controller import JabraPuckController

if TYPE_CHECKING:
    from .net_link import WirelessIntercomLink

LOG = logging.getLogger("funkspiel.game")


@dataclass(frozen=True)
class SoundEffectItem:
    key: str
    label_de: str
    emoji: str
    wav_rel: str
    police_leds: bool = False


@dataclass(frozen=True)
class RiddleItem:
    key: str
    label_de: str
    emoji: str
    wav_rel: str


SOUND_EFFECTS: List[SoundEffectItem] = [
    SoundEffectItem("sirene", "Polizei-Sirene", "🚓", "sfx/sirene.wav", police_leds=True),
    SoundEffectItem("heli", "Hubschrauber", "🚁", "sfx/heli.wav"),
    SoundEffectItem("hund", "Hund Bello", "🐕", "sfx/hund.wav"),
    SoundEffectItem("katze", "Kleine Katze", "🐱", "sfx/katze.wav"),
    SoundEffectItem("ente", "Lustige Ente", "🦆", "sfx/ente.wav"),
    SoundEffectItem("alarm", "Funk-Alarm", "🚨", "sfx/alarm.wav", police_leds=True),
    SoundEffectItem("jubel", "Super gemacht!", "🎉", "sfx/jubel.wav"),
    SoundEffectItem("funkruf", "Funk-Klingel", "📻", "sfx/funkruf.wav"),
]

SOUND_EFFECT_MAP: Dict[str, SoundEffectItem] = {s.key: s for s in SOUND_EFFECTS}

FUNK_RIDDLES: List[RiddleItem] = [
    RiddleItem("riddle_katze", "Tier-Rätsel: Wer miaut?", "🐱", "voices/riddle_katze.wav"),
    RiddleItem("riddle_hund", "Tier-Rätsel: Wer bellt?", "🐕", "voices/riddle_hund.wav"),
    RiddleItem("riddle_feuerwehr", "Fahrzeug-Rätsel: Tatü-Tata", "🚒", "voices/riddle_feuerwehr.wav"),
    RiddleItem("riddle_heli", "Himmels-Rätsel: Am Himmel", "🚁", "voices/riddle_heli.wav"),
    RiddleItem("riddle_ente", "Tier-Rätsel: Zebrastreifen", "🦆", "voices/riddle_ente.wav"),
    RiddleItem("riddle_farbe_rot", "Such-Funk: Etwas Rotes!", "🔴", "voices/riddle_farbe_rot.wav"),
    RiddleItem("riddle_tierstimme", "Mitmach-Funk: Tierstimmen", "🦁", "voices/riddle_tierstimme.wav"),
    RiddleItem("riddle_geheimwort", "Flüster-Funk: Lieblingsessen", "🍕", "voices/riddle_geheimwort.wav"),
]

FUNK_RIDDLE_MAP: Dict[str, RiddleItem] = {r.key: r for r in FUNK_RIDDLES}


class FunkspielController:
    """Central game state coordinating local Jabra headset(s) & optional wireless peer."""

    def __init__(
        self,
        audio: IntercomAudioEngine,
        player_names: Optional[List[str]] = None,
        initial_mode: str = "open",
        local_slot: Optional[int] = None,
        net_link: Optional["WirelessIntercomLink"] = None,
    ) -> None:
        self.audio = audio
        self.player_names: List[str] = player_names or ["Papa", "Tochter"]
        self.local_slot = local_slot
        self.net_link = net_link
        self.audio.set_intercom_mode(initial_mode)

        self.pucks: List[Optional[JabraPuckController]] = [None, None]
        self._sfx_cursors: List[int] = [0, 0]
        self._riddle_cursor: int = 0
        self._remote_voice_keys: Dict[int, str] = {0: "normal", 1: "normal"}
        self._lock = threading.Lock()
        self.event_log: Deque[Dict[str, object]] = deque(maxlen=25)

        if self.net_link is not None:
            self.net_link.on_remote_event = self.handle_remote_event
            self.net_link.on_peer_status = self.handle_peer_status

    def attach_puck(self, slot: int, puck: Optional[JabraPuckController]) -> None:
        self.pucks[slot] = puck
        if puck is not None:
            puck.set_intercom_mode(self.audio.intercom_mode)
            if self.audio.intercom_mode == "ptt":
                puck.set_ptt_active(self.audio.ptt_held[slot])

    def _log_event(self, slot: int, icon: str, text: str) -> None:
        who = self.player_names[slot] if slot in (0, 1) else "Funkstation"
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "who": who,
            "slot": slot,
            "icon": icon,
            "text": text,
        }
        self.event_log.appendleft(entry)
        LOG.info("[%s] %s %s", who, icon, text)

    # ------------------------------------------------------------------
    # Wireless Peer Connection & Remote Event Sync
    # ------------------------------------------------------------------

    def handle_peer_status(self, connected: bool, peer_name: str) -> None:
        target = (self.local_slot,) if self.local_slot is not None else (0, 1)
        if connected:
            self.audio.play_clip("voices/peer_connected.wav", tag="link", slots=target, gain=0.80)
            for p in self.pucks:
                if p is not None:
                    p.flash_ring_leds(1.5)
            self._log_event(-1, "📶", f"Funkverbindung mit {peer_name or 'Partner'} steht!")
        else:
            self.audio.play_clip("voices/peer_lost.wav", tag="link", slots=target, gain=0.75)
            self._log_event(-1, "📡", f"{peer_name or 'Funkpartner'} außer Reichweite…")

    def handle_remote_event(self, msg: Dict[str, object]) -> None:
        """Apply a synchronized event received over Wi-Fi from the other beltpack."""
        ev_type = str(msg.get("type", ""))
        src_slot = int(msg.get("slot", -1))
        payload = msg.get("payload", {})
        if not isinstance(payload, dict):
            payload = {}

        if ev_type == "sfx":
            self.trigger_sfx(str(payload.get("key", "sirene")), triggered_by=src_slot, broadcast=False)
        elif ev_type == "riddle":
            self.trigger_riddle(str(payload.get("key", "")), triggered_by=src_slot, broadcast=False)
        elif ev_type == "call":
            self.trigger_call_partner(src_slot, broadcast=False)
        elif ev_type == "roger":
            self.audio.play_clip("sfx/roger_beep.wav", tag="roger", slots=(0, 1), gain=0.55)
        elif ev_type == "mode":
            self.set_intercom_mode(str(payload.get("mode", "open")), broadcast=False)
        elif ev_type == "voice_info" and src_slot in (0, 1):
            vkey = str(payload.get("key", "normal"))
            self._remote_voice_keys[src_slot] = vkey
            preset = VOICE_PRESET_MAP.get(vkey, VOICE_PRESETS[0])
            self._log_event(src_slot, preset.emoji, f"Stimme: {preset.label_de}")

    # ------------------------------------------------------------------
    # Button handling from Jabra HSC016 inline pucks
    # ------------------------------------------------------------------

    def handle_puck_button(self, slot: int, event_name: str) -> None:
        mode = self.audio.intercom_mode

        if event_name == "center_down":
            if mode == "ptt":
                self.audio.ptt_held[slot] = True
                self.audio.play_clip("sfx/ptt_on.wav", tag=f"ptt_{slot}", slots=(slot,), gain=0.45)
                if self.pucks[slot]:
                    self.pucks[slot].set_ptt_active(True)
                self._log_event(slot, "🎙️", "Spricht über Funk (PTT)")

        elif event_name == "center_up":
            if mode == "ptt" and self.audio.ptt_held[slot]:
                self.audio.ptt_held[slot] = False
                self.audio.play_clip("sfx/roger_beep.wav", tag="roger", slots=(0, 1), gain=0.55)
                if self.pucks[slot]:
                    self.pucks[slot].set_ptt_active(False)
                if self.net_link is not None:
                    self.net_link.send_event("roger")

        elif event_name == "center_short":
            if mode == "open":
                self.trigger_call_partner(slot)

        elif event_name == "center_long":
            if mode == "open":
                self.trigger_sfx("sirene", triggered_by=slot)

        elif event_name == "center_double":
            self.trigger_next_riddle(triggered_by=slot)

        elif event_name == "plus_press":
            self.trigger_next_sfx(slot)

        elif event_name == "minus_press":
            self.cycle_voice_changer(slot)

        elif event_name == "aux_press":
            self.trigger_next_riddle(triggered_by=slot)

    # ------------------------------------------------------------------
    # High-level game actions (synced across Wi-Fi when net_link is active)
    # ------------------------------------------------------------------

    def trigger_call_partner(self, from_slot: int, broadcast: bool = True) -> None:
        other = 1 - from_slot if from_slot in (0, 1) else 0
        self.audio.play_clip("sfx/funkruf.wav", tag="sfx", slots=(0, 1), gain=0.72)
        for p in self.pucks:
            if p is not None:
                p.flash_ring_leds(1.3)
        if broadcast and self.net_link is not None:
            self.net_link.send_event("call")
        self._log_event(from_slot, "📻", f"Klingelt bei {self.player_names[other]} an!")

    def trigger_next_sfx(self, slot: int) -> SoundEffectItem:
        with self._lock:
            idx = self._sfx_cursors[slot] % len(SOUND_EFFECTS)
            self._sfx_cursors[slot] = (idx + 1) % len(SOUND_EFFECTS)
            item = SOUND_EFFECTS[idx]
        self.trigger_sfx(item.key, triggered_by=slot, broadcast=True)
        return item

    def trigger_sfx(
        self, key: str, triggered_by: int = -1, broadcast: bool = True
    ) -> Optional[SoundEffectItem]:
        item = SOUND_EFFECT_MAP.get(key)
        if item is None:
            return None
        self.audio.play_clip(item.wav_rel, tag="sfx", slots=(0, 1), gain=0.78)
        if item.police_leds:
            for p in self.pucks:
                if p is not None:
                    p.flash_police_leds(2.4)
        if broadcast and self.net_link is not None:
            self.net_link.send_event("sfx", key=item.key)
        self._log_event(triggered_by, item.emoji, f"Sound: {item.label_de}")
        return item

    def cycle_voice_changer(self, slot: int) -> str:
        preset = self.audio.processors[slot].cycle_mode()
        self._remote_voice_keys[slot] = preset.key
        self.audio.play_clip(
            f"voices/{preset.announce_wav}",
            tag=f"announce_{slot}",
            slots=(slot,),
            gain=0.82,
        )
        if self.net_link is not None and (self.local_slot is None or slot == self.local_slot):
            self.net_link.send_event("voice_info", key=preset.key)
        self._log_event(slot, preset.emoji, f"Stimme: {preset.label_de}")
        return preset.key

    def set_voice_changer(self, slot: int, mode_key: str) -> str:
        if mode_key not in VOICE_PRESET_MAP:
            mode_key = "normal"
        preset = self.audio.processors[slot].set_mode(mode_key)
        self._remote_voice_keys[slot] = preset.key
        self.audio.play_clip(
            f"voices/{preset.announce_wav}",
            tag=f"announce_{slot}",
            slots=(slot,),
            gain=0.82,
        )
        if self.net_link is not None and (self.local_slot is None or slot == self.local_slot):
            self.net_link.send_event("voice_info", key=preset.key)
        self._log_event(slot, preset.emoji, f"Stimme: {preset.label_de}")
        return preset.key

    def trigger_next_riddle(self, triggered_by: int = -1) -> RiddleItem:
        with self._lock:
            idx = self._riddle_cursor % len(FUNK_RIDDLES)
            self._riddle_cursor = (idx + 1) % len(FUNK_RIDDLES)
            item = FUNK_RIDDLES[idx]
        self.trigger_riddle(item.key, triggered_by=triggered_by, broadcast=True)
        return item

    def trigger_riddle(
        self, key: str, triggered_by: int = -1, broadcast: bool = True
    ) -> Optional[RiddleItem]:
        item = FUNK_RIDDLE_MAP.get(key)
        if item is None:
            return None
        self.audio.play_clip(item.wav_rel, tag="riddle", slots=(0, 1), gain=0.85)
        for p in self.pucks:
            if p is not None:
                p.flash_ring_leds(1.6)
        if broadcast and self.net_link is not None:
            self.net_link.send_event("riddle", key=item.key)
        self._log_event(triggered_by, item.emoji, f"Funkspruch: {item.label_de}")
        return item

    def set_intercom_mode(self, mode: str, broadcast: bool = True) -> str:
        new_mode = self.audio.set_intercom_mode(mode)
        self.audio.ptt_held = [False, False]
        for p in self.pucks:
            if p is not None:
                p.set_intercom_mode(new_mode)
        wav = "voices/mode_ptt.wav" if new_mode == "ptt" else "voices/mode_open.wav"
        self.audio.play_clip(wav, tag="mode_announce", slots=(0, 1), gain=0.80)
        if broadcast and self.net_link is not None:
            self.net_link.send_event("mode", mode=new_mode)
        label = "Walkie-Talkie (Knopf drücken zum Sprechen)" if new_mode == "ptt" else "Dauer-Funk (Immer offen)"
        self._log_event(-1, "🔄", f"Modus: {label}")
        return new_mode

    def get_status_snapshot(self) -> Dict[str, object]:
        slots_info = []
        for s in (0, 1):
            is_remote_slot = self.local_slot is not None and s != self.local_slot
            dev = self.audio.devices[s]
            proc = self.audio.processors[s]
            if is_remote_slot and self.net_link is not None:
                v_key = self._remote_voice_keys.get(s, "normal")
                preset = VOICE_PRESET_MAP.get(v_key, VOICE_PRESETS[0])
                connected = self.net_link.peer_connected
                dev_label = f"Funk-Einheit: {self.net_link.peer_display}"
            else:
                preset = VOICE_PRESET_MAP.get(proc.mode, VOICE_PRESETS[0])
                connected = dev is not None
                dev_label = dev.display_label if dev else "USB-Headset nicht eingesteckt"

            slots_info.append(
                {
                    "slot": s,
                    "name": self.player_names[s],
                    "is_local": not is_remote_slot,
                    "connected": connected,
                    "device_label": dev_label,
                    "usb_port": dev.usb_port if dev else "",
                    "serial": dev.serial if dev else "",
                    "voice_key": preset.key,
                    "voice_label": preset.label_de,
                    "voice_emoji": preset.emoji,
                    "volume": round(self.audio.volumes[s], 2),
                    "mic_open": self.audio.is_mic_open(s),
                    "is_speaking": proc.is_speaking,
                    "rms": round(min(1.0, proc.last_rms * 6.0), 3),
                }
            )

        return {
            "topology": "portable" if self.local_slot is not None else "dual-usb",
            "local_slot": self.local_slot,
            "peer_connected": self.net_link.peer_connected if self.net_link else True,
            "peer_display": self.net_link.peer_display if self.net_link else "Lokal verbunden",
            "simulate": self.audio.simulate,
            "intercom_mode": self.audio.intercom_mode,
            "kid_safe_max_volume": round(self.audio.kid_safe_max_volume, 2),
            "walkie_talkie_color": self.audio.walkie_talkie_color,
            "slots": slots_info,
            "voices": [
                {"key": p.key, "label": p.label_de, "emoji": p.emoji} for p in VOICE_PRESETS
            ],
            "sfx": [
                {"key": s.key, "label": s.label_de, "emoji": s.emoji} for s in SOUND_EFFECTS
            ],
            "riddles": [
                {"key": r.key, "label": r.label_de, "emoji": r.emoji} for r in FUNK_RIDDLES
            ],
            "events": list(self.event_log),
        }
