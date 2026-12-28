"""Recibe líneas de los procesos: las guarda en bruto, las traduce y actualiza mapa e histórico."""
import logging
import logging.handlers
import os
import re
import threading
import time
from collections import deque

from . import aprs, humanize
from .stats import parse_level

# Con «-d i» Direwolf escribe «[rx>ig] user CALL pass PASSCODE …» al conectar: el passcode no debe llegar a logs ni histórico.
SECRET_RE = re.compile(r"(\buser \S+ pass )\S+")
# Tráfico que baja de APRS-IS y latidos del servidor: van al fichero de log y a la vista en directo, no a la base de datos.
IGATE_NOISE_RE = re.compile(r"^\[(ig>tx\]|rx>ig\] #)")
SOURCES = ("rfnetd", "direwolf", "tncattach", "capture", "radio", "audio")


class Hub:
    def __init__(self, cfg, store, history):
        self.cfg = cfg
        self.store = store
        self.history = history
        self.lock = threading.Lock()
        n = cfg.int("logs", "buffer_lines")
        self.raw = {s: deque(maxlen=n) for s in SOURCES}
        self.events = deque(maxlen=n)
        # los ids continúan donde lo dejó el histórico, así son únicos y crecientes entre reinicios
        self.raw_id, self.event_id = history.max_ids()
        self.ptt_problem = None   # texto si el puerto del PTT de Direwolf está roto (lo pone el Supervisor)
        self.stats = None   # Stats, se asigna desde __main__
        self.igate = {"state": None, "server": None, "since": None}
        self.decode = {}             # estación -> paquetes mal formados desde decode_at
        self.decode_at = None
        self.last_src = None
        self.group = cfg.bool("history", "group_direwolf")
        self.block, self.block_lock = None, threading.Lock()    # líneas de Direwolf del mismo paquete: una sola fila
        history.before_read = self.flush_block
        self.tx = None   # Transmitter, se asigna desde __main__
        self.watch = self.notifier = self.alerts = None   # Watcher, Notifier y Alerts, igual
        self.counters = {"aprs_rx": 0, "aprs_ig": 0, "aprs_tx": 0, "aprs_gated": 0, "ip_packets": 0, "last_aprs": None, "last_rf_rx": None}
        self.igate_raw = cfg.bool("history", "igate_raw")
        self.to_me = "::%-9s:" % cfg.get("station", "callsign").upper()
        self.files = {}
        self._open_files()

    def _open_files(self):
        d = self.cfg.get("logs", "dir")
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            return
        for s in SOURCES:
            lg = logging.getLogger("rfnetd.raw." + s)
            lg.propagate = False
            lg.setLevel(logging.INFO)
            lg.handlers[:] = []
            h = logging.handlers.RotatingFileHandler(
                os.path.join(d, s + ".log"), maxBytes=self.cfg.int("logs", "max_bytes"),
                backupCount=self.cfg.int("logs", "backups"))
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            lg.addHandler(h)
            self.files[s] = lg

    def _raw(self, src, text, ts=None, replay=False):
        ts = ts or time.time()
        with self.lock:
            self.raw_id += 1
            row = {"seq": self.raw_id, "ts": ts, "text": text}
            self.raw[src].append(row)
        if self.igate_raw or src != "direwolf" or self.to_me in text or not IGATE_NOISE_RE.match(text):
            if src == "direwolf" and self.group:
                self._add_block(row["seq"], ts, text)
            else:
                self.history.add_raw(row["seq"], ts, src, text)
        if src in self.files and not replay:
            self.files[src].info(text)

    def _add_block(self, seq, ts, text):
        """Agrupa el nivel de audio, el paquete y su descripción. La fila lleva el id de su última línea."""
        level, packet = parse_level(text) is not None or "audio level =" in text, text.startswith("[")
        with self.block_lock:
            b = self.block
            if b and (level or ts - b["ts"] > 1 or len(b["lines"]) >= 20 or (packet and b["packet"] and not text.startswith("[rx>ig]"))):
                self.history.add_raw(b["seq"], b["ts"], "direwolf", "\n".join(b["lines"]))
                b = None
            if b is None:
                b = self.block = {"ts": ts, "lines": [], "packet": False}
            b["seq"] = seq
            b["lines"].append(text)
            b["packet"] = b["packet"] or packet

    def flush_block(self):
        with self.block_lock:
            b, self.block = self.block, None
            if b:
                self.history.add_raw(b["seq"], b["ts"], "direwolf", "\n".join(b["lines"]))

    def event(self, src, level, text, ts=None, **extra):
        ts = ts or time.time()
        with self.lock:
            self.event_id += 1
            ev = {"seq": self.event_id, "ts": ts, "src": src, "level": level, "text": text}
            ev.update(extra)
            self.events.append(ev)
        self.history.add_event(ev["seq"], ts, src, level, text, extra.get("call"))

    def log(self, text, level="info"):
        """Mensajes del propio servicio."""
        self.log_src("rfnetd", text, level)

    def log_src(self, src, text, level="info", ts=None, replay=False):
        """Mensaje propio de un módulo (rfnetd, radio, audio…): log en bruto + evento."""
        self._raw(src, text, ts, replay)
        self.event(src, level, text, ts)

    def line(self, src, raw):
        self.ingest(src, raw)

    def ingest(self, src, raw, ts=None, replay=False):
        text = humanize.clean(raw)
        if not text:
            return
        text = SECRET_RE.sub(r"\1***", text)
        if src in ("rfnetd", "radio", "audio"):
            if replay:
                self.log_src(src, text, "info", ts, True)
            return
        self._raw(src, text, ts, replay)
        handler = {"direwolf": self._direwolf, "tncattach": self._tncattach, "capture": self._capture}.get(src)
        if handler:
            handler(text, ts, replay)

    def _decode_problem(self, ts):
        """Paquetes ajenos mal formados: un resumen por hora en vez de un error por paquete."""
        self.decode_at = self.decode_at or ts
        self.decode[self.last_src or "?"] = self.decode.get(self.last_src or "?", 0) + 1

    def _decode_summary(self, ts):
        if self.decode and ts - self.decode_at >= 3600:
            top = sorted(self.decode.items(), key=lambda x: -x[1])
            self.event("direwolf", "info", "Paquetes con formato no estándar en la última hora: %d (%s)" % (
                sum(self.decode.values()), ", ".join("%s %d" % t for t in top[:5]) + ("…" if len(top) > 5 else "")), ts)
            self.decode, self.decode_at = {}, None

    def _igate(self, text, ts, replay):
        st = humanize.igate_line(text)
        if not st:
            return False
        state, server = st
        before = self.igate["state"]
        if not replay:
            self.igate = {"state": state, "server": server or (self.igate["server"] if state != "caído" else None),
                          "since": self.igate["since"] if state == before else ts}
        if state != before or replay:
            self.event("direwolf", "error" if state in ("caído", "sin validar") else "info",
                       "APRS-IS %s%s" % (state, " (%s)" % server if server else ""), ts)
        return True

    def _direwolf(self, text, ts, replay):
        now = ts or time.time()
        self._decode_summary(now)
        lv = parse_level(text)
        if lv:
            warn = self.stats.level(lv[0], lv[1], ts, replay) if self.stats else None
            if warn:
                self.event("direwolf", "warn", warn, ts)
            if self.watch and not replay:
                self.watch.heard(lv[0], now)
            return
        if self._igate(text, now, replay):
            return
        pkt = aprs.parse_line(text)
        if pkt:
            self.last_src = pkt["src"]
            if self.stats:
                self.stats.packet(pkt, ts)
            if self.tx and not replay:
                self.tx.on_own(pkt)
            if pkt["dir"] == "gated":     # ya se contó y guardó al recibirlo por radio
                if not replay:
                    with self.lock:
                        self.counters["aprs_gated"] += 1
                return
            if not replay and pkt["dir"] != "digi":
                with self.lock:
                    self.counters[{"tx": "aprs_tx", "ig": "aprs_ig"}.get(pkt["dir"], "aprs_rx")] += 1
                    self.counters["last_aprs"] = time.time()
                    if pkt["dir"] == "rx":
                        self.counters["last_rf_rx"] = time.time()   # solo radio: vigilancia de silencio RX
            # tx = lo emitimos nosotros; digi = copia de un paquete que ya se registró al recibirlo
            if pkt["dir"] not in ("tx", "digi"):
                if self.alerts and not replay:
                    self.alerts.on_heard(pkt, now)
                self.store.update(pkt, ts)
                if "lat" in pkt:
                    if self.watch and not replay:
                        self.watch.on_packet(pkt, now)
                    self.history.add_position(ts or time.time(), pkt.get("name") or pkt["src"], pkt)
            new = pkt.get("type") == "message" and pkt["dir"] != "digi" and self.history.add_message(ts or time.time(), pkt)
            # El flujo de APRS-IS (decenas por hora) no va a Eventos; sí los mensajes para esta estación.
            # Sigue en el log de Direwolf, en el mapa y en el histórico de mensajes.
            mine = pkt.get("type") == "message" and (pkt.get("to") or "").upper() == self.cfg.get("station", "callsign").upper()
            if new and self.notifier and not replay and pkt["dir"] != "tx" and pkt["text"][:3].lower() not in ("ack", "rej"):
                if mine and self.notifier.data["kinds"].get("msg"):
                    self.notifier.notify("msg", "✉️ Mensaje de " + pkt["src"], pkt["text"], "msgs", "msg-%s" % new)
                elif self.alerts:
                    self.alerts.on_message(pkt)
                if self.alerts and self.notifier.guests:
                    self.notifier.guests.on_message(pkt)
            if pkt["dir"] != "ig" or mine:
                self.event("direwolf", "packet", humanize.aprs_packet(pkt), ts, call=pkt["src"])
            if self.tx and not replay:
                self.tx.on_packet(pkt)
            return
        res = humanize.direwolf_line(text)
        if res and res[0] == "decode":
            self._decode_problem(now)
        elif res:
            self.event("direwolf", res[0], res[1], ts)

    def _tncattach(self, text, ts, replay):
        res = humanize.tncattach_line(text)
        if res:
            self.event("tncattach", res[0], res[1], ts)

    def _capture(self, text, ts, replay):
        res = humanize.tcpdump_line(text)
        if res:
            if not replay:
                with self.lock:
                    self.counters["ip_packets"] += 1
            if self.stats:
                self.stats.ip(ts)
            self.event("capture", res[0], res[1], ts)

    # --- consultas en vivo para la web (el histórico va por self.history) ---
    def get_raw(self, src, after=0, limit=500):
        with self.lock:
            rows = [r for r in self.raw.get(src, ()) if r["seq"] > after]
            return rows[-limit:], self.raw_id

    def get_events(self, after=0, limit=500):
        with self.lock:
            rows = [e for e in self.events if e["seq"] > after]
            return rows[-limit:], self.event_id
