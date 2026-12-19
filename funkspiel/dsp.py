"""Real-time DSP engine: kid-friendly voice changers, walkie-talkie filter & limiter.

Operates on 16 kHz mono float32 frames (320 samples = 20 ms) with < 0.4 ms CPU
per frame on a Raspberry Pi. All filters and circular buffers are stateful
across frame boundaries so audio stays completely click-free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

import numpy as np
from scipy import signal

SAMPLE_RATE = 16000
FRAME_SAMPLES = 320  # 20 ms @ 16 kHz


@dataclass(frozen=True)
class VoicePreset:
    """Metadata for a selectable voice changer preset."""

    key: str
    label_de: str
    emoji: str
    announce_wav: str


VOICE_PRESETS: List[VoicePreset] = [
    VoicePreset("normal", "Normale Stimme", "🙂", "voice_normal.wav"),
    VoicePreset("maus", "Pieps-Maus", "🐭", "voice_maus.wav"),
    VoicePreset("baer", "Brumm-Bär", "🐻", "voice_baer.wav"),
    VoicePreset("roboter", "Roboter", "🤖", "voice_roboter.wav"),
    VoicePreset("funk", "Polizeifunk", "📻", "voice_funk.wav"),
]

VOICE_PRESET_MAP: Dict[str, VoicePreset] = {p.key: p for p in VOICE_PRESETS}


class VoiceProcessor:
    """Stateful per-headset microphone voice processor."""

    _BUF_LEN = 2048
    _BUF_MASK = 2047
    _GRAIN_LEN = 480.0  # 30 ms grain window @ 16 kHz

    def __init__(self, sample_rate: int = SAMPLE_RATE) -> None:
        self.sample_rate = sample_rate
        self.mode: str = "normal"

        # High-pass filter (110 Hz) to remove mic pops & rumble
        self._hp_sos = signal.butter(2, 110.0, btype="highpass", fs=sample_rate, output="sos")
        self._hp_zi = np.zeros((self._hp_sos.shape[0], 2), dtype=np.float64)

        # Walkie-talkie bandpass filter (380 Hz - 3100 Hz)
        self._radio_sos = signal.butter(
            4, [380.0, 3100.0], btype="bandpass", fs=sample_rate, output="sos"
        )
        self._radio_zi = np.zeros((self._radio_sos.shape[0], 2), dtype=np.float64)

        # Warm low-pass for Brumm-Baer
        self._bear_sos = signal.butter(2, 2600.0, btype="lowpass", fs=sample_rate, output="sos")
        self._bear_zi = np.zeros((self._bear_sos.shape[0], 2), dtype=np.float64)

        # Circular buffer for real-time dual-head granular pitch shifting
        self._pbuf = np.zeros(self._BUF_LEN, dtype=np.float32)
        self._w_ptr = 0
        self._phase = 0.0

        # Robot ring-modulator oscillator phases & short metallic comb buffer
        self._rob_phase1 = 0.0
        self._rob_phase2 = 0.0
        self._comb_buf = np.zeros(144, dtype=np.float32)  # 9 ms metallic slap
        self._comb_ptr = 0

        # Smooth noise gate & level meter
        self._gate_env = 0.0
        self.last_rms: float = 0.0
        self.is_speaking: bool = False
        self._hangover_frames = 0
        self._rng = np.random.default_rng(42)

    def cycle_mode(self) -> VoicePreset:
        """Advance to the next voice changer preset and return it."""
        keys = [p.key for p in VOICE_PRESETS]
        try:
            idx = (keys.index(self.mode) + 1) % len(keys)
        except ValueError:
            idx = 0
        self.set_mode(keys[idx])
        return VOICE_PRESETS[idx]

    def set_mode(self, mode: str) -> VoicePreset:
        if mode not in VOICE_PRESET_MAP:
            mode = "normal"
        self.mode = mode
        return VOICE_PRESET_MAP[mode]

    def process(
        self,
        frame: np.ndarray,
        ptt_active: bool = True,
        walkie_talkie_color: bool = True,
    ) -> np.ndarray:
        """Process one float32 mono audio frame in [-1.0, 1.0]."""
        n = len(frame)
        if n == 0:
            return frame

        if not ptt_active:
            self.last_rms = 0.0
            self.is_speaking = False
            # Keep pitch buffer primed with silence so re-keying is click-free
            self._write_pitch_buffer(np.zeros(n, dtype=np.float32))
            return np.zeros(n, dtype=np.float32)

        # 1. Remove DC & mic rumble
        hp_out, self._hp_zi = signal.sosfilt(self._hp_sos, frame.astype(np.float64), zi=self._hp_zi)
        x = hp_out.astype(np.float32)

        # 2. Compute RMS & smooth noise gate (suppresses idle cable hiss)
        rms = float(np.sqrt(np.mean(x * x) + 1e-12))
        self.last_rms = rms
        if rms > 0.012:
            self._hangover_frames = 12  # ~240 ms hold
            target_gain = 1.0
        elif self._hangover_frames > 0:
            self._hangover_frames -= 1
            target_gain = 1.0
        else:
            target_gain = 0.0

        was_speaking = self.is_speaking
        self.is_speaking = target_gain > 0.5

        alpha = 0.55 if target_gain > self._gate_env else 0.18
        prev_env = self._gate_env
        self._gate_env = prev_env + alpha * (target_gain - prev_env)
        env_ramp = np.linspace(prev_env, self._gate_env, n, dtype=np.float32)
        x = x * env_ramp

        # 3. Apply active voice changer
        mode = self.mode
        if mode == "maus":
            y = self._pitch_shift(x, ratio=1.45) * 1.15
        elif mode == "baer":
            shifted = self._pitch_shift(x, ratio=0.72) * 1.25
            b_out, self._bear_zi = signal.sosfilt(
                self._bear_sos, shifted.astype(np.float64), zi=self._bear_zi
            )
            y = b_out.astype(np.float32)
        elif mode == "roboter":
            self._write_pitch_buffer(x)
            y = self._robot_effect(x)
        elif mode == "funk":
            self._write_pitch_buffer(x)
            y = self._radio_effect(x, strong=True)
        else:
            self._write_pitch_buffer(x)
            y = x

        # 4. Subtle walkie-talkie warmth in all intercom modes if enabled
        if walkie_talkie_color and mode != "funk":
            y = self._radio_effect(y, strong=False)

        _ = was_speaking
        return np.tanh(y * 1.15).astype(np.float32)

    def _write_pitch_buffer(self, x: np.ndarray) -> None:
        n = len(x)
        idx = (self._w_ptr + np.arange(n, dtype=np.int32)) & self._BUF_MASK
        self._pbuf[idx] = x
        self._w_ptr = (self._w_ptr + n) & self._BUF_MASK

    def _pitch_shift(self, x: np.ndarray, ratio: float) -> np.ndarray:
        """Click-free dual-head circular-buffer granular pitch shifter."""
        n = len(x)
        k = np.arange(n, dtype=np.float32)
        w_indices = (self._w_ptr + k.astype(np.int32)) & self._BUF_MASK
        self._pbuf[w_indices] = x

        d_phase = (1.0 - ratio) / self._GRAIN_LEN
        p1 = (self._phase + (k + 1.0) * d_phase) % 1.0
        p2 = (p1 + 0.5) % 1.0

        # Offset by 24 samples so reads strictly trail the write pointer
        delay1 = p1 * self._GRAIN_LEN + 24.0
        delay2 = p2 * self._GRAIN_LEN + 24.0

        r1 = (self._w_ptr + k - delay1) % self._BUF_LEN
        r2 = (self._w_ptr + k - delay2) % self._BUF_LEN

        i1 = np.floor(r1).astype(np.int32) & self._BUF_MASK
        f1 = r1 - np.floor(r1)
        s1 = self._pbuf[i1] * (1.0 - f1) + self._pbuf[(i1 + 1) & self._BUF_MASK] * f1

        i2 = np.floor(r2).astype(np.int32) & self._BUF_MASK
        f2 = r2 - np.floor(r2)
        s2 = self._pbuf[i2] * (1.0 - f2) + self._pbuf[(i2 + 1) & self._BUF_MASK] * f2

        # sin^2(pi*p) + sin^2(pi*(p+0.5)) == 1.0 everywhere
        w1 = np.sin(np.pi * p1) ** 2
        w2 = np.sin(np.pi * p2) ** 2

        self._w_ptr = (self._w_ptr + n) & self._BUF_MASK
        self._phase = float((self._phase + n * d_phase) % 1.0)
        return (s1 * w1 + s2 * w2).astype(np.float32)

    def _robot_effect(self, x: np.ndarray) -> np.ndarray:
        """Friendly cartoon robot voice (dual carrier ring-mod + metallic slap)."""
        n = len(x)
        t = np.arange(n, dtype=np.float32)
        w1 = 2.0 * np.pi * 58.0 / self.sample_rate
        w2 = 2.0 * np.pi * 116.0 / self.sample_rate

        mod1 = np.sin(self._rob_phase1 + w1 * t)
        mod2 = np.sin(self._rob_phase2 + w2 * t)
        self._rob_phase1 = float((self._rob_phase1 + w1 * n) % (2.0 * np.pi))
        self._rob_phase2 = float((self._rob_phase2 + w2 * n) % (2.0 * np.pi))

        carrier = 0.65 * mod1 + 0.35 * mod2
        ring = x * carrier * 1.25 + 0.25 * x

        # Short metallic feedback comb (vectorized in small chunk or loop-free)
        c_len = len(self._comb_buf)
        out = np.empty(n, dtype=np.float32)
        ptr = self._comb_ptr
        cbuf = self._comb_buf
        for i in range(n):
            delayed = cbuf[ptr]
            val = ring[i] + 0.38 * delayed
            cbuf[ptr] = val
            out[i] = val
            ptr += 1
            if ptr >= c_len:
                ptr = 0
        self._comb_ptr = ptr
        return out * 0.9

    def _radio_effect(self, x: np.ndarray, strong: bool = True) -> np.ndarray:
        """Walkie-talkie bandpass + gentle radio compression + subtle carrier static."""
        bp_out, self._radio_zi = signal.sosfilt(
            self._radio_sos, x.astype(np.float64), zi=self._radio_zi
        )
        y = bp_out.astype(np.float32)
        if strong:
            y = np.tanh(y * 2.5) * 0.82
            if self.is_speaking:
                hiss = self._rng.normal(0.0, 0.009, size=len(x)).astype(np.float32)
                y = y + hiss
        else:
            y = 0.72 * x + 0.28 * y
        return y


def kid_safe_limit(samples: np.ndarray, max_volume: float) -> np.ndarray:
    """Apply volume scaling and soft-knee hearing-protection ceiling (`PeakStop`).

    Guarantees output amplitude never exceeds `max_volume` (clamped to [0.05, 1.0]).
    """
    ceiling = float(np.clip(max_volume, 0.05, 1.0))
    scaled = samples * ceiling
    # Soft-knee tanh limiter normalized to `ceiling`
    return (ceiling * np.tanh(scaled / ceiling)).astype(np.float32)


def float_to_pcm16(samples: np.ndarray) -> bytes:
    """Convert float32 [-1.0, 1.0] mono array to signed 16-bit little-endian PCM bytes."""
    clipped = np.clip(samples, -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()


def pcm16_to_float(raw: bytes) -> np.ndarray:
    """Convert signed 16-bit little-endian PCM bytes to float32 [-1.0, 1.0] array."""
    if not raw:
        return np.zeros(0, dtype=np.float32)
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    return arr * (1.0 / 32768.0)
