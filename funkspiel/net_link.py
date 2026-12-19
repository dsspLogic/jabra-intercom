"""Wireless Peer-to-Peer UDP Audio & Event Link for 2 Portable Pi Zero 2 W Units.

Works identically across:
- Direct Wi-Fi Hotspot between Unit 1 (`10.42.0.1`) and Unit 2 (`10.42.0.x`) outdoors
- Home Wi-Fi Router (automatic UDP Broadcast + Multicast peer discovery)
- Smartphone Wi-Fi Hotspot on the go

Protocol (single UDP port, default 50054):
- `JFH1` + JSON: Discovery / Keepalive Heartbeat (every 450 ms)
- `JFA1` + `<BIH` (role, seq, n_samples) + int16 PCM: 20 ms 16 kHz voice frame (651 B)
- `JFE1` + JSON (`id`, `type`, `payload`): Reliable synced SFX / Riddle / Mode event
- `JFK1` + event_id UTF-8: Event acknowledgement
"""

from __future__ import annotations

import collections
import json
import logging
import socket
import struct
import threading
import time
import uuid
from typing import Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from .dsp import FRAME_SAMPLES, float_to_pcm16, pcm16_to_float

LOG = logging.getLogger("funkspiel.net")

DEFAULT_UDP_PORT = 50054
MULTICAST_GROUP = "239.255.42.99"
DIRECT_AP_GATEWAY = "10.42.0.1"

MAGIC_HELLO = b"JFH1"
MAGIC_AUDIO = b"JFA1"
MAGIC_EVENT = b"JFE1"
MAGIC_ACK = b"JFK1"

AUDIO_HDR = struct.Struct("<4sBIH")  # magic, sender_slot, seq, num_samples


class JitterBuffer:
    """Sequence-ordered low-latency Wi-Fi audio jitter buffer with soft PLC."""

    def __init__(self, target_frames: int = 2, max_frames: int = 6) -> None:
        self.target_frames = target_frames
        self.max_frames = max_frames
        self._lock = threading.Lock()
        self._frames: Dict[int, np.ndarray] = {}
        self._next_seq: Optional[int] = None
        self._primed = False
        self._last_frame = np.zeros(FRAME_SAMPLES, dtype=np.float32)
        self._plc_streak = 0

    def push(self, seq: int, frame: np.ndarray) -> None:
        with self._lock:
            if self._next_seq is not None and seq < self._next_seq:
                # Late packet that already passed playout
                return
            self._frames[seq] = frame

            if self._next_seq is None:
                self._next_seq = seq

            # Trim excessive burst backlog smoothly to keep latency < 100 ms
            while len(self._frames) > self.max_frames:
                oldest = min(self._frames.keys())
                dropped = self._frames.pop(oldest)
                self._next_seq = oldest + 1
                if self._next_seq in self._frames and len(dropped) >= 16:
                    nxt = self._frames[self._next_seq]
                    if len(nxt) >= 16:
                        alpha = np.linspace(0.0, 1.0, 16, dtype=np.float32)
                        nxt[:16] = dropped[-16:] * (1.0 - alpha) + nxt[:16] * alpha

            if not self._primed and len(self._frames) >= self.target_frames:
                self._primed = True
                self._next_seq = min(self._frames.keys())

    def pop(self, n_samples: int = FRAME_SAMPLES) -> np.ndarray:
        with self._lock:
            if not self._primed or self._next_seq is None:
                return np.zeros(n_samples, dtype=np.float32)

            if self._next_seq in self._frames:
                frame = self._frames.pop(self._next_seq)
                self._next_seq += 1
                self._last_frame = frame
                self._plc_streak = 0
                return frame

            # If later packets exist and gap is > 1, jump ahead; if single loss, conceal once
            if self._frames:
                earliest = min(self._frames.keys())
                if earliest - self._next_seq >= 2 or self._plc_streak >= 1:
                    frame = self._frames.pop(earliest)
                    self._next_seq = earliest + 1
                    self._last_frame = frame
                    self._plc_streak = 0
                    return frame

            # Queue drained or single packet delayed -> gentle decay PLC
            self._plc_streak += 1
            if self._plc_streak == 1:
                self._next_seq += 1
                concealed = (self._last_frame * 0.42).astype(np.float32)
                self._last_frame = concealed
                return concealed

            # End of talk spurt -> re-prime on next speech burst
            self._primed = False
            self._next_seq = None
            self._last_frame = np.zeros(n_samples, dtype=np.float32)
            return np.zeros(n_samples, dtype=np.float32)

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()
            self._next_seq = None
            self._primed = False
            self._plc_streak = 0


class WirelessIntercomLink:
    """Peer-to-peer UDP transport connecting Beltpack 1 (Papa) and Beltpack 2 (Kind)."""

    HEARTBEAT_SEC = 0.45
    PEER_TIMEOUT_SEC = 3.0

    def __init__(
        self,
        local_slot: int,
        unit_name: str,
        bind_host: str = "0.0.0.0",
        udp_port: int = DEFAULT_UDP_PORT,
        peer_host: str = "",
        peer_port: int = 0,
        enable_broadcast: bool = True,
        on_remote_event: Optional[Callable[[Dict[str, object]], None]] = None,
        on_peer_status: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self.local_slot = 0 if local_slot <= 0 else 1
        self.unit_name = unit_name
        self.bind_host = bind_host
        self.udp_port = udp_port
        self.peer_host = peer_host.strip()
        self.peer_port = peer_port if peer_port > 0 else udp_port
        self.enable_broadcast = enable_broadcast
        self.on_remote_event = on_remote_event
        self.on_peer_status = on_peer_status

        self.instance_id = uuid.uuid4().hex[:12]
        self.jitter = JitterBuffer(target_frames=2, max_frames=6)

        self._sock: Optional[socket.socket] = None
        self.bound_port: int = udp_port
        self._stop_ev = threading.Event()
        self._threads: List[threading.Thread] = []

        self._peer_lock = threading.Lock()
        self._peer_addr: Optional[Tuple[str, int]] = (
            (self.peer_host, self.peer_port) if self.peer_host else None
        )
        self._peer_name: str = ""
        self._peer_last_seen: float = 0.0
        self.peer_connected: bool = False

        self._tx_seq: int = 0
        self._seen_events: Deque[str] = collections.deque(maxlen=64)
        self._pending_acks: Dict[str, threading.Event] = {}
        self._ack_lock = threading.Lock()

    def start(self) -> int:
        self._stop_ev.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if self.enable_broadcast:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except OSError:
                pass
        sock.bind((self.bind_host, self.udp_port))
        self.bound_port = int(sock.getsockname()[1])

        if self.enable_broadcast:
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(MULTICAST_GROUP), socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError:
                pass

        sock.settimeout(0.25)
        self._sock = sock

        t_rx = threading.Thread(target=self._rx_loop, name=f"udp-rx-{self.local_slot}", daemon=True)
        t_hb = threading.Thread(target=self._heartbeat_loop, name=f"udp-hb-{self.local_slot}", daemon=True)
        self._threads = [t_rx, t_hb]
        t_rx.start()
        t_hb.start()
        LOG.info(
            "Wireless UDP link started on %s:%d (slot=%d, name=%s)",
            self.bind_host,
            self.bound_port,
            self.local_slot,
            self.unit_name,
        )
        return self.bound_port

    def stop(self) -> None:
        self._stop_ev.set()
        for t in self._threads:
            t.join(timeout=0.6)
        self._threads.clear()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    @property
    def peer_display(self) -> str:
        with self._peer_lock:
            if not self.peer_connected or not self._peer_addr:
                return "Sucht Funkpartner…"
            label = self._peer_name or f"Einheit {2 - self.local_slot}"
            return f"{label} ({self._peer_addr[0]})"

    # ------------------------------------------------------------------
    # Outgoing Voice & Reliable Synced Events
    # ------------------------------------------------------------------

    def send_voice_frame(self, samples: np.ndarray) -> None:
        """Transmit one 20 ms float32 mono audio frame to the partner beltpack."""
        with self._peer_lock:
            addr = self._peer_addr
        if addr is None or self._sock is None or len(samples) == 0:
            return

        self._tx_seq = (self._tx_seq + 1) & 0xFFFFFFFF
        pcm = float_to_pcm16(samples)
        pkt = AUDIO_HDR.pack(MAGIC_AUDIO, self.local_slot, self._tx_seq, len(samples)) + pcm
        try:
            self._sock.sendto(pkt, addr)
        except OSError:
            pass

    def pop_remote_voice_frame(self, n_samples: int = FRAME_SAMPLES) -> np.ndarray:
        """Read next jitter-buffered voice frame received from the partner beltpack."""
        return self.jitter.pop(n_samples)

    def send_event(self, event_type: str, **payload: object) -> None:
        """Reliably send a game event (SFX, riddle, call chime, mode) to partner unit."""
        with self._peer_lock:
            addr = self._peer_addr
        if addr is None or self._sock is None:
            return

        ev_id = uuid.uuid4().hex[:10]
        msg = {
            "id": ev_id,
            "src": self.instance_id,
            "slot": self.local_slot,
            "type": event_type,
            "payload": payload,
        }
        pkt = MAGIC_EVENT + json.dumps(msg, ensure_ascii=False).encode("utf-8")
        ack_ev = threading.Event()
        with self._ack_lock:
            self._pending_acks[ev_id] = ack_ev

        def _retry_worker() -> None:
            try:
                for _ in range(4):
                    if self._stop_ev.is_set() or self._sock is None:
                        break
                    try:
                        self._sock.sendto(pkt, addr)
                    except OSError:
                        pass
                    if ack_ev.wait(timeout=0.075):
                        break
            finally:
                with self._ack_lock:
                    self._pending_acks.pop(ev_id, None)

        threading.Thread(target=_retry_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Discovery Heartbeat & Receiver Loops
    # ------------------------------------------------------------------

    def _heartbeat_loop(self) -> None:
        while not self._stop_ev.is_set():
            self._send_hello()
            self._check_peer_timeout()
            self._stop_ev.wait(self.HEARTBEAT_SEC)

    def _send_hello(self) -> None:
        if self._sock is None:
            return
        hello = MAGIC_HELLO + json.dumps(
            {
                "src": self.instance_id,
                "slot": self.local_slot,
                "name": self.unit_name,
                "port": self.bound_port,
            }
        ).encode("utf-8")

        targets: List[Tuple[str, int]] = []
        with self._peer_lock:
            if self._peer_addr is not None:
                targets.append(self._peer_addr)

        if self.peer_host:
            targets.append((self.peer_host, self.peer_port))

        if self.enable_broadcast:
            targets.append((MULTICAST_GROUP, self.peer_port))
            targets.append(("255.255.255.255", self.peer_port))
            # Direct AP fast-probe: Unit 2 (Kind) always probes 10.42.0.1 (Unit 1 Hotspot)
            if self.local_slot == 1:
                targets.append((DIRECT_AP_GATEWAY, self.peer_port))

        sent_set = set()
        for host, port in targets:
            if (host, port) in sent_set:
                continue
            sent_set.add((host, port))
            try:
                self._sock.sendto(hello, (host, port))
            except OSError:
                pass

    def _check_peer_timeout(self) -> None:
        notify_disconnected = False
        peer_label = ""
        now = time.monotonic()
        with self._peer_lock:
            if self.peer_connected and (now - self._peer_last_seen > self.PEER_TIMEOUT_SEC):
                self.peer_connected = False
                peer_label = self._peer_name
                notify_disconnected = True

        if notify_disconnected:
            self.jitter.clear()
            LOG.info("Wireless peer lost / out of range (%s)", peer_label)
            if self.on_peer_status:
                self.on_peer_status(False, peer_label)

    def _mark_peer_alive(self, addr: Tuple[str, int], name: str = "") -> None:
        notify_connected = False
        with self._peer_lock:
            self._peer_addr = addr
            if name:
                self._peer_name = name
            self._peer_last_seen = time.monotonic()
            if not self.peer_connected:
                self.peer_connected = True
                notify_connected = True
                label = self._peer_name or addr[0]

        if notify_connected:
            LOG.info("Wireless peer connected: %s at %s:%d", label, addr[0], addr[1])
            if self.on_peer_status:
                self.on_peer_status(True, label)

    def _rx_loop(self) -> None:
        while not self._stop_ev.is_set() and self._sock is not None:
            try:
                data, addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break

            if len(data) < 4:
                continue
            magic = data[:4]

            if magic == MAGIC_AUDIO and len(data) >= AUDIO_HDR.size:
                _, sender_slot, seq, n_samp = AUDIO_HDR.unpack_from(data, 0)
                if sender_slot == self.local_slot:
                    continue
                self._mark_peer_alive(addr)
                pcm = data[AUDIO_HDR.size : AUDIO_HDR.size + n_samp * 2]
                samples = pcm16_to_float(pcm)
                if len(samples) == FRAME_SAMPLES:
                    self.jitter.push(seq, samples)

            elif magic == MAGIC_HELLO:
                try:
                    info = json.loads(data[4:].decode("utf-8"))
                except Exception:
                    continue
                if info.get("src") == self.instance_id:
                    continue
                # Pair only with the opposite role (Papa <-> Kind)
                if int(info.get("slot", -1)) == self.local_slot:
                    continue
                reply_port = int(info.get("port", addr[1]))
                peer_ep = (addr[0], reply_port)
                was_connected = self.peer_connected
                self._mark_peer_alive(peer_ep, str(info.get("name", "")))
                if not was_connected and self._sock is not None:
                    # Immediate unicast reply so both sides lock within < 50 ms!
                    reply = MAGIC_HELLO + json.dumps(
                        {
                            "src": self.instance_id,
                            "slot": self.local_slot,
                            "name": self.unit_name,
                            "port": self.bound_port,
                        }
                    ).encode("utf-8")
                    try:
                        self._sock.sendto(reply, peer_ep)
                    except OSError:
                        pass

            elif magic == MAGIC_EVENT:
                try:
                    msg = json.loads(data[4:].decode("utf-8"))
                except Exception:
                    continue
                if msg.get("src") == self.instance_id:
                    continue
                self._mark_peer_alive(addr)
                ev_id = str(msg.get("id", ""))
                if ev_id and self._sock is not None:
                    try:
                        self._sock.sendto(MAGIC_ACK + ev_id.encode("utf-8"), addr)
                    except OSError:
                        pass
                    if ev_id in self._seen_events:
                        continue
                    self._seen_events.append(ev_id)
                if self.on_remote_event:
                    try:
                        self.on_remote_event(msg)
                    except Exception:
                        LOG.exception("Error handling remote wireless event")

            elif magic == MAGIC_ACK:
                ev_id = data[4:].decode("utf-8", errors="ignore")
                with self._ack_lock:
                    ev = self._pending_acks.get(ev_id)
                if ev is not None:
                    ev.set()
