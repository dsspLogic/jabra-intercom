"""Zero-dependency offline Web Soundboard & Parent Control Panel (`:8080`).

Designed for two users:
1. Children aged 3-6 (no reading required: huge tactile picture buttons for
   Sirene, Helicopter, Dog, Cat, Duck, Riddles, and Mouse/Bear/Robot voices).
2. Parents (collapsible settings drawer at bottom: Dauer-Funk vs. Walkie-Talkie
   mode, Kid-Safe PeakStop volume limit, live USB headset & mic status).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import urlparse

from .game_logic import FunkspielController

LOG = logging.getLogger("funkspiel.web")

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
  <title>Funk-Station – Kinder-Intercom &amp; Geräusche-Spiel</title>
  <meta name="description" content="Kinderfreundliche Funkstation mit Soundboard, Stimmverzerrer und Geräusche-Rätseln für zwei Jabra USB-Headsets." />
  <style>
    :root {
      --bg: hsl(42, 38%, 95%);
      --surface: hsl(40, 45%, 99%);
      --surface-warm: hsl(38, 35%, 91%);
      --ink: hsl(215, 28%, 17%);
      --ink-muted: hsl(215, 16%, 44%);
      --border: hsl(36, 22%, 82%);
      --shadow-edge: hsl(36, 22%, 76%);
      --blue-tile: hsl(206, 78%, 93%);
      --blue-edge: hsl(206, 52%, 72%);
      --amber-tile: hsl(38, 92%, 91%);
      --amber-edge: hsl(35, 68%, 68%);
      --green-tile: hsl(146, 54%, 91%);
      --green-edge: hsl(146, 42%, 64%);
      --coral-tile: hsl(8, 84%, 93%);
      --coral-edge: hsl(8, 58%, 72%);
      --active-ring: hsl(148, 62%, 38%);
      --danger: hsl(4, 74%, 52%);
    }

    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }

    body {
      margin: 0;
      padding: 0;
      background-color: var(--bg);
      background-image: radial-gradient(hsl(36, 24%, 87%) 1px, transparent 1px);
      background-size: 20px 20px;
      color: var(--ink);
      font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      line-height: 1.4;
    }

    .wrap {
      max-width: 880px;
      margin: 0 auto;
      padding: 16px 16px 40px;
    }

    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 18px;
      background: var(--surface);
      border: 2px solid var(--border);
      border-bottom-width: 4px;
      border-radius: 20px;
      margin-bottom: 18px;
    }

    h1 {
      margin: 0;
      font-size: 1.35rem;
      font-weight: 800;
      letter-spacing: -0.02em;
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .headset-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }

    .hs-badge {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.85rem;
      font-weight: 700;
      background: var(--surface-warm);
      border: 1.5px solid var(--border);
    }

    .dot {
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: hsl(0, 0%, 68%);
      transition: transform 0.15s ease, background-color 0.15s ease;
    }
    .dot.ok { background: hsl(145, 63%, 40%); }
    .dot.talk { background: hsl(32, 95%, 50%); transform: scale(1.35); }

    section {
      margin-bottom: 22px;
    }

    .sec-title {
      font-size: 1.05rem;
      font-weight: 800;
      margin: 0 0 10px 4px;
      display: flex;
      align-items: center;
      gap: 8px;
      color: var(--ink);
    }

    /* Tactile toy button grid for 3-6 year olds */
    .sfx-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
    }

    @media (max-width: 640px) {
      .sfx-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    .toy-btn {
      appearance: none;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 16px 10px;
      min-height: 112px;
      border-radius: 22px;
      background: var(--blue-tile);
      border: 2px solid var(--blue-edge);
      box-shadow: 0 5px 0 var(--blue-edge);
      color: var(--ink);
      font-family: inherit;
      transition: transform 0.08s ease, box-shadow 0.08s ease;
      user-select: none;
    }

    .toy-btn.warm {
      background: var(--amber-tile);
      border-color: var(--amber-edge);
      box-shadow: 0 5px 0 var(--amber-edge);
    }

    .toy-btn.coral {
      background: var(--coral-tile);
      border-color: var(--coral-edge);
      box-shadow: 0 5px 0 var(--coral-edge);
    }

    .toy-btn.green {
      background: var(--green-tile);
      border-color: var(--green-edge);
      box-shadow: 0 5px 0 var(--green-edge);
    }

    .toy-btn:active, .toy-btn.pressed {
      transform: translateY(4px);
      box-shadow: 0 1px 0 var(--shadow-edge);
    }

    .toy-emoji {
      font-size: 2.75rem;
      line-height: 1.05;
    }

    .toy-label {
      font-size: 0.9rem;
      font-weight: 700;
      text-align: center;
    }

    /* Two-player Voice Changer strip */
    .players-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }
    @media (max-width: 680px) {
      .players-grid { grid-template-columns: 1fr; }
    }

    .player-panel {
      background: var(--surface);
      border: 2px solid var(--border);
      border-bottom-width: 4px;
      border-radius: 22px;
      padding: 14px;
    }

    .player-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 10px;
    }

    .player-name {
      font-size: 1.05rem;
      font-weight: 800;
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .voice-row {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 7px;
    }

    .voice-btn {
      appearance: none;
      cursor: pointer;
      padding: 10px 4px;
      border-radius: 16px;
      border: 2px solid var(--border);
      background: var(--surface-warm);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 4px;
      font-family: inherit;
      color: var(--ink);
      transition: transform 0.08s ease, background-color 0.12s ease;
    }

    .voice-btn:active { transform: scale(0.95); }

    .voice-btn.active {
      background: var(--green-tile);
      border-color: var(--active-ring);
      box-shadow: inset 0 0 0 1px var(--active-ring);
    }

    .voice-btn .v-em { font-size: 1.75rem; line-height: 1.1; }
    .voice-btn .v-lb { font-size: 0.72rem; font-weight: 700; text-align: center; }

    /* Riddles grid */
    .riddle-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
    }
    @media (max-width: 640px) {
      .riddle-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    /* Parent Settings Drawer */
    details.parent-box {
      background: var(--surface);
      border: 2px solid var(--border);
      border-radius: 18px;
      padding: 12px 16px;
      margin-top: 24px;
    }

    details.parent-box summary {
      cursor: pointer;
      font-weight: 800;
      font-size: 0.95rem;
      color: var(--ink-muted);
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    .parent-controls {
      margin-top: 14px;
      padding-top: 14px;
      border-top: 1.5px solid var(--border);
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
    }
    @media (max-width: 640px) {
      .parent-controls { grid-template-columns: 1fr; }
    }

    .ctrl-group {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .ctrl-group label {
      font-size: 0.85rem;
      font-weight: 700;
      color: var(--ink);
      display: flex;
      justify-content: space-between;
    }

    .mode-switch {
      display: flex;
      gap: 8px;
    }

    .mode-btn {
      flex: 1;
      padding: 9px 10px;
      border-radius: 12px;
      border: 2px solid var(--border);
      background: var(--surface-warm);
      font-weight: 700;
      font-size: 0.85rem;
      cursor: pointer;
      color: var(--ink);
    }

    .mode-btn.active {
      background: var(--blue-tile);
      border-color: hsl(206, 65%, 45%);
    }

    input[type="range"] {
      width: 100%;
      accent-color: hsl(206, 70%, 45%);
    }

    .log-list {
      margin-top: 12px;
      font-size: 0.8rem;
      color: var(--ink-muted);
      max-height: 120px;
      overflow-y: auto;
      background: var(--surface-warm);
      border-radius: 10px;
      padding: 8px 10px;
    }
    .log-item { padding: 2px 0; }
  </style>
</head>
<body>
  <main class="wrap">
    <header>
      <h1>📻 Unsere Funk-Station</h1>
      <div class="headset-pills" id="headset-pills">
        <span class="hs-badge"><span class="dot" id="dot-0"></span><span id="hs-name-0">Headset 1</span></span>
        <span class="hs-badge"><span class="dot" id="dot-1"></span><span id="hs-name-1">Headset 2</span></span>
      </div>
    </header>

    <section aria-labelledby="sfx-heading">
      <h2 class="sec-title" id="sfx-heading">🔊 Lustige Funk-Geräusche</h2>
      <div class="sfx-grid" id="sfx-grid"></div>
    </section>

    <section aria-labelledby="voices-heading">
      <h2 class="sec-title" id="voices-heading">🎭 Lustige Stimmen</h2>
      <div class="players-grid" id="players-grid"></div>
    </section>

    <section aria-labelledby="riddles-heading">
      <h2 class="sec-title" id="riddles-heading">🕵️‍♀️ Funksprüche &amp; Geräusche-Rätsel</h2>
      <div class="riddle-grid" id="riddle-grid"></div>
    </section>

    <details class="parent-box" id="parent-settings">
      <summary>
        <span>⚙️ Eltern-Einstellungen, Gehörschutz &amp; Headset-Status</span>
        <span>▾</span>
      </summary>
      <div class="parent-controls">
        <div class="ctrl-group">
          <label>Funk-Modus</label>
          <div class="mode-switch">
            <button type="button" class="mode-btn" id="btn-mode-open" onclick="setMode('open')">
              🟢 Dauer-Funk (3–5 J.)
            </button>
            <button type="button" class="mode-btn" id="btn-mode-ptt" onclick="setMode('ptt')">
              🎙️ Walkie-Talkie (Knopf halten)
            </button>
          </div>
        </div>

        <div class="ctrl-group">
          <label for="vol-ceiling">
            <span>🛡️ Kinder-Gehörschutz-Limit (Headset 2)</span>
            <span id="lbl-ceiling">70%</span>
          </label>
          <input id="vol-ceiling" type="range" min="25" max="100" step="5" value="70"
                 onchange="setCeiling(this.value)" oninput="document.getElementById('lbl-ceiling').textContent=this.value+'%'" />
        </div>

        <div class="ctrl-group">
          <label for="vol-0">
            <span id="lbl-vol-name-0">Lautstärke Papa (Headset 1)</span>
            <span id="lbl-vol-0">78%</span>
          </label>
          <input id="vol-0" type="range" min="10" max="100" step="2" value="78"
                 onchange="setVolume(0, this.value)" oninput="document.getElementById('lbl-vol-0').textContent=this.value+'%'" />
        </div>

        <div class="ctrl-group">
          <label for="vol-1">
            <span id="lbl-vol-name-1">Lautstärke Tochter (Headset 2)</span>
            <span id="lbl-vol-1">58%</span>
          </label>
          <input id="vol-1" type="range" min="10" max="100" step="2" value="58"
                 onchange="setVolume(1, this.value)" oninput="document.getElementById('lbl-vol-1').textContent=this.value+'%'" />
        </div>
      </div>

      <div class="log-list" id="device-details"></div>
      <div class="log-list" id="event-log"></div>
    </details>
  </main>

  <script>
    let initialized = false;

    async function postAction(payload) {
      try {
        const res = await fetch('/api/action', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (res.ok) {
          const snap = await res.json();
          renderSnapshot(snap);
        }
      } catch (e) {
        console.error(e);
      }
    }

    function setMode(m) { postAction({action: 'mode', mode: m}); }
    function setVolume(slot, pct) { postAction({action: 'volume', slot: slot, volume: Number(pct) / 100}); }
    function setCeiling(pct) { postAction({action: 'kid_ceiling', ceiling: Number(pct) / 100}); }

    function buildInitialGrids(snap) {
      const sfxGrid = document.getElementById('sfx-grid');
      sfxGrid.innerHTML = '';
      const colors = ['coral', 'blue', 'warm', 'warm', 'green', 'coral', 'green', 'blue'];
      snap.sfx.forEach((item, idx) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'sfx-btn-' + item.key;
        const c = colors[idx % colors.length];
        btn.className = 'toy-btn ' + (c === 'blue' ? '' : c);
        btn.innerHTML = `<span class="toy-emoji">${item.emoji}</span><span class="toy-label">${item.label}</span>`;
        btn.onclick = () => postAction({action: 'sfx', key: item.key});
        sfxGrid.appendChild(btn);
      });

      const riddleGrid = document.getElementById('riddle-grid');
      riddleGrid.innerHTML = '';
      snap.riddles.forEach((item) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'riddle-btn-' + item.key;
        btn.className = 'toy-btn green';
        btn.innerHTML = `<span class="toy-emoji">${item.emoji}</span><span class="toy-label">${item.label}</span>`;
        btn.onclick = () => postAction({action: 'riddle', key: item.key});
        riddleGrid.appendChild(btn);
      });

      const playersGrid = document.getElementById('players-grid');
      playersGrid.innerHTML = '';
      snap.slots.forEach((slot) => {
        const panel = document.createElement('div');
        panel.className = 'player-panel';
        const avatar = slot.slot === 0 ? '👨‍💼' : '👧';
        let vBtns = '';
        snap.voices.forEach((v) => {
          const shortLbl = v.label.replace(' Stimme', '').replace('Normale', 'Normal');
          vBtns += `<button type="button" id="vbtn-${slot.slot}-${v.key}" class="voice-btn"
                      onclick="postAction({action:'voice', slot:${slot.slot}, key:'${v.key}'})">
                      <span class="v-em">${v.emoji}</span>
                      <span class="v-lb">${shortLbl}</span>
                    </button>`;
        });
        panel.innerHTML = `
          <div class="player-head">
            <div class="player-name">${avatar} <span>${slot.name}</span></div>
            <button type="button" id="ring-btn-${slot.slot}" class="mode-btn" style="flex:0 0 auto;padding:6px 12px"
                    onclick="postAction({action:'call', slot:${slot.slot}})">🔔 Anklingeln</button>
          </div>
          <div class="voice-row">${vBtns}</div>
        `;
        playersGrid.appendChild(panel);
      });
    }

    function renderSnapshot(snap) {
      if (!initialized) {
        buildInitialGrids(snap);
        initialized = true;
      }

      snap.slots.forEach((s) => {
        const dot = document.getElementById('dot-' + s.slot);
        const nm = document.getElementById('hs-name-' + s.slot);
        if (dot) {
          dot.className = 'dot' + (s.is_speaking ? ' talk' : (s.connected ? ' ok' : ''));
        }
        if (nm) {
          nm.textContent = `${s.name} ${s.voice_emoji}`;
        }
        snap.voices.forEach((v) => {
          const b = document.getElementById(`vbtn-${s.slot}-${v.key}`);
          if (b) {
            b.classList.toggle('active', s.voice_key === v.key);
          }
        });
        const vSlider = document.getElementById('vol-' + s.slot);
        const vLbl = document.getElementById('lbl-vol-' + s.slot);
        if (vSlider && document.activeElement !== vSlider) {
          const pct = Math.round(s.volume * 100);
          vSlider.value = pct;
          if (vLbl) vLbl.textContent = pct + '%';
        }
      });

      document.getElementById('btn-mode-open').classList.toggle('active', snap.intercom_mode === 'open');
      document.getElementById('btn-mode-ptt').classList.toggle('active', snap.intercom_mode === 'ptt');

      const ceilSlider = document.getElementById('vol-ceiling');
      if (ceilSlider && document.activeElement !== ceilSlider) {
        const cp = Math.round(snap.kid_safe_max_volume * 100);
        ceilSlider.value = cp;
        document.getElementById('lbl-ceiling').textContent = cp + '%';
      }

      const devBox = document.getElementById('device-details');
      devBox.innerHTML = snap.slots.map(
        (s) => `<div class="log-item"><strong>Headset ${s.slot + 1} (${s.name}):</strong> ${s.device_label}</div>`
      ).join('');

      const logBox = document.getElementById('event-log');
      logBox.innerHTML = (snap.events || []).slice(0, 8).map(
        (e) => `<div class="log-item">${e.ts} ${e.icon} <strong>${e.who}:</strong> ${e.text}</div>`
      ).join('') || '<div class="log-item">Bereit zum Funken! Drückt die Tasten am Jabra-Kabel oder tippt auf ein Bild.</div>';
    }

    async function pollStatus() {
      try {
        const res = await fetch('/api/status');
        if (res.ok) {
          renderSnapshot(await res.json());
        }
      } catch (e) {}
    }

    pollStatus();
    setInterval(pollStatus, 1000);
  </script>
</body>
</html>
"""


class WebSoundboardServer:
    """Embedded multi-threaded HTTP server for the optional picture soundboard."""

    def __init__(
        self,
        game: FunkspielController,
        host: str = "0.0.0.0",
        port: int = 8080,
    ) -> None:
        self.game = game
        self.host = host
        self.port = port
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        game_ref = self.game

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:  # quiet HTTP logs
                return

            def _send_json(self, obj: object, status: int = HTTPStatus.OK) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path in ("/", "/index.html"):
                    body = INDEX_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif parsed.path == "/api/status":
                    self._send_json(game_ref.get_status_snapshot())
                elif parsed.path.startswith("/api/audio/"):
                    rel = os.path.normpath(parsed.path[len("/api/audio/") :]).lstrip("/")
                    full = os.path.abspath(os.path.join(game_ref.audio.assets_dir, rel))
                    base = os.path.abspath(game_ref.audio.assets_dir)
                    if not full.startswith(base + os.sep) or not os.path.isfile(full):
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    with open(full, "rb") as f:
                        wav_bytes = f.read()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(wav_bytes)))
                    self.end_headers()
                    self.wfile.write(wav_bytes)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path != "/api/action":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return

                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 16384))
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except json.JSONDecodeError:
                    self._send_json({"error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                    return

                act = str(data.get("action", ""))
                slot = int(data.get("slot", 0)) if str(data.get("slot", "0")).isdigit() else 0
                slot = 0 if slot <= 0 else 1

                if act == "sfx":
                    game_ref.trigger_sfx(str(data.get("key", "sirene")), triggered_by=-1)
                elif act == "riddle":
                    key = str(data.get("key", ""))
                    if key == "next" or not key:
                        game_ref.trigger_next_riddle(triggered_by=-1)
                    else:
                        game_ref.trigger_riddle(key, triggered_by=-1)
                elif act == "voice":
                    game_ref.set_voice_changer(slot, str(data.get("key", "normal")))
                elif act == "call":
                    game_ref.trigger_call_partner(slot)
                elif act == "mode":
                    game_ref.set_intercom_mode(str(data.get("mode", "open")))
                elif act == "volume":
                    game_ref.audio.set_volume(slot, float(data.get("volume", 0.65)))
                elif act == "kid_ceiling":
                    game_ref.audio.set_kid_safe_ceiling(float(data.get("ceiling", 0.70)))
                elif act == "sim_button":
                    game_ref.handle_puck_button(slot, str(data.get("event", "center_short")))

                self._send_json(game_ref.get_status_snapshot())

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        actual_port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="funkspiel-web", daemon=True
        )
        self._thread.start()
        LOG.info("Picture Soundboard running on http://%s:%d", self.host, actual_port)
        return actual_port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None
