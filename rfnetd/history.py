"""Histórico persistente (SQLite): logs en bruto, eventos legibles y mensajes APRS."""
import json
import os
import queue
import re
import sqlite3
import threading
import time

from urllib.parse import quote

from . import aprs
from .ssids import split_call

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw(id INTEGER PRIMARY KEY, ts REAL, src TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS raw_src ON raw(src, id);
CREATE INDEX IF NOT EXISTS raw_ts ON raw(ts);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, src TEXT, level TEXT, text TEXT, call TEXT);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, src TEXT, dest TEXT, text TEXT,
  msgno TEXT, kind TEXT, direction TEXT, gateway TEXT, path TEXT, conv TEXT, heard INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS msg_conv ON messages(conv, id);
CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, key TEXT, base TEXT, lat REAL, lon REAL,
  dir TEXT, gateway TEXT, path TEXT, comment TEXT, speed REAL, course REAL, sym TEXT);
CREATE INDEX IF NOT EXISTS pos_key ON positions(key, id);
CREATE INDEX IF NOT EXISTS pos_base ON positions(base, id);
CREATE INDEX IF NOT EXISTS pos_key_ts ON positions(key, ts);
CREATE TABLE IF NOT EXISTS hourly(hour INTEGER, kind TEXT, key TEXT, n INTEGER, total REAL, lo REAL, hi REAL,
  PRIMARY KEY(hour, kind, key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS records(key TEXT, direct INTEGER, km REAL, ts REAL, lat REAL, lon REAL, path TEXT, comment TEXT, sym TEXT,
  PRIMARY KEY(key, direct)) WITHOUT ROWID;
"""
INTERNET_RE = re.compile(r"^(TCPIP|TCPXX|qA)", re.I)      # elementos de ruta que solo aparecen en paquetes de APRS-IS
BULLETIN_RE = re.compile(r"^(BLN|NWS|SKY|CWA|BOM|ANN)", re.I)
LOG_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d{3} (.*)$")


SEARCH_CHUNK = 20000      # ids por tramo al buscar texto
SEARCH_BUDGET = 1.5       # s por petición; si no acaba, el cliente sigue desde «next»


def _like(q):
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class History:
    def __init__(self, path, days=30, max_raw_rows=1000000, internet_days=7, me=""):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.days, self.max_raw_rows = days, max_raw_rows
        self.internet_days, self.me = min(internet_days, days), me.upper()
        self.ro_uri = "file:%s?mode=ro" % quote(os.path.abspath(path))
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        for name, ddl in (("status", "TEXT"), ("tries", "INTEGER"), ("copies", "TEXT"), ("stages", "TEXT")):   # envíos propios: pending/sent/acked/rejected/failed
            if name not in cols:
                self.db.execute("ALTER TABLE messages ADD COLUMN %s %s" % (name, ddl))
        if "origin" not in {r[1] for r in self.db.execute("PRAGMA table_info(positions)")}:
            self.db.execute("ALTER TABLE positions ADD COLUMN origin TEXT")     # objetos: quién los anuncia (NULL = la propia estación)
        # limpieza de versiones anteriores: las definiciones de telemetría no son mensajes
        self.db.execute("DELETE FROM messages WHERE text GLOB 'PARM.*' OR text GLOB 'UNIT.*' "
                        "OR text GLOB 'EQNS.*' OR text GLOB 'BITS.*'")
        self.db.commit()
        self.lock = threading.Lock()
        self._last_pos = {}   # clave -> (lat, lon, ts): evita guardar la misma posición una y otra vez (radio e Internet, por separado)
        self.before_read = None   # lo pone el Hub: vuelca el bloque de Direwolf a medio agrupar
        self.q = queue.Queue()
        threading.Thread(target=self._writer, daemon=True, name="history").start()

    def _read(self, *queries):
        """Consultas en una conexión propia de solo lectura (WAL): no bloquean a quien escribe.
        queries: (sql, args)… -> lista de listas de dicts."""
        con = sqlite3.connect(self.ro_uri, uri=True, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            return [[dict(r) for r in con.execute(sql, args)] for sql, args in queries]
        finally:
            con.close()

    # --- escritura por lotes (cuida la SD) ---
    def _writer(self):
        while True:
            batch = [self.q.get()]
            end = time.time() + 1.0
            while len(batch) < 500 and time.time() < end:
                try:
                    batch.append(self.q.get(timeout=max(0.0, end - time.time())))
                except queue.Empty:
                    break
            with self.lock:
                for table, row in batch:
                    if table == "raw":
                        self.db.execute("INSERT OR IGNORE INTO raw VALUES(?,?,?,?)", row)
                    else:
                        self.db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?)", row)
                self.db.commit()
            for _ in batch:
                self.q.task_done()

    def flush(self):
        if self.before_read:
            self.before_read()
        self.q.join()

    def add_raw(self, id_, ts, src, text):
        self.q.put(("raw", (id_, ts, src, text)))

    def add_event(self, id_, ts, src, level, text, call=None):
        self.q.put(("event", (id_, ts, src, level, text, call)))

    def max_ids(self):
        with self.lock:
            r = self.db.execute("SELECT COALESCE(MAX(id),0) FROM raw").fetchone()[0]
            e = self.db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
        return r, e

    def empty(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM raw").fetchone()[0] == 0

    # --- posiciones por estación ---
    def add_position(self, ts, key, pkt):
        """Guarda una posición; la misma posición repetida solo se registra de nuevo pasados 10 min."""
        lat, lon = round(pkt["lat"], 5), round(pkt["lon"], 5)
        with self.lock:
            chan = (key, pkt.get("dir") == "ig" or bool(pkt.get("gateway")))
            last = self._last_pos.get(chan)
            if last and last[:2] == (lat, lon) and ts - last[2] < 600:
                return
            self._last_pos[chan] = (lat, lon, ts)
            self.db.execute(
                "INSERT INTO positions(ts,key,base,lat,lon,dir,gateway,path,comment,speed,course,sym,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, key, split_call(key)[0], lat, lon, pkt.get("dir"), pkt.get("gateway"), json.dumps(pkt.get("path") or []),
                 pkt.get("comment"), pkt.get("speed_kn"), pkt.get("course"),
                 (pkt.get("table") or "/") + (pkt.get("symbol") or ""), pkt.get("src") if pkt.get("name") else None))
            self.db.commit()

    def backfill_positions(self, parse_line):
        """Una sola vez: reconstruye las posiciones a partir de las líneas de Direwolf ya guardadas."""
        with self.lock:
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 1:
                return 0
            rows = self.db.execute("SELECT ts, text FROM raw WHERE src='direwolf' ORDER BY id").fetchall()
        n = 0
        for ts, text in ((t, ln) for t, block in rows for ln in block.split("\n")):
            pkt = parse_line(text)
            if pkt and "lat" in pkt and pkt["dir"] not in ("tx", "digi", "gated"):
                self.add_position(ts, pkt.get("name") or pkt["src"], pkt)
                n += 1
        with self.lock:
            self.db.execute("PRAGMA user_version = 1")
            self.db.commit()
        return n

    def positions(self, key="", base="", before=0, limit=100):
        """Posiciones de una estación (key) o de todos sus SSID (base), de más nueva a más antigua."""
        where, args = [], []
        if key:
            where.append("key = ?"); args.append(key)
        elif base:
            where.append("base = ?"); args.append(base.upper())
        else:
            return []
        if before:
            where.append("id < ?"); args.append(before)
        return self._read(("SELECT * FROM positions WHERE %s ORDER BY id DESC LIMIT ?" % " AND ".join(where), args + [limit]))[0]

    def station_summaries(self):
        """({clave: (n, ultimo)}) de posiciones, mensajes enviados y mensajes recibidos."""
        res = self._read(("SELECT key k, COUNT(*) n, MAX(ts) t FROM positions GROUP BY key", ()),
                         ("SELECT src k, COUNT(*) n, MAX(ts) t FROM messages WHERE kind = 'msg' GROUP BY src", ()),
                         ("SELECT dest k, COUNT(*) n, MAX(ts) t FROM messages WHERE kind = 'msg' GROUP BY dest", ()))
        return tuple({r["k"]: (r["n"], r["t"]) for r in rows} for rows in res)

    # --- estadísticas por hora ---
    HOURLY_SQL = ("INSERT INTO hourly VALUES(?,?,?,?,?,?,?) ON CONFLICT(hour, kind, key) DO UPDATE SET n = n + excluded.n, "
                  "total = total + excluded.total, lo = MIN(lo, excluded.lo), hi = MAX(hi, excluded.hi)")

    def add_hourly(self, rows):
        with self.lock:
            self.db.executemany(self.HOURLY_SQL, [k + tuple(v) for k, v in rows.items()])
            self.db.commit()

    def hourly(self, since_hour, kind="", key=""):
        where, args = "hour >= ?", [since_hour]
        if kind:
            where += " AND kind = ?"; args.append(kind)
        if key:
            where += " AND key = ?"; args.append(key)
        return self._read(("SELECT * FROM hourly WHERE %s ORDER BY hour" % where, args))[0]

    def backfill_hourly(self, acc, until):
        """Una sola vez: pasa al acumulador las líneas de Direwolf anteriores a «until» y guarda el resultado."""
        with self.lock:
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 2:
                return 0
        n = self._replay_direwolf(acc, until)
        with self.lock:           # todo o nada: si se corta antes, se repite entero en el siguiente arranque
            self.db.executemany(self.HOURLY_SQL, [k + tuple(v) for k, v in acc.rows.items() if k[1] != "lvsrc"])      # de eso se ocupa backfill_sources
            self.db.execute("PRAGMA user_version = 2")
            self.db.commit()
        return n

    def _replay_direwolf(self, acc, until):
        n, last = 0, 0
        while True:
            rows = self._read(("SELECT id, ts, src, text FROM raw WHERE id > ? ORDER BY id LIMIT 5000", (last,)))[0]
            if not rows:
                return n
            last = rows[-1]["id"]
            for r in rows:
                if r["src"] == "direwolf" and r["ts"] < until:
                    for ln in r["text"].split("\n"):
                        acc.line(r["ts"], ln)
                    n += 1
            time.sleep(0.05)      # deja sitio al resto del servicio

    def backfill_sources(self, acc, until):
        """Una sola vez: nivel por estación de origen («lvsrc») a partir del log guardado; el resto de estadísticas ya está."""
        with self.lock:
            if self.db.execute("PRAGMA user_version").fetchone()[0] != 3:
                return 0
        n = self._replay_direwolf(acc, until)
        with self.lock:
            self.db.executemany(self.HOURLY_SQL, [k + tuple(v) for k, v in acc.rows.items() if k[1] == "lvsrc"])
            self.db.execute("PRAGMA user_version = 4")
            self.db.commit()
        return n

    def skip_backfill_hourly(self):
        with self.lock:
            self.db.execute("PRAGMA user_version = 4")
            self.db.commit()

    def last_positions(self, keys):
        """{clave: (lat, lon)} de la última posición guardada."""
        if not keys:
            return {}
        res = self._read(*[("SELECT lat, lon FROM positions WHERE key = ? ORDER BY id DESC LIMIT 1", (k,)) for k in keys])
        return {k: (r[0]["lat"], r[0]["lon"]) for k, r in zip(keys, res) if r}

    RF_SQL = "dir = 'rx' AND gateway IS NULL AND origin IS NULL"      # oída por radio, no traída de Internet por un IGate ni objeto

    def radio_positions(self, since, direct=False):
        """Posiciones distintas oídas por radio, con los datos de la última vez que se recibió cada una."""
        return self._read(("SELECT key, lat, lon, COUNT(*) n, MAX(ts) ts, path, comment, sym FROM positions WHERE ts >= ? AND %s%s "
                           "GROUP BY key, lat, lon" % (self.RF_SQL, " AND instr(path, '*') = 0" if direct else ""), (since,)))[0]

    def radio_neighbours(self, key, ts, lat, lon):
        """Las posiciones por radio anterior y posterior a ts que sean distintas de (lat, lon)."""
        sql = ("SELECT lat, lon, ts FROM positions WHERE key = ? AND ts %s ? AND NOT (lat = ? AND lon = ?) AND " + self.RF_SQL +
               " ORDER BY ts %s LIMIT 1")
        a, b = self._read((sql % ("<", "DESC"), (key, ts, lat, lon)), (sql % (">", "ASC"), (key, ts, lat, lon)))
        return a + b

    def heard_direct(self, key, since):
        return bool(self._read(("SELECT 1 FROM positions WHERE key = ? AND ts >= ? AND instr(path, '*') = 0 AND %s LIMIT 1" % self.RF_SQL, (key, since)))[0])

    def last_seen(self, call):
        """Última posición de un indicativo; sin SSID, la de cada uno de los suyos, de más a menos reciente."""
        where = "key = ?" if "-" in call else "base = ?"
        return self._read(("SELECT p.* FROM positions p JOIN (SELECT MAX(id) id FROM positions WHERE %s GROUP BY key) m ON m.id = p.id "
                           "ORDER BY p.ts DESC" % where, (call,)))[0]

    def level_hours(self, since_hour):
        return self._read(("SELECT hour, key, n FROM hourly WHERE hour >= ? AND kind = 'level'", (since_hour,)))[0]

    # --- récords: la mejor distancia de cada estación, para siempre ---
    def update_records(self, rows, direct):
        with self.lock:
            self.db.executemany(
                "INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key, direct) DO UPDATE SET km = excluded.km, ts = excluded.ts, "
                "lat = excluded.lat, lon = excluded.lon, path = excluded.path, comment = excluded.comment, sym = excluded.sym "
                "WHERE excluded.km > records.km",
                [(r["key"], int(direct), r["km"], r["ts"], r["lat"], r["lon"], r["path"], r["comment"], r["sym"]) for r in rows])
            self.db.commit()

    def records(self, direct):
        return self._read(("SELECT key, km, ts, lat, lon, path, comment, sym FROM records WHERE direct = ? ORDER BY km DESC", (int(direct),)))[0]

    def recent_peers(self, limit=12):
        return [r["dest"] for r in self._read(("SELECT dest, MAX(ts) t FROM messages WHERE direction = 'tx' AND kind = 'msg' "
                                               "GROUP BY dest ORDER BY t DESC LIMIT ?", (limit,)))[0]]

    def mark_objects(self, parse_line):
        """Una sola vez: marca como objetos las posiciones antiguas cuyo nombre anunció otra estación (según el log guardado)."""
        with self.lock:
            if self.db.execute("PRAGMA user_version").fetchone()[0] != 2:
                return 0
        names, last = {}, 0
        while True:
            rows = self._read(("SELECT id, text FROM raw WHERE id > ? ORDER BY id LIMIT 5000", (last,)))[0]
            if not rows:
                break
            last = rows[-1]["id"]
            for r in rows:
                if ":;" in r["text"] or ":)" in r["text"]:
                    for pkt in filter(None, map(parse_line, r["text"].split("\n"))):
                        if pkt.get("name"):
                            names[pkt["name"]] = pkt["src"]
            time.sleep(0.05)
        heard = {r["key"] for r in self._read(("SELECT DISTINCT key FROM hourly WHERE kind = 'src'", ()))[0]}
        n = 0
        with self.lock:
            for name, src in names.items():
                if name not in heard:      # si además transmite con ese nombre, es una estación
                    n += self.db.execute("UPDATE positions SET origin = ? WHERE key = ? AND origin IS NULL", (src, name)).rowcount
            self.db.execute("PRAGMA user_version = 3")
            self.db.commit()
        return n

    # --- mensajes APRS ---
    def add_message(self, ts, pkt, status=None, tries=None):
        """Guarda un mensaje; las copias repetidas (digipeaters, reintentos) solo suben 'heard'.
        Los propios (dir 'tx') no cuentan como copias: el eco [0L] de Direwolf no es otra recepción."""
        txt = pkt["text"]
        kind = "ack" if txt.startswith("ack") else "rej" if txt.startswith("rej") else \
               "bulletin" if BULLETIN_RE.match(pkt["to"]) else "msg"
        conv = ("BLN:" + pkt["to"]) if kind == "bulletin" else "|".join(sorted([pkt["src"], pkt["to"]]))
        with self.lock:
            dup = self.db.execute(
                "SELECT id, ts, copies FROM messages WHERE src=? AND dest=? AND text=? AND IFNULL(msgno,'')=? AND ts>?",
                (pkt["src"], pkt["to"], txt, pkt.get("msgno") or "", ts - 600)).fetchone()
            if dup:
                if pkt.get("dir") != "tx":
                    # rutas extra: otras copias del mismo mensaje (digipeaters, IGates) con su retraso
                    copies = json.loads(dup[2] or "[]")[:19]
                    copies.append({"dt": round(max(0.0, ts - dup[1]), 1), "path": pkt["path"], "gateway": pkt.get("gateway")})
                    self.db.execute("UPDATE messages SET heard=heard+1, copies=? WHERE id=?", (json.dumps(copies), dup[0]))
                    self.db.commit()
                return None
            cur = self.db.execute(
                "INSERT INTO messages(ts,src,dest,text,msgno,kind,direction,gateway,path,conv,status,tries) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, pkt["src"], pkt["to"], txt, pkt.get("msgno"), kind, pkt["dir"], pkt.get("gateway"),
                 json.dumps(pkt["path"]), conv, status, tries))
            self.db.commit()
            return cur.lastrowid

    def delete_message(self, id_):
        with self.lock:
            self.db.execute("DELETE FROM messages WHERE id=?", (id_,))
            self.db.commit()

    def mark_stage(self, dest, msgno, text, stage, ts, who=()):
        """Anota por dónde ha pasado un mensaje nuestro. stage: rf (transmitido), digi (repetido), is (en APRS-IS)."""
        with self.lock:
            r = self.db.execute("SELECT id, stages FROM messages WHERE direction='tx' AND kind IN ('msg','bulletin') AND dest=? "
                                "AND IFNULL(msgno,'')=? AND text=? AND ts > ? ORDER BY id DESC LIMIT 1",
                                (dest, msgno or "", text, ts - 3600)).fetchone()
            if not r:
                return None
            st = json.loads(r[1] or "{}")
            s = st.setdefault(stage, {"ts": round(ts, 1), "n": 0, "who": []})
            s["n"] += 1
            s["who"] += [w for w in who if w not in s["who"]][:10]
            self.db.execute("UPDATE messages SET stages=? WHERE id=?", (json.dumps(st), r[0]))
            self.db.commit()
            return r[0]

    def set_status(self, id_, status):
        with self.lock:
            self.db.execute("UPDATE messages SET status=? WHERE id=?", (status, id_))
            self.db.commit()

    def set_tries(self, id_, tries):
        with self.lock:
            self.db.execute("UPDATE messages SET tries=? WHERE id=?", (tries, id_))
            self.db.commit()

    def settle_tx(self, peer, msgno, status):
        """ack/rej recibido de 'peer' para nuestro mensaje msgno -> id del mensaje o None."""
        with self.lock:
            r = self.db.execute("SELECT id FROM messages WHERE direction='tx' AND dest=? AND msgno=? "
                                "AND status='pending' ORDER BY id DESC LIMIT 1", (peer, msgno)).fetchone()
            if r:
                self.db.execute("UPDATE messages SET status=? WHERE id=?", (status, r[0]))
                self.db.commit()
            return r[0] if r else None

    def fail_pending(self):
        with self.lock:
            n = self.db.execute("UPDATE messages SET status='failed' WHERE status='pending'").rowcount
            self.db.commit()
            return n

    def messages_by_ids(self, ids):
        ids = [int(i) for i in ids][:200]
        if not ids:
            return []
        return self._read(("SELECT * FROM messages WHERE id IN (%s)" % ",".join("?" * len(ids)), ids))[0]

    # --- consultas paginadas (id descendente, se devuelven en orden cronológico) ---
    def _page(self, table, cols, where, args, before, until, q, limit, qcols):
        where, args = list(where), list(args)
        if before:
            where.append("id < ?"); args.append(before)
        if until:
            where.append("ts <= ?"); args.append(until)
        if q:
            where.append("(" + " OR ".join("%s LIKE ? ESCAPE '\\'" % c for c in qcols) + ")")
            args += [_like(q)] * len(qcols)
        sql = "SELECT %s FROM %s %s ORDER BY id DESC LIMIT ?" % (cols, table, ("WHERE " + " AND ".join(where)) if where else "")
        rows = self._read((sql, args + [limit]))[0]
        rows.reverse()
        return rows

    def search(self, table, q, src="", before=0, until=0, limit=200, budget=SEARCH_BUDGET):
        """Busca texto en «raw» o «events» de más nuevo a más antiguo, por tramos de ids y con tiempo acotado.
        -> {"rows": en orden cronológico, "next": sigue antes de este id, "done": no queda nada más}"""
        self.flush()
        cols = "id AS seq, ts, text" if table == "raw" else "id AS seq, ts, src, level, text, call"
        end, rows = time.monotonic() + budget, []
        con = sqlite3.connect(self.ro_uri, uri=True, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            low = con.execute("SELECT COALESCE(MIN(id), 0) FROM " + table).fetchone()[0]
            hi = before or con.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM " + table).fetchone()[0]
            if until and not before:      # salta directamente a la fecha
                r = con.execute("SELECT id FROM %s WHERE ts <= ? ORDER BY ts DESC LIMIT 1" % table, (until,)).fetchone()
                hi = min(hi, r[0] + 1000) if r else low
            while hi > low:
                lo = hi - SEARCH_CHUNK
                where, args = "id >= ? AND id < ? AND text LIKE ? ESCAPE '\\'", [lo, hi, _like(q)]
                if src:
                    where += " AND +src = ?"; args.append(src)      # «+»: recorrer por id es más rápido que por el índice
                if until:
                    where += " AND ts <= ?"; args.append(until)
                rows += [dict(r) for r in con.execute(
                    "SELECT %s FROM %s WHERE %s ORDER BY id DESC LIMIT ?" % (cols, table, where), args + [limit - len(rows)])]
                hi = lo
                if len(rows) >= limit:
                    hi = rows[-1]["seq"]
                    break
                if time.monotonic() > end:
                    break
        finally:
            con.close()
        rows.reverse()
        return {"rows": rows, "next": max(hi, low), "done": hi <= low}

    def raw(self, src, before=0, until=0, q="", limit=200):
        self.flush()
        rows = self._page("raw", "id AS seq, ts, text", ["src = ?"], [src], before, until, q, limit, ["text"])
        return rows

    def events(self, src="", before=0, until=0, q="", limit=200):
        self.flush()
        return self._page("events", "id AS seq, ts, src, level, text, call", ["src = ?"] if src else [],
                          [src] if src else [], before, until, q, limit, ["text"])

    @staticmethod
    def _who(peer, base):
        """Condición «de o para» una estación (peer) o cualquiera de sus SSID (base)."""
        if peer:
            return ["(src = ? OR dest = ?)"], [peer, peer]
        if base:
            like = _like(base)[1:-1] + "-%"
            return ["(src = ? OR dest = ? OR src LIKE ? ESCAPE '\\' OR dest LIKE ? ESCAPE '\\')"], [base, base, like, like]
        return [], []

    def conversations(self, limit=200):
        rows = self._read((
            "SELECT m.conv, c.n, c.last_id, m.ts, m.src last_src, m.text last_text FROM "
            "(SELECT conv, COUNT(*) n, MAX(id) last_id FROM messages WHERE kind != 'ack' AND kind != 'rej' "
            "GROUP BY conv ORDER BY last_id DESC LIMIT ?) c JOIN messages m ON m.id = c.last_id ORDER BY c.last_id DESC", (limit,)))[0]
        for r in rows:
            conv = r["conv"]
            r["bulletin"] = conv.startswith("BLN:")
            r["peers"] = conv[4:].split() if r["bulletin"] else conv.split("|")
        return rows

    def messages(self, conv="", before=0, after=0, q="", limit=100, to="", peer="", base="", noack=False):
        where, args = self._who(peer, base)
        if noack:
            where.append("kind NOT IN ('ack', 'rej')")
        if conv:
            where.append("conv = ?"); args.append(conv)
        if to.endswith("*"):       # todos los SSID de un indicativo
            where.append("(dest = ? OR dest LIKE ? ESCAPE '\\')"); args += [to[:-1], _like(to[:-1])[1:-1] + "-%"]
        elif to:
            where.append("dest = ?"); args.append(to)
        if after:
            where.append("id > ?"); args.append(after)
            sql = "SELECT * FROM messages WHERE %s ORDER BY id LIMIT ?" % " AND ".join(where)
            return self._read((sql, args + [limit]))[0]
        return self._page("messages", "*", where, args, before, 0, q, limit, ["text", "src", "dest"])

    # --- mantenimiento ---
    def _delete_ids(self, table, ids):
        for i in range(0, len(ids), 500):      # por tandas: no bloquea mucho rato a quien escribe
            with self.lock:
                self.db.executemany("DELETE FROM %s WHERE id = ?" % table, [(x,) for x in ids[i:i + 500]])
                self.db.commit()
        return len(ids)

    def prune_internet(self):
        """Lo que llegó por Internet (APRS-IS, o por radio a través de un IGate) se guarda menos días -> {tabla: filas borradas}.
        Se conservan los mensajes de esta estación y los que también se oyeron por radio sin IGate."""
        cutoff = time.time() - self.internet_days * 86400
        raw, pos, events, msgs = self._read(
            ("SELECT id, text FROM raw WHERE ts < ? AND src = 'direwolf' AND (text LIKE '[ig>tx]%' OR instr(text, ':}'))", (cutoff,)),
            ("SELECT id FROM positions WHERE ts < ? AND (dir = 'ig' OR gateway IS NOT NULL)", (cutoff,)),
            ("SELECT id FROM events WHERE ts < ? AND level = 'packet' AND (text LIKE '%— recibido de Internet por el IGate %' "
             "OR text LIKE '%— retransmitido por el IGate %')", (cutoff,)),
            ("SELECT id, direction, copies FROM messages WHERE ts < ? AND (direction = 'ig' OR (direction = 'rx' AND gateway IS NOT NULL)) "
             "AND src != ? AND dest != ?", (cutoff, self.me, self.me)))

        def foreign(text):      # todos los paquetes de la fila (el recibido y su copia subida) vienen de Internet
            pkts = [p for p in map(aprs.parse_line, text.split("\n")) if p]
            return bool(pkts) and all(p["dir"] == "ig" or p.get("gateway") for p in pkts)

        def by_radio(m):
            return any(not c.get("gateway") and not any(INTERNET_RE.match(p) for p in c["path"]) for c in json.loads(m["copies"] or "[]"))

        return {"raw": self._delete_ids("raw", [r["id"] for r in raw if foreign(r["text"])]),
                "positions": self._delete_ids("positions", [r["id"] for r in pos]),
                "events": self._delete_ids("events", [r["id"] for r in events]),
                "messages": self._delete_ids("messages", [m["id"] for m in msgs if not by_radio(m)])}

    def prune(self):
        cutoff = time.time() - self.days * 86400
        with self.lock:
            self.db.execute("DELETE FROM raw WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM positions WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM hourly WHERE hour < ?", (int(cutoff // 3600) - 335 * 24,))    # un año
            n = self.db.execute("SELECT COUNT(*) FROM raw").fetchone()[0]
            if n > self.max_raw_rows:
                self.db.execute("DELETE FROM raw WHERE id IN (SELECT id FROM raw ORDER BY id LIMIT ?)", (n - self.max_raw_rows,))
            self.db.commit()


def import_logs(hub, cfg, sources):
    """Primer arranque: reconstruye histórico y estaciones a partir de los ficheros de log."""
    d = cfg.get("logs", "dir")
    cutoff = time.time() - cfg.int("history", "days") * 86400
    rows = []
    for src in sources:
        base = os.path.join(d, src + ".log")
        files = ["%s.%d" % (base, i) for i in range(cfg.int("logs", "backups"), 0, -1)] + [base]
        for path in files:
            try:
                with open(path, errors="replace") as f:
                    for n, line in enumerate(f):
                        m = LOG_RE.match(line.rstrip("\n"))
                        if m:
                            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                            if ts >= cutoff:
                                rows.append((ts, len(rows), src, m.group(2)))
            except OSError:
                continue
    rows.sort()
    for ts, _, src, text in rows:
        hub.ingest(src, text, ts=ts, replay=True)
    return len(rows)
