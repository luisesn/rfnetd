"""Vigilancia de la propagación: aperturas, récords de distancia y digipeaters que dejan de oírse."""
import threading
import time

from .stats import CALL_RE, MAX_KM, distance_km, flying

DAY = 86400


def silence_limit(counts):
    """Minutos sin oír un digipeater para avisar, según sus paquetes por hora habituales; None si no es regular."""
    if len(counts) < 48:
        return None
    low = sorted(counts)[len(counts) // 10]          # lo que se le oye en sus horas flojas
    return max(30, round(600 / low)) if low >= 3 else None


class Watcher:
    def __init__(self, cfg, hub, history, stats, notifier):
        self.cfg, self.hub, self.history, self.stats, self.notifier = cfg, hub, history, stats, notifier
        self.dx_km = cfg.int("notify", "dx_km")
        self.freq = cfg.float("tx", "require_freq")
        self.radio = self.sup = None           # los pone __main__
        self.lock = threading.Lock()
        self.best = {}               # directo (bool) -> km del récord; vacío hasta cargar los récords
        self.told = {}               # (tipo, estación) -> instante del último aviso
        self.last = {}               # estación oída sin intermediarios -> instante
        self.limits = {}             # digipeater -> minutos de silencio admitidos
        self.down = {}               # digipeater -> desde cuándo no se oye (ya avisado)
        self.since = None            # desde cuándo escuchamos sin interrupción en el canal APRS
        self.hourly_at = 0.0

    # --- aperturas y récords ---
    def on_packet(self, pkt, ts):
        """Antes de guardar la posición: así se sabe si la estación ya se había oído directa en el último día."""
        call = pkt["src"]
        if pkt["dir"] != "rx" or "lat" not in pkt or pkt.get("gateway") or pkt.get("name") or call == self.stats.me \
                or not CALL_RE.match(call) or not (self.stats.lat or self.stats.lon) or not self.best:
            return
        km = distance_km(self.stats.lat, self.stats.lon, pkt["lat"], pkt["lon"])
        direct = not any(p.endswith("*") for p in pkt["path"])
        record = [d for d in ((True, False) if direct else (False,)) if km > self.best.get(d, 0) + 1]
        far = direct and self.dx_km and km >= self.dx_km
        if km > MAX_KM or not (record or far):
            return
        if self.stats._jump({"key": call, "ts": ts, "lat": round(pkt["lat"], 5), "lon": round(pkt["lon"], 5)}):
            return
        where = "%s a %d km, %s" % (call, round(km), "directa" if direct else "vía " + " → ".join(pkt["digis"] or ["un digipeater"]))
        if flying(pkt.get("symbol"), pkt.get("comment")):
            where += " (volando: globo o avión)"
        if record and ts - self.told.get(("rec", call), 0) > DAY:
            old = self.best.get(record[0], 0)
            self.told[("rec", call)] = self.told[("dx", call)] = ts
            self._tell("dx", "🏆 Récord de distancia" + (" directa" if record[0] else ""), "%s. El anterior era de %d km." % (where, round(old)), ts)
        elif far and ts - self.told.get(("dx", call), 0) > DAY and not self.history.heard_direct(call, ts - DAY):
            self.told[("dx", call)] = ts
            self._tell("dx", "📡 Posible apertura", where + ".", ts)
        for d in record:
            self.best[d] = km

    def refresh_records(self):
        """Pasa a la tabla permanente lo mejor de cada estación (con las posiciones anterior y posterior ya conocidas)."""
        first = not self.best
        since = time.time() - 2 * DAY if self.history.records(True) or self.history.records(False) else 0
        for direct in (True, False):
            self.history.update_records(self.stats.farthest(since, direct), direct)
        if first:
            self.best = {d: max([r["km"] for r in self.history.records(d)] or [0]) for d in (True, False)}

    # --- digipeaters ---
    def heard(self, call, ts):
        with self.lock:
            self.last[call] = max(ts, self.last.get(call, 0))

    def _listening(self):
        if not self.sup or self.sup.state != "activo":
            return False
        if self.radio and self.radio.enabled and self.freq:
            st = self.radio.snapshot()
            return bool(st["connected"] and not st.get("scan") and abs((st.get("freq") or 0) - self.freq) <= 0.0005)
        return True

    def refresh_limits(self, now):
        rows = self.history.level_hours(int(now // 3600) - 168)
        rows = [r for r in rows if r["hour"] < now // 3600]
        hours, by = {r["hour"] for r in rows}, {}        # solo horas en las que se recibió algo
        for r in rows:
            by.setdefault(r["key"], {})[r["hour"]] = r["n"]
        self.limits = {}
        for call, n in by.items():
            lim = silence_limit([n.get(h, 0) for h in hours])
            if lim:
                self.limits[call] = lim
                with self.lock:
                    self.last.setdefault(call, (max(n) + 1) * 3600)
        for call in [c for c in self.down if c not in self.limits]:
            self.limits[call] = 60         # sigue vigilado hasta que vuelva, aunque ya no sea regular

    def check_digis(self, now):
        if not self._listening():
            self.since = None
            return
        self.since = self.since or now
        with self.lock:
            last = dict(self.last)
        lost = []
        for call, lim in self.limits.items():
            silent = now - max(last.get(call, 0), self.since)
            if call in self.down:
                if last.get(call, 0) > self.down[call]:
                    mins = round((last[call] - self.down.pop(call)) / 60)
                    self._tell("digi", "✅ %s vuelve a oírse" % call, "Ha estado %s sin oírse." % _dur(mins), now, "digi-" + call)
            elif silent > lim * 60:
                self.down[call] = last.get(call, self.since)
                lost.append((call, round(silent / 60)))
        if not lost:
            return
        newest = max(last.values(), default=0)
        if now - newest > 1800 and now - self.since > 1800:
            self._tell("digi", "⚠️ No se oye ninguna estación", "Nada por radio desde hace %s. Revisa la radio, el volumen y la antena."
                       % _dur(round((now - max(newest, self.since)) / 60)), now, "digi-all")
        else:
            for call, mins in lost:
                self._tell("digi", "⚠️ %s ha dejado de oírse" % call, "Lleva %s en silencio y lo normal son menos de %s. Otras estaciones sí se oyen."
                           % (_dur(mins), _dur(self.limits[call])), now, "digi-" + call)

    def _tell(self, kind, title, text, ts, tag=None):
        self.hub.event("rfnetd", "warn" if title.startswith("⚠️") else "info", "%s: %s" % (title, text), ts)
        self.notifier.notify(kind, title, text, "map", tag)

    def tick(self, now=None):
        now = now or time.time()
        if now - self.hourly_at >= 3600:
            self.hourly_at = now
            self.refresh_records()
            self.refresh_limits(now)
        self.check_digis(now)

    def status(self):
        with self.lock:
            return {"dx_km": self.dx_km, "listening": self.since, "best": {"direct": self.best.get(True), "any": self.best.get(False)},
                    "digis": [{"call": c, "last": self.last.get(c), "limit": m, "down": c in self.down} for c, m in sorted(self.limits.items(), key=lambda x: x[1])]}


def _dur(mins):
    return "%d min" % mins if mins < 120 else "%d h" % round(mins / 60)
