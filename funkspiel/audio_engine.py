"""Low-Latency ALSA Audio Router & Clip Mixer (Portable Beltpack + Dual-USB modes).

Supports two operating topologies:
1. `portable` (2x Raspberry Pi Zero 2 W beltpacks over Wi-Fi):
   Local Jabra Mic -> Local VoiceProcessor -> UDP WirelessIntercomLink -> Partner Pi
   Partner UDP frames -> JitterBuffer -> Local Clip Mixer -> Kid-Safe PeakStop -> Local Jabra Speaker
2. `dual-usb` (both Jabra USB headsets plugged into a single stationary Pi):
   Mic 0 <-> Speaker 1 via AdaptiveFrameQueue in one process.
"""

from __future__ import annotations

import collections
import logging
import os
import threading
import time
import wave
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .dsp import (
    FRAME_SAMPLES,
    SAMPLE_RATE,
    VoiceProcessor,
    float_to_pcm16,
    kid_safe_limit,
    pcm16_to_float,
)
from .usb_discovery import UsbHeadsetDevice, configure_safe_alsa_mixer

if TYPE_CHECKING:
    from .net_link import WirelessIntercomLink

LOG = logging.getLogger("funkspiel.audio")

try:
    import alsaaudio
except ImportError:  # pragma: no cover
    alsaaudio = None  # type: ignore


@dataclass
class ActiveClip:
    """An audio clip currently being mixed into one or both headset slots."""

    tag: str
    samples: np.ndarray
    pos: int = 0
    gain: float = 0.85
    target_slots: Tuple[int, ...] = (0, 1)


class AdaptiveFrameQueue:
    """Thread-safe low-latency audio queue with automatic USB clock-drift trim."""

    def __init__(self, max_frames: int = 5) -> None:
        self.max_frames = max_frames
        self._q: Deque[np.ndarray] = collections.deque()
        self._lock = threading.Lock()

    def push(self, frame: np.ndarray) -> None:
        with self._lock:
            if len(self._q) >= self.max_frames:
                dropped = self._q.popleft()
                if self._q and len(dropped) == len(self._q[0]) and len(dropped) >= 16:
                    alpha = np.linspace(0.0, 1.0, 16, dtype=np.float32)
                    self._q[0][:16] = dropped[-16:] * (1.0 - alpha) + self._q[0][:16] * alpha
            self._q.append(frame)

    def pop(self, n_samples: int = FRAME_SAMPLES) -> np.ndarray:
        with self._lock:
            if self._q:
                return self._q.popleft()
        return np.zeros(n_samples, dtype=np.float32)

    def clear(self) -> None:
        with self._lock:
            self._q.clear()


class ClipLibrary:
    """Loads & caches `.wav` clips from disk, resampling to 16 kHz mono float32."""

    def __init__(self, assets_dir: str, sample_rate: int = SAMPLE_RATE) -> None:
        self.assets_dir = assets_dir
        self.sample_rate = sample_rate
        self._cache: Dict[str, np.ndarray] = {}
        self._lock = threading.Lock()

    def get(self, rel_path: str) -> Optional[np.ndarray]:
        with self._lock:
            if rel_path in self._cache:
                return self._cache[rel_path]

        full_path = os.path.join(self.assets_dir, rel_path)
        if not os.path.isfile(full_path):
            LOG.warning("Missing audio clip: %s", full_path)
            return None

        try:
            with wave.open(full_path, "rb") as wf:
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                src_rate = wf.getframerate()
                raw = wf.readframes(wf.getnframes())
        except Exception as exc:
            LOG.error("Failed reading WAV %s: %s", full_path, exc)
            return None

        if sampwidth == 2:
            data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif sampwidth == 1:
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            return None

        if channels > 1:
            data = data.reshape(-1, channels).mean(axis=1).astype(np.float32)

        if src_rate != self.sample_rate and len(data) > 0:
            g = int(np.gcd(src_rate, self.sample_rate))
            up = self.sample_rate // g
            down = src_rate // g
            data = signal.resample_poly(data, up, down).astype(np.float32)

        with self._lock:
            self._cache[rel_path] = data
        return data


class IntercomAudioEngine:
    """Full-duplex intercom audio router (supports Wireless Beltpack & Dual-USB)."""

    def __init__(
        self,
        assets_dir: str,
        simulate: bool = False,
        kid_safe_max_volume: float = 0.70,
        local_slot: Optional[int] = None,
        net_link: Optional["WirelessIntercomLink"] = None,
    ) -> None:
        self.assets_dir = assets_dir
        self.simulate = simulate
        self.local_slot = local_slot  # None = dual-usb, 0 = Papa beltpack, 1 = Kind beltpack
        self.net_link = net_link
        self.clips = ClipLibrary(assets_dir, SAMPLE_RATE)

        self.processors: List[VoiceProcessor] = [
            VoiceProcessor(SAMPLE_RATE),
            VoiceProcessor(SAMPLE_RATE),
        ]
        self.cross_queues: List[AdaptiveFrameQueue] = [
            AdaptiveFrameQueue(max_frames=5),
            AdaptiveFrameQueue(max_frames=5),
        ]

        self.intercom_mode: str = "open"
        self.ptt_held: List[bool] = [False, False]
        self.muted: List[bool] = [False, False]
        self.walkie_talkie_color: bool = True

        self.kid_safe_max_volume: float = float(np.clip(kid_safe_max_volume, 0.20, 1.0))
        self.volumes: List[float] = [0.78, min(0.58, self.kid_safe_max_volume)]

        self._clip_lock = threading.Lock()
        self._slot_clips: List[List[ActiveClip]] = [[], []]

        self.devices: List[Optional[UsbHeadsetDevice]] = [None, None]
        self._slot_stops: List[threading.Event] = [threading.Event(), threading.Event()]
        self._slot_threads: List[List[threading.Thread]] = [[], []]
        self._sim_stop = threading.Event()
        self._sim_thread: Optional[threading.Thread] = None
        self.on_slot_error: Optional[Callable[[int, str], None]] = None

    def set_volume(self, slot: int, volume: float) -> float:
        v = float(np.clip(volume, 0.05, 1.0))
        if slot == 1:
            v = min(v, self.kid_safe_max_volume)
        self.volumes[slot] = v
        return v

    def set_kid_safe_ceiling(self, ceiling: float) -> float:
        self.kid_safe_max_volume = float(np.clip(ceiling, 0.20, 1.0))
        if self.volumes[1] > self.kid_safe_max_volume:
            self.volumes[1] = self.kid_safe_max_volume
        return self.kid_safe_max_volume

    def set_intercom_mode(self, mode: str) -> str:
        self.intercom_mode = "ptt" if mode == "ptt" else "open"
        return self.intercom_mode

    def is_mic_open(self, slot: int) -> bool:
        if self.muted[slot]:
            return False
        if self.intercom_mode == "ptt":
            return self.ptt_held[slot]
        return True

    def play_clip(
        self,
        rel_path: str,
        tag: str = "sfx",
        slots: Tuple[int, ...] = (0, 1),
        gain: float = 0.80,
        replace_tag: bool = True,
    ) -> bool:
        samples = self.clips.get(rel_path)
        if samples is None or len(samples) == 0:
            return False

        if self.local_slot is not None:
            # In portable single-headset mode, only queue clips meant for our own slot
            slots = tuple(s for s in slots if s == self.local_slot)
            if not slots:
                return True

        with self._clip_lock:
            for s in slots:
                if s not in (0, 1):
                    continue
                if replace_tag:
                    self._slot_clips[s] = [c for c in self._slot_clips[s] if c.tag != tag]
                self._slot_clips[s].append(
                    ActiveClip(tag=tag, samples=samples, pos=0, gain=gain, target_slots=(s,))
                )
        return True

    def process_captured_frame(self, slot: int, raw_samples: np.ndarray) -> np.ndarray:
        """Process one captured mic frame and route it either over UDP Wi-Fi or local queue."""
        proc = self.processors[slot]
        processed = proc.process(
            raw_samples,
            ptt_active=self.is_mic_open(slot),
            walkie_talkie_color=self.walkie_talkie_color,
        )
        if self.net_link is not None:
            # DTX silence suppression saves Wi-Fi airtime & battery on Pi Zero 2 W
            if proc.is_speaking or float(np.max(np.abs(processed))) > 0.0015:
                self.net_link.send_voice_frame(processed)
        else:
            self.cross_queues[slot].push(processed)
        return processed

    def pull_output_frame(self, slot: int) -> np.ndarray:
        """Fetch incoming partner voice (from UDP JitterBuffer or local queue) & mix clips."""
        if self.net_link is not None:
            incoming = self.net_link.pop_remote_voice_frame(FRAME_SAMPLES)
        else:
            incoming = self.cross_queues[1 - slot].pop(FRAME_SAMPLES)
        return self.mix_output_frame(slot, incoming)

    def mix_output_frame(self, slot: int, incoming_voice: np.ndarray) -> np.ndarray:
        out = incoming_voice.copy()
        n = len(out)

        with self._clip_lock:
            remaining: List[ActiveClip] = []
            for clip in self._slot_clips[slot]:
                avail = len(clip.samples) - clip.pos
                if avail <= 0:
                    continue
                take = min(n, avail)
                out[:take] += clip.samples[clip.pos : clip.pos + take] * clip.gain
                clip.pos += take
                if clip.pos < len(clip.samples):
                    remaining.append(clip)
            self._slot_clips[slot] = remaining

        max_vol = self.volumes[slot]
        if slot == 1:
            max_vol = min(max_vol, self.kid_safe_max_volume)
        return kid_safe_limit(out, max_vol)

    def start(self) -> None:
        if self.simulate:
            self._sim_stop.clear()
            self._sim_thread = threading.Thread(
                target=self._simulation_loop, name="audio-sim", daemon=True
            )
            self._sim_thread.start()

    def stop(self) -> None:
        self._sim_stop.set()
        if self._sim_thread is not None:
            self._sim_thread.join(timeout=0.5)
            self._sim_thread = None
        for slot in (0, 1):
            self.unbind_slot(slot)

    def bind_slot(self, slot: int, device: UsbHeadsetDevice) -> bool:
        self.unbind_slot(slot)
        self.devices[slot] = device

        if self.simulate:
            LOG.info("Simulation mode: bound slot %d -> %s", slot, device.display_label)
            return True

        if alsaaudio is None:
            LOG.error("python3-alsaaudio is not installed!")
            return False

        hw_pct = 82 if slot == 0 else 72
        configure_safe_alsa_mixer(device.alsa_card_index, playback_percent=hw_pct, capture_percent=85)

        stop_ev = threading.Event()
        self._slot_stops[slot] = stop_ev
        self.cross_queues[slot].clear()

        t_cap = threading.Thread(
            target=self._alsa_capture_loop,
            args=(slot, device.alsa_pcm_device, stop_ev),
            name=f"alsa-cap-{slot}",
            daemon=True,
        )
        t_play = threading.Thread(
            target=self._alsa_playback_loop,
            args=(slot, device.alsa_pcm_device, stop_ev),
            name=f"alsa-play-{slot}",
            daemon=True,
        )
        self._slot_threads[slot] = [t_cap, t_play]
        t_cap.start()
        t_play.start()
        LOG.info("Started ALSA full-duplex for Slot %d on %s", slot, device.alsa_pcm_device)
        return True

    def unbind_slot(self, slot: int) -> None:
        self._slot_stops[slot].set()
        for t in self._slot_threads[slot]:
            t.join(timeout=0.6)
        self._slot_threads[slot].clear()
        self.devices[slot] = None
        self.cross_queues[slot].clear()

    def _alsa_capture_loop(self, slot: int, pcm_device: str, stop_ev: threading.Event) -> None:
        pcm = None
        try:
            pcm = alsaaudio.PCM(
                type=alsaaudio.PCM_CAPTURE,
                mode=alsaaudio.PCM_NORMAL,
                device=pcm_device,
                channels=1,
                rate=SAMPLE_RATE,
                format=alsaaudio.PCM_FORMAT_S16_LE,
                periodsize=FRAME_SAMPLES,
                periods=4,
            )
            while not stop_ev.is_set():
                length, raw = pcm.read()
                if length <= 0:
                    continue
                samples = pcm16_to_float(raw)
                if len(samples) != FRAME_SAMPLES:
                    if len(samples) < FRAME_SAMPLES:
                        samples = np.pad(samples, (0, FRAME_SAMPLES - len(samples)))
                    else:
                        samples = samples[:FRAME_SAMPLES]
                self.process_captured_frame(slot, samples)
        except Exception as exc:
            LOG.warning("ALSA capture slot %d (%s) stopped: %s", slot, pcm_device, exc)
            if self.on_slot_error and not stop_ev.is_set():
                self.on_slot_error(slot, str(exc))
        finally:
            if pcm is not None:
                try:
                    pcm.close()
                except Exception:
                    pass

    def _alsa_playback_loop(self, slot: int, pcm_device: str, stop_ev: threading.Event) -> None:
        pcm = None
        try:
            pcm = alsaaudio.PCM(
                type=alsaaudio.PCM_PLAYBACK,
                mode=alsaaudio.PCM_NORMAL,
                device=pcm_device,
                channels=1,
                rate=SAMPLE_RATE,
                format=alsaaudio.PCM_FORMAT_S16_LE,
                periodsize=FRAME_SAMPLES,
                periods=4,
            )
            while not stop_ev.is_set():
                mixed = self.pull_output_frame(slot)
                pcm.write(float_to_pcm16(mixed))
        except Exception as exc:
            LOG.warning("ALSA playback slot %d (%s) stopped: %s", slot, pcm_device, exc)
            if self.on_slot_error and not stop_ev.is_set():
                self.on_slot_error(slot, str(exc))
        finally:
            if pcm is not None:
                try:
                    pcm.close()
                except Exception:
                    pass

    def _simulation_loop(self) -> None:
        frame_dt = FRAME_SAMPLES / float(SAMPLE_RATE)
        silence = np.zeros(FRAME_SAMPLES, dtype=np.float32)
        slots = (self.local_slot,) if self.local_slot is not None else (0, 1)
        while not self._sim_stop.is_set():
            t0 = time.monotonic()
            for slot in slots:
                self.mix_output_frame(slot, silence)
            elapsed = time.monotonic() - t0
            time.sleep(max(0.002, frame_dt - elapsed))
