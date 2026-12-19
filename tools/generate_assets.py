#!/usr/bin/env python3
"""Generate all offline WAV sound effects & German voice riddles for Jabra Funkspiel.

Uses `pico2wave -l de-DE` (natural German female voice) if available, with
automatic fallback to `espeak-ng -v de`, plus pure-NumPy/SciPy acoustic
synthesis for sirens, helicopters, animals, walkie-talkie squelch, and chimes.

Can also personalize voice greetings with `--child-name "Name"`.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
import wave
from typing import List

import numpy as np
from scipy import signal

SR = 16000


def save_wav(path: str, samples: np.ndarray, sample_rate: int = SR) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    if peak > 0.96:
        samples = samples * (0.94 / peak)
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())


def load_wav_16k(path: str) -> np.ndarray:
    with wave.open(path, "rb") as wf:
        ch = wf.getnchannels()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    if rate != SR and len(arr) > 0:
        g = int(np.gcd(rate, SR))
        arr = signal.resample_poly(arr, SR // g, rate // g).astype(np.float32)
    return arr


def fade_edges(x: np.ndarray, ms: float = 12.0) -> np.ndarray:
    n_fade = min(int(SR * ms / 1000.0), len(x) // 2)
    if n_fade <= 1:
        return x
    y = x.copy()
    ramp = np.linspace(0.0, 1.0, n_fade, dtype=np.float32)
    y[:n_fade] *= ramp
    y[-n_fade:] *= ramp[::-1]
    return y


def silence(sec: float) -> np.ndarray:
    return np.zeros(int(SR * sec), dtype=np.float32)


# ----------------------------------------------------------------------
# Procedural Sound Effects (16 kHz float32)
# ----------------------------------------------------------------------


def synth_squelch(duration: float = 0.09, amp: float = 0.24, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, 1.0, int(SR * duration)).astype(np.float32)
    sos = signal.butter(3, [650.0, 3200.0], btype="bandpass", fs=SR, output="sos")
    shaped = signal.sosfilt(sos, noise).astype(np.float32)
    shaped = shaped / (np.max(np.abs(shaped)) + 1e-6) * amp
    return fade_edges(shaped, 8.0)


def synth_ptt_on() -> np.ndarray:
    t = np.arange(int(SR * 0.055), dtype=np.float32) / SR
    chirp = 0.35 * np.sin(2 * np.pi * (1200.0 * t + 3500.0 * t * t))
    return fade_edges(chirp, 6.0)


def synth_roger_beep() -> np.ndarray:
    sq = synth_squelch(0.08, amp=0.22, seed=7)
    t1 = np.arange(int(SR * 0.055), dtype=np.float32) / SR
    t2 = np.arange(int(SR * 0.075), dtype=np.float32) / SR
    b1 = fade_edges(0.42 * np.sin(2 * np.pi * 1568.0 * t1), 6.0)
    b2 = fade_edges(0.42 * np.sin(2 * np.pi * 1975.0 * t2), 6.0)
    return np.concatenate([sq, silence(0.015), b1, silence(0.015), b2])


def synth_funkruf() -> np.ndarray:
    """Friendly walkie-talkie double ring chirp."""
    parts: List[np.ndarray] = []
    for freq in (1174.0, 1480.0, 1760.0):
        t = np.arange(int(SR * 0.085), dtype=np.float32) / SR
        tone = fade_edges(0.48 * np.sin(2 * np.pi * freq * t), 8.0)
        parts.extend([tone, silence(0.03)])
    parts.append(synth_squelch(0.07, 0.20, seed=11))
    return np.concatenate(parts)


def synth_police_siren() -> np.ndarray:
    """Authentic German Tatü-Tata (440 Hz / 587 Hz) police horn."""
    notes = [440.0, 587.33, 440.0, 587.33, 440.0, 587.33]
    chunks: List[np.ndarray] = []
    for idx, f0 in enumerate(notes):
        dur = 0.42
        t = np.arange(int(SR * dur), dtype=np.float32) / SR
        # Warm brass harmonics without harshness
        wave_tone = (
            0.55 * np.sin(2 * np.pi * f0 * t)
            + 0.24 * np.sin(2 * np.pi * 2 * f0 * t)
            + 0.12 * np.sin(2 * np.pi * 3 * f0 * t)
        )
        # Gentle distance swell
        env = 0.85 + 0.15 * np.sin(np.pi * idx / len(notes))
        chunks.append(fade_edges((wave_tone * env * 0.72).astype(np.float32), 18.0))
    return np.concatenate(chunks)


def synth_firetruck() -> np.ndarray:
    """Deep firefighter Martinshorn (370 Hz / 494 Hz) + bright fire bell."""
    notes = [370.0, 493.88, 370.0, 493.88]
    chunks: List[np.ndarray] = []
    for f0 in notes:
        dur = 0.50
        t = np.arange(int(SR * dur), dtype=np.float32) / SR
        horn = (
            0.50 * np.sin(2 * np.pi * f0 * t)
            + 0.30 * np.sin(2 * np.pi * 2 * f0 * t)
            + 0.15 * np.sin(2 * np.pi * 3 * f0 * t)
        )
        # Overlay subtle rapid fire-bell dings
        bell_env = np.exp(-28.0 * (t % 0.125))
        bell = 0.16 * bell_env * np.sin(2 * np.pi * 2480.0 * t)
        chunks.append(fade_edges((horn * 0.68 + bell).astype(np.float32), 20.0))
    return np.concatenate(chunks)


def synth_helicopter() -> np.ndarray:
    """Realistic helicopter rotor blade thump + turbine hum flyover."""
    dur = 2.6
    n = int(SR * dur)
    t = np.arange(n, dtype=np.float32) / SR
    rng = np.random.default_rng(19)
    noise = rng.normal(0.0, 1.0, n).astype(np.float32)

    # Low rotor thump filter
    sos_low = signal.butter(3, [55.0, 480.0], btype="bandpass", fs=SR, output="sos")
    thump_base = signal.sosfilt(sos_low, noise).astype(np.float32)

    # 13.5 Hz main blade chop
    blade_mod = (0.5 + 0.5 * np.sin(2 * np.pi * 13.5 * t)) ** 3
    # Turbine whine with slight Doppler sweep
    f_turb = 215.0 - 25.0 * (t / dur)
    phase_turb = 2 * np.pi * np.cumsum(f_turb) / SR
    turbine = 0.16 * np.sin(phase_turb) + 0.08 * np.sin(2.0 * phase_turb)

    flyover_env = np.sin(np.pi * t / dur) ** 0.6
    heli = (thump_base * blade_mod * 1.6 + turbine) * flyover_env
    heli = heli / (np.max(np.abs(heli)) + 1e-6) * 0.78
    return fade_edges(heli.astype(np.float32), 35.0)


def _single_bark(pitch_mul: float = 1.0, dur: float = 0.21, seed: int = 3) -> np.ndarray:
    n = int(SR * dur)
    t = np.linspace(0.0, 1.0, n, dtype=np.float32)
    f0 = pitch_mul * (220.0 + 190.0 * np.sin(np.pi * (t ** 0.65)))
    phase = 2 * np.pi * np.cumsum(f0) / SR
    glottal = (
        0.55 * np.sin(phase)
        + 0.35 * np.sin(2 * phase)
        + 0.22 * np.sin(3 * phase)
        + 0.12 * np.sin(4 * phase)
    )
    rng = np.random.default_rng(seed)
    breath = rng.normal(0.0, 0.28, n).astype(np.float32)
    raw = glottal + breath
    sos = signal.butter(2, [350.0, 1900.0], btype="bandpass", fs=SR, output="sos")
    shaped = signal.sosfilt(sos, raw).astype(np.float32)
    env = (t ** 0.25) * np.exp(-5.2 * t) * 2.4
    out = np.tanh(shaped * env * 1.4) * 0.78
    return fade_edges(out.astype(np.float32), 8.0)


def synth_dog() -> np.ndarray:
    """Friendly dog barking: 'Wuff! ... Wuff-Wuff!'"""
    return np.concatenate(
        [
            _single_bark(1.0, 0.22, 3),
            silence(0.24),
            _single_bark(1.08, 0.18, 4),
            silence(0.09),
            _single_bark(0.96, 0.25, 5),
        ]
    )


def _single_meow(dur: float = 0.78, pitch_base: float = 520.0) -> np.ndarray:
    n = int(SR * dur)
    t = np.linspace(0.0, 1.0, n, dtype=np.float32)
    # Classic 'Mii-aaau' pitch contour + slight vibrato
    f0 = pitch_base * (0.85 + 0.38 * np.sin(np.pi * (t ** 0.75))) + 9.0 * np.sin(2 * np.pi * 6.5 * t)
    phase = 2 * np.pi * np.cumsum(f0) / SR
    harmonics = (
        0.52 * np.sin(phase)
        + 0.34 * np.sin(2 * phase)
        + 0.20 * np.sin(3 * phase)
        + 0.10 * np.sin(4 * phase)
    )
    sos = signal.butter(2, [480.0, 2900.0], btype="bandpass", fs=SR, output="sos")
    voiced = signal.sosfilt(sos, harmonics).astype(np.float32)
    env = np.maximum(0.0, np.sin(np.pi * t)) ** 0.55
    return fade_edges((voiced * env * 0.85).astype(np.float32), 18.0)


def synth_cat() -> np.ndarray:
    """Cute kitten double meow."""
    return np.concatenate(
        [
            _single_meow(0.72, 540.0),
            silence(0.22),
            _single_meow(0.85, 495.0),
        ]
    )


def _single_quack(dur: float = 0.20, f_start: float = 340.0) -> np.ndarray:
    n = int(SR * dur)
    t = np.linspace(0.0, 1.0, n, dtype=np.float32)
    f0 = f_start * (1.05 - 0.28 * t)
    phase = 2 * np.pi * np.cumsum(f0) / SR
    # Nasal pulse-like reed waveform (rich odd/even harmonics)
    reed = np.zeros(n, dtype=np.float32)
    for k in range(1, 9):
        reed += (1.0 / (k ** 0.7)) * np.sin(k * phase)
    sos = signal.butter(3, [750.0, 2400.0], btype="bandpass", fs=SR, output="sos")
    nasal = signal.sosfilt(sos, reed).astype(np.float32)
    env = np.maximum(0.0, np.sin(np.pi * (t ** 0.5))) ** 1.1
    out = nasal / (np.max(np.abs(nasal)) + 1e-6) * env * 0.78
    return fade_edges(out.astype(np.float32), 8.0)


def synth_duck() -> np.ndarray:
    """Playful quacking duck: 'Quak! Quak-Quak!'"""
    return np.concatenate(
        [
            _single_quack(0.22, 345.0),
            silence(0.14),
            _single_quack(0.17, 365.0),
            silence(0.08),
            _single_quack(0.24, 330.0),
        ]
    )


def synth_alarm() -> np.ndarray:
    """Fun secret-headquarters alert chime."""
    chunks: List[np.ndarray] = []
    for _ in range(3):
        t = np.arange(int(SR * 0.26), dtype=np.float32) / SR
        f = 720.0 + 480.0 * (t / 0.26)
        ph = 2 * np.pi * np.cumsum(f) / SR
        sweep = fade_edges((0.48 * np.sin(ph) + 0.16 * np.sin(2 * ph)).astype(np.float32), 10.0)
        chunks.extend([sweep, silence(0.05)])
    return np.concatenate(chunks)


def synth_jubel() -> np.ndarray:
    """Cheerful celebration melody (C-E-G-C6 fanfare!)."""
    melody = [(523.25, 0.13), (659.25, 0.13), (783.99, 0.13), (1046.50, 0.36)]
    chunks: List[np.ndarray] = []
    for freq, dur in melody:
        t = np.arange(int(SR * dur), dtype=np.float32) / SR
        env = np.exp(-3.2 * t)
        note = (0.52 * np.sin(2 * np.pi * freq * t) + 0.20 * np.sin(2 * np.pi * 2 * freq * t)) * env
        chunks.extend([fade_edges(note.astype(np.float32), 8.0), silence(0.025)])
    return np.concatenate(chunks)


def synth_thinking_ticks(duration: float = 3.6) -> np.ndarray:
    """Gentle playful xylophone thinking ticks while the child guesses the riddle."""
    chunks: List[np.ndarray] = []
    freqs = [784.0, 987.77]
    steps = int(duration / 0.6)
    for i in range(steps):
        f = freqs[i % 2]
        t = np.arange(int(SR * 0.08), dtype=np.float32) / SR
        ping = fade_edges((0.20 * np.exp(-25.0 * t) * np.sin(2 * np.pi * f * t)).astype(np.float32), 5.0)
        chunks.extend([ping, silence(0.52)])
    return np.concatenate(chunks)


# ----------------------------------------------------------------------
# German Offline Speech Synthesis (pico2wave -> espeak-ng fallback)
# ----------------------------------------------------------------------


def tts_german_16k(text: str, radio_dispatch: bool = True) -> np.ndarray:
    """Render German speech at 16 kHz float32 with optional Funk-Zentrale warmth."""
    has_pico = shutil.which("pico2wave") is not None
    has_espeak = shutil.which("espeak-ng") is not None or shutil.which("espeak") is not None

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        if has_pico:
            subprocess.run(
                ["pico2wave", "-l", "de-DE", "-w", tmp_path, text],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif has_espeak:
            exe = "espeak-ng" if shutil.which("espeak-ng") else "espeak"
            subprocess.run(
                [exe, "-v", "de", "-s", "145", "-p", "58", "-w", tmp_path, text],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            raise RuntimeError("Neither pico2wave nor espeak-ng found!")

        voice = load_wav_16k(tmp_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    if len(voice) == 0:
        return silence(0.2)

    if radio_dispatch:
        # Subtle walkie-talkie dispatcher clarity (keeps full intelligibility for 3-6 yr olds!)
        sos = signal.butter(2, [240.0, 4400.0], btype="bandpass", fs=SR, output="sos")
        voice = signal.sosfilt(sos, voice).astype(np.float32)
        voice = np.tanh(voice * 1.45).astype(np.float32)

    peak = float(np.max(np.abs(voice))) + 1e-6
    return fade_edges((voice / peak * 0.84).astype(np.float32), 10.0)


def generate_all(assets_dir: str, child_name: str = "") -> None:
    sfx_dir = os.path.join(assets_dir, "sfx")
    voices_dir = os.path.join(assets_dir, "voices")
    os.makedirs(sfx_dir, exist_ok=True)
    os.makedirs(voices_dir, exist_ok=True)

    print("1/3 Synthesizing walkie-talkie & vehicle/animal sound effects...")
    sirene = synth_police_siren()
    feuerwehr = synth_firetruck()
    heli = synth_helicopter()
    hund = synth_dog()
    katze = synth_cat()
    ente = synth_duck()
    alarm = synth_alarm()
    jubel = synth_jubel()
    funkruf = synth_funkruf()
    ptt_on = synth_ptt_on()
    roger = synth_roger_beep()

    save_wav(os.path.join(sfx_dir, "sirene.wav"), sirene)
    save_wav(os.path.join(sfx_dir, "feuerwehr.wav"), feuerwehr)
    save_wav(os.path.join(sfx_dir, "heli.wav"), heli)
    save_wav(os.path.join(sfx_dir, "hund.wav"), hund)
    save_wav(os.path.join(sfx_dir, "katze.wav"), katze)
    save_wav(os.path.join(sfx_dir, "ente.wav"), ente)
    save_wav(os.path.join(sfx_dir, "alarm.wav"), alarm)
    save_wav(os.path.join(sfx_dir, "jubel.wav"), jubel)
    save_wav(os.path.join(sfx_dir, "funkruf.wav"), funkruf)
    save_wav(os.path.join(sfx_dir, "ptt_on.wav"), ptt_on)
    save_wav(os.path.join(sfx_dir, "roger_beep.wav"), roger)

    print("2/3 Synthesizing German voice changer & startup announcements...")
    team_greeting = (
        f"Hallo {child_name}! Funkstation bereit! Viel Spaß beim Funken!"
        if child_name.strip()
        else "Achtung Funk-Team! Funkstation bereit! Viel Spaß beim Funken!"
    )

    short_prompts = {
        "ready.wav": np.concatenate([funkruf, silence(0.1), tts_german_16k(team_greeting), silence(0.08), roger]),
        "headset_connected.wav": np.concatenate([ptt_on, silence(0.08), tts_german_16k("Funk-Headset verbunden!")]),
        "peer_connected.wav": np.concatenate([funkruf, silence(0.08), tts_german_16k("Funkverbindung steht! Ihr könnt losfunken!"), silence(0.06), roger]),
        "peer_lost.wav": np.concatenate([synth_squelch(0.12, 0.25, 33), silence(0.08), tts_german_16k("Funkpartner außer Reichweite.")]),
        "voice_normal.wav": tts_german_16k("Normale Stimme!", radio_dispatch=False),
        "voice_maus.wav": tts_german_16k("Pieps-Maus Stimme!", radio_dispatch=False),
        "voice_baer.wav": tts_german_16k("Brumm-Bär Stimme!", radio_dispatch=False),
        "voice_roboter.wav": tts_german_16k("Roboter Stimme!", radio_dispatch=False),
        "voice_funk.wav": tts_german_16k("Polizeifunk Stimme!", radio_dispatch=True),
        "mode_open.wav": np.concatenate([ptt_on, silence(0.06), tts_german_16k("Dauer-Funk aktiv. Ihr hört euch immer!")]),
        "mode_ptt.wav": np.concatenate([ptt_on, silence(0.06), tts_german_16k("Walkie-Talkie Modus. Runden Knopf drücken zum Sprechen!")]),
    }
    for fname, audio in short_prompts.items():
        save_wav(os.path.join(voices_dir, fname), audio)

    print("3/3 Synthesizing 8 interactive German sound riddles & co-op missions (ages 3-6)...")
    sq_intro = np.concatenate([synth_squelch(0.08, 0.22, 21), silence(0.08)])
    ticks = synth_thinking_ticks(3.6)

    def build_sound_riddle(intro_de: str, mystery_sfx: np.ndarray, answer_de: str) -> np.ndarray:
        return np.concatenate(
            [
                sq_intro,
                tts_german_16k(intro_de),
                silence(0.25),
                mystery_sfx,
                silence(0.20),
                ticks,
                tts_german_16k(answer_de),
                silence(0.10),
                jubel,
                silence(0.08),
                roger,
            ]
        )

    def build_coop_mission(mission_de: str, wait_sec: float, outro_de: str) -> np.ndarray:
        return np.concatenate(
            [
                sq_intro,
                tts_german_16k(mission_de),
                silence(0.15),
                synth_thinking_ticks(wait_sec),
                tts_german_16k(outro_de),
                silence(0.08),
                roger,
            ]
        )

    riddles = {
        "riddle_katze.wav": build_sound_riddle(
            "Hier spricht die Funk-Zentrale! Hört mal genau hin. Welches Tier hat sich im Funkwagen versteckt?",
            katze,
            "Habt ihr es erkannt? Ja, eine kleine Katze! Super geraten!",
        ),
        "riddle_hund.wav": build_sound_riddle(
            "Funkspruch an euch beide! Wer bellt denn da draußen vor der Tür? Hört gut zu!",
            hund,
            "Genau, das ist der lustige Hund Bello! Wuff Wuff!",
        ),
        "riddle_feuerwehr.wav": build_sound_riddle(
            "Achtung, Einsatz! Welches große rote Auto fährt denn da mit Sirene vorbei?",
            feuerwehr,
            "Richtig, die Feuerwehr ist unterwegs! Klasse erkannt!",
        ),
        "riddle_heli.wav": build_sound_riddle(
            "Schaut mal nach oben zum Himmel! Was fliegt denn da über eurem Haus?",
            heli,
            "Jawohl, der Polizei-Hubschrauber! Guten Flug!",
        ),
        "riddle_ente.wav": build_sound_riddle(
            "Nanu, wer watschelt denn da gemütlich über den Zebrastreifen? Hört mal!",
            ente,
            "Eine lustige kleine Ente! Quak Quak!",
        ),
        "riddle_farbe_rot.wav": build_coop_mission(
            "Geheimauftrag aus der Zentrale! Schaut euch schnell um: Findet ihr etwas Rotes im Zimmer? Sagt es euch über Funk!",
            4.8,
            "Spitze gemacht, ihr Super-Spürnasen! Auftrag erledigt!",
        ),
        "riddle_tierstimme.wav": np.concatenate(
            [
                sq_intro,
                tts_german_16k(
                    "Lach-Auftrag aus der Zentrale! Macht jetzt beide abwechselnd euer lustigstes Tiergeräusch ins Mikrofon! Drei, zwei, eins, los!"
                ),
                silence(0.10),
                jubel,
                roger,
            ]
        ),
        "riddle_geheimwort.wav": np.concatenate(
            [
                sq_intro,
                tts_german_16k(
                    "Flüster-Funk! Flüstert euch jetzt ganz leise euer Lieblingsessen durchs Headset zu, sodass es niemand sonst hört!"
                ),
                silence(0.10),
                roger,
            ]
        ),
    }

    for fname, audio in riddles.items():
        save_wav(os.path.join(voices_dir, fname), audio)

    print(f"Done! Generated {len(os.listdir(sfx_dir))} SFX and {len(os.listdir(voices_dir))} German voice clips in {assets_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate offline audio assets for Jabra Funkspiel.")
    default_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "assets"))
    parser.add_argument("--assets-dir", default=default_dir, help="Target assets directory")
    parser.add_argument("--child-name", default="", help="Optional child's first name for personalized greeting")
    args = parser.parse_args()
    generate_all(args.assets_dir, child_name=args.child_name)


if __name__ == "__main__":
    main()
