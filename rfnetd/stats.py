"""Estadísticas por hora: paquetes, ocupación del canal, estaciones oídas y nivel de audio.

Se acumulan en memoria y se vuelcan a la base de datos cada minuto (cuida la SD).
"""
import json
import math
import re
import threading
import time

from . import aprs

# «Digipeater WIDE2 (probably EA1ABC-3) audio level = 28(4/3) …»: el nivel es de quien transmitió, no del origen.
LEVEL_RE = re.compile(r"^(?:Digipeater )?(\S+?)(?: \(probably (\S+)\))? audio level = (\d+)\(")
OVERHEAD = 0.4     # s de cabecera y cola (TXDELAY + TXTAIL) que se suponen en cada transmisión

MAX_KM = 1500      # más lejos por radio no es creíble en VHF: posición errónea de la otra estación
MAX_KMH = 500      # un salto más rápido entre dos posiciones seguidas también lo es
CALL_RE = re.compile(r"^[A-Z0-9]{1,3}\d[A-Z]{1,4}(-\d{1,2})?$")     # descarta objetos con nombre libre («145.687.5», «F1ZMB/R»)


def parse_level(text):
    """(indicativo, nivel) de una línea «audio level» de Direwolf, o None."""
    m = LEVEL_RE.match(text)
    if not m:
        return None
    call = (m[2] or m[1]).upper()
    return None if aprs.ALIAS_RE.match(call) else (call, int(m[3]))


def airtime(pkt, baud=1200):
    """Segundos de canal estimados para una trama AX.25 (direcciones, control, PID, FCS y bits de relleno)."""
    size = 7 * (2 + len(pkt["path"])) + 2 + len(pkt["info"]) + 2
    return size * 8 * 1.03 / baud + OVERHEAD


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(a)))


def flying(symbol, comment):
    """Globos, aviones y demás: se oyen desde lejísimos y no dicen nada de la cobertura en tierra."""
    m = aprs.ALT_RE.search(comment or "")
    return symbol in tuple("O^'XS") or bool(m and int(m[1]) > 10000)      # pies


def bearing(lat1, lon1, lat2, lon2):
    a, b, d = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    return math.degrees(math.atan2(math.sin(d) * math.cos(b), math.cos(a) * math.sin(b) - math.sin(a) * math.cos(b) * math.cos(d))) % 360


class Accumulator:
    """(hora, tipo, clave) -> [n, total, mín, máx]"""

    def __init__(self, pend=None):
        self.rows = {}
        self.pend = pend         # (instante, quien transmitió, nivel) de la última línea de nivel: el paquete va a continuación

    def add(self, ts, kind, key, value=0.0):
        r = self.rows.setdefault((int(ts // 3600), kind, key), [0, 0.0, value, value])
        r[0] += 1
        r[1] += value
        r[2], r[3] = min(r[2], value), max(r[3], value)

    def level(self, ts, call, value):
        self.add(ts, "level", call, value)
        self.pend = (ts, call, value)

    def packet(self, ts, pkt):
        d = pkt["dir"]
        self.add(ts, "pkt", d)
        if d == "rx":
            src, p = pkt.get("gateway") or pkt["src"], self.pend
            self.add(ts, "src", src)
            if p and abs(ts - p[0]) <= 2:      # «origen|quien transmitió»: por digipeater, el nivel es el del digipeater
                self.add(ts, "lvsrc", src + "|" + p[1], p[2])
            self.pend = None
        if d in ("rx", "tx", "digi"):
            self.add(ts, "air", "rx" if d == "rx" else "tx", airtime(pkt))

    def line(self, ts, text):
        lv = parse_level(text)
        if lv:
            self.level(ts, lv[0], lv[1])
            return
        pkt = aprs.parse_line(text)
        if pkt:
            self.packet(ts, pkt)


class Stats:
    def __init__(self, cfg, history):
        self.history = history
        self.lock = threading.Lock()
        self.acc = Accumulator()
        self.lat, self.lon = cfg.float("station", "lat"), cfg.float("station", "lon")
        self.me = cfg.get("station", "callsign").upper()
        self.low, self.high = cfg.int("direwolf", "level_low"), cfg.int("direwolf", "level_high")
        self.recent = {}      # indicativo -> [n, suma] de la ventana en curso
        self.warned = {}      # indicativo -> instante del último aviso
        self.started = time.time()

    def packet(self, pkt, ts=None):
        with self.lock:
            self.acc.packet(ts or time.time(), pkt)

    def ip(self, ts=None):
        with self.lock:
            self.acc.add(ts or time.time(), "pkt", "ip")

    def level(self, call, value, ts=None, replay=False):
        """Registra el nivel; devuelve un aviso (texto) si la media de 10 paquetes se sale de rango (uno al día)."""
        ts = ts or time.time()
        with self.lock:
            self.acc.level(ts, call, value)
            r = self.recent.setdefault(call, [0, 0])
            r[0] += 1
            r[1] += value
            if r[0] < 10:
                return None
            avg = r[1] / r[0]
            del self.recent[call]
            if replay or self.low <= avg <= self.high or ts - self.warned.get(call, 0) < 86400:
                return None
            self.warned[call] = ts
        return "Nivel de audio %s de %s: media %d en 10 paquetes (recomendado entre %d y %d)" % (
            "bajo" if avg < self.low else "alto", call, round(avg), self.low, self.high)

    def flush(self):
        with self.lock:
            rows, self.acc = self.acc.rows, Accumulator(self.acc.pend)
        if rows:
            self.history.add_hourly(rows)

    def backfill(self):
        """Una sola vez: calcula las estadísticas de lo ya guardado antes de este arranque."""
        acc = Accumulator()
        n = self.history.backfill_hourly(acc, self.started)
        return n

    def backfill_sources(self):
        """Una sola vez: lo mismo para el nivel por estación de origen, que se añadió después."""
        return self.history.backfill_sources(Accumulator(), self.started)

    # --- consulta ---
    def _jump(self, r):
        """¿La posición es un salto imposible respecto a las anterior y posterior de esa estación?"""
        near = self.history.radio_neighbours(r["key"], r["ts"], r["lat"], r["lon"])
        def bad(p):
            km = distance_km(r["lat"], r["lon"], p["lat"], p["lon"])
            return km > 50 and km > MAX_KMH * abs(r["ts"] - p["ts"]) / 3600
        return bool(near) and all(bad(p) for p in near)

    def farthest(self, since, direct=False, limit=0):
        """Estaciones oídas por radio de más lejana a más cercana: cada una en su posición creíble más distante."""
        if not (self.lat or self.lon):
            return []
        by = {}
        for r in self.history.radio_positions(since, direct):
            if r["key"] != self.me and CALL_RE.match(r["key"]):
                r["km"] = round(distance_km(self.lat, self.lon, r["lat"], r["lon"]), 1)
                by.setdefault(r["key"], []).append(r)
        # de mayor a menor distancia; las comprobaciones de saltos (consultas) solo se hacen hasta completar «limit»
        heap = sorted((r for rs in by.values() for r in rs if r["km"] <= MAX_KM), key=lambda r: -r["km"])
        out, seen = [], set()
        for r in heap:
            if r["key"] in seen or (r["km"] > 100 and self._jump(r)):
                continue
            seen.add(r["key"])
            out.append(dict(r, n=sum(x["n"] for x in by[r["key"]])))
            if limit and len(out) >= limit:
                break
        return out

    def far_report(self, hours, direct=False):
        """hours = 0: los récords guardados para siempre."""
        rows = self.farthest(time.time() - hours * 3600, direct) if hours else self.history.records(direct)
        for r in rows:
            path = json.loads(r.pop("path") or "[]")
            r["call"], r["direct"] = r.pop("key"), not any(p.endswith("*") for p in path)
            r["digis"] = aprs.path_info(",".join(["-"] + path))[2]
        pos = self.history.last_positions(sorted({d for r in rows for d in r["digis"]}))
        return {"now": time.time(), "rows": rows,
                "digis": {c: p for c, p in pos.items() if distance_km(self.lat, self.lon, *p) <= MAX_KM}}

    CELL = (0.05, 0.07)      # grados de latitud y longitud por casilla: unos 5,5 km de lado

    CLOSE = 100              # km hasta los que se compara lo directo con lo que llega por digipeater

    def coverage(self, hours, digi=False):
        """Zonas desde las que se oye a las estaciones y alcance por rumbo: solo en directo o, con digi, también por digipeater."""
        near = 300 if digi else self.CLOSE
        now, cells = time.time(), {}
        sectors = [{"km": 0, "call": None, "via_km": 0, "via_call": None, "direct": 0, "via": 0} for _ in range(36)]
        if not (self.lat or self.lon):
            return {"now": now, "cells": [], "sectors": sectors, "near": near, "size": self.CELL}
        seen = [set() for _ in range(36)]
        direct = [dict(r, direct=True) for r in self.history.radio_positions(now - hours * 3600, True)]
        for r in direct + (self.history.radio_positions(now - hours * 3600) if digi else []):
            km = distance_km(self.lat, self.lon, r["lat"], r["lon"])
            if r["key"] == self.me or not CALL_RE.match(r["key"]) or km > MAX_KM or flying((r["sym"] or "")[1:], r["comment"]) or (not r.get("direct") and km > near) or (km > 50 and self._jump(r)):
                continue
            k = (math.floor(r["lat"] / self.CELL[0]), math.floor(r["lon"] / self.CELL[1]))
            c = cells.setdefault(k, {"lat": round(k[0] * self.CELL[0], 4), "lon": round(k[1] * self.CELL[1], 4), "direct": 0, "all": 0, "calls": set(), "ts": 0, "km": round(km)})
            c["calls"].add(r["key"])
            c["ts"] = max(c["ts"], r["ts"])
            i = int(bearing(self.lat, self.lon, r["lat"], r["lon"]) // 10) % 36
            if r.get("direct"):
                c["direct"] += r["n"]
                if km > sectors[i]["km"]:
                    sectors[i].update(km=round(km, 1), call=r["key"])
                if km <= self.CLOSE:
                    sectors[i]["direct"] += 0 if k in seen[i] else 1
                    seen[i].add(k)
            else:
                c["all"] += r["n"]
                if km > sectors[i]["via_km"] and "*" in (r["path"] or ""):
                    sectors[i].update(via_km=round(km, 1), via_call=r["key"])
        for k, c in cells.items():
            c["calls"] = sorted(c["calls"])[:12]
            if not c["direct"] and c["km"] <= self.CLOSE:
                i = int(bearing(self.lat, self.lon, c["lat"] + self.CELL[0] / 2, c["lon"] + self.CELL[1] / 2) // 10) % 36
                sectors[i]["via"] += 1
        return {"now": now, "cells": list(cells.values()), "sectors": sectors, "near": near, "size": self.CELL}

    @staticmethod
    def _grid(now, hours):
        """Tramos del periodo, alineados con la hora local -> (horas por tramo, desfase, [hora de inicio])"""
        step = 1 if hours <= 48 else 6 if hours <= 200 else 24
        off = int(time.localtime(now).tm_gmtoff // 3600)
        first = int(now // 3600) - hours + 1
        return step, off, list(range((first + off) // step * step - off, int(now // 3600) + 1, step))

    def source_levels(self, calls, hours):
        """Nivel de audio con que llegan los paquetes de unas estaciones (sin SSID, todos los suyos), según quién los transmitió."""
        self.flush()
        now = time.time()
        step, off, grid = self._grid(now, hours)
        index, out = {b: i for i, b in enumerate(grid)}, {}
        for r in self.history.hourly(grid[0], "lvsrc"):
            src, by = r["key"].split("|")
            if not any(src == c or ("-" not in c and src.startswith(c + "-")) for c in calls):
                continue
            pts = out.setdefault((src, by), {})
            p = pts.setdefault(index[(r["hour"] + off) // step * step - off], [0, 0.0, r["lo"], r["hi"]])
            p[0], p[1], p[2], p[3] = p[0] + r["n"], p[1] + r["total"], min(p[2], r["lo"]), max(p[3], r["hi"])
        rows = []
        for (src, by), pts in out.items():
            n = sum(p[0] for p in pts.values())
            rows.append({"call": src, "via": None if by == src else by, "n": n, "avg": round(sum(p[1] for p in pts.values()) / n, 1),
                         "lo": min(p[2] for p in pts.values()), "hi": max(p[3] for p in pts.values()),
                         "points": [{"i": i, "n": p[0], "avg": round(p[1] / p[0], 1), "lo": p[2], "hi": p[3]} for i, p in sorted(pts.items())]})
        return {"step": step, "ts": [b * 3600 for b in grid], "low": self.low, "high": self.high, "series": sorted(rows, key=lambda r: -r["n"])}

    def report(self, hours):
        self.flush()
        now = time.time()
        step, off, grid = self._grid(now, hours)
        buckets = {b: {"ts": b * 3600, "rx": 0, "ig": 0, "tx": 0, "digi": 0, "gated": 0, "ip": 0, "air_rx": 0.0, "air_tx": 0.0} for b in grid}
        start = grid[0]
        top, levels = {}, {}
        for r in self.history.hourly(start):
            bk = buckets.get((r["hour"] + off) // step * step - off)
            if r["kind"] == "pkt" and bk and r["key"] in bk:
                bk[r["key"]] += r["n"]
            elif r["kind"] == "air" and bk:
                bk["air_" + r["key"]] += r["total"]
            elif r["kind"] == "src" and r["key"] != self.me:
                top[r["key"]] = top.get(r["key"], 0) + r["n"]
            elif r["kind"] == "level":
                v = levels.setdefault(r["key"], [0, 0.0, r["lo"], r["hi"], 0])
                v[0] += r["n"]
                v[1] += r["total"]
                v[2], v[3], v[4] = min(v[2], r["lo"]), max(v[3], r["hi"]), max(v[4], r["hour"])
        for bk in buckets.values():
            secs = max(60.0, min(step * 3600, now - bk["ts"]))
            bk["air_rx"], bk["air_tx"] = round(100 * bk["air_rx"] / secs, 2), round(100 * bk["air_tx"] / secs, 2)
        pos = self.history.last_positions(list(levels))
        have = bool(self.lat or self.lon)
        km = {c: distance_km(self.lat, self.lon, *p) for c, p in pos.items()} if have else {}
        lv = [{"call": c, "n": v[0], "avg": round(v[1] / v[0], 1), "lo": v[2], "hi": v[3], "last": v[4] * 3600,
               "km": round(km[c], 1) if km.get(c, MAX_KM + 1) <= MAX_KM else None}
              for c, v in levels.items()]
        far = next(({"call": r["key"], "km": r["km"]} for r in self.farthest(start * 3600, limit=1)), None)
        return {"now": now, "step": step, "buckets": list(buckets.values()), "low": self.low, "high": self.high,
                "top": [{"call": c, "n": n} for c, n in sorted(top.items(), key=lambda x: -x[1])[:15]],
                "levels": sorted(lv, key=lambda x: -x["n"])[:40], "stations": len(top), "far": far}

    def level_series(self, call, hours):
        self.flush()
        first = int(time.time() // 3600) - hours + 1
        return [{"ts": r["hour"] * 3600, "avg": round(r["total"] / r["n"], 1), "lo": r["lo"], "hi": r["hi"], "n": r["n"]}
                for r in self.history.hourly(first, "level", call)]
