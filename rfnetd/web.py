"""Servidor HTTP: página estática + API JSON + audio.

Seguridad: con [web] password todo exige Basic auth; sin contraseña la web es de solo lectura
(sin control de radio/Direwolf ni audio). Las peticiones POST exigen además la cabecera
X-Requested-With: rfnetd y JSON, que un sitio ajeno no puede enviar (anti-CSRF).
"""
import base64
import gzip
import hmac
import json
import os
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import dwconf
from .bot import PHONE
from .guests import Limit
from .ssids import build_groups
from .tx import TxError, clean_text, parse_call

STATIC = os.path.join(os.path.dirname(__file__), "static")
MAX_BODY = 16384
TYPES = {"js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "png": "image/png", "webmanifest": "application/manifest+json"}
FILES_RE = re.compile(r"/(leaflet/(?:images/)?[a-z0-9.-]+\.(?:js|css|png)|extra\.js|sw\.js|manifest\.webmanifest|icon-[a-z0-9-]+\.png)")
GUEST_SHARED = {"/api/conversations", "/api/stations", "/api/positions", "/api/ssids", "/api/stats", "/api/far", "/api/coverage"}
# El navegador pide estos ficheros por su cuenta, a veces sin credenciales, para instalar la aplicación: no contienen datos
OPEN_RE = re.compile(r"/(sw\.js|manifest\.webmanifest|icon-[a-z0-9-]+\.png)")


def make_server(cfg, hub, store, supervisor, radio, audio, controls, history, tx, stats=None, notifier=None, watch=None, backup=None):
    password = cfg.get("web", "password")
    user = cfg.get("web", "user")
    control = bool(password)

    def dw_state():
        base_path = cfg.get("direwolf", "base_conf")
        out = {"managed": False, "chain_on": supervisor.chain_on, "state": supervisor.state,
               "procs": supervisor.status()["procs"]}
        if not base_path:
            return out
        try:
            with open(base_path) as f:
                vals, avail = dwconf.parse_base(f.read())
        except OSError as e:
            out["error"] = str(e)
            return out
        saved = controls.get("dw_opts")
        for k, v in saved.items():
            vals[k] = v
        out.update(managed=True, values=vals, schema=dwconf.schema(avail), saved=sorted(saved))
        return out

    def book():
        return {"contacts": controls.get("contacts"), "templates": controls.get("templates"), "recent": history.recent_peers()}

    def follow(guest=None):
        """Estaciones cuyo nivel de audio se muestra en Estadísticas; mientras no se elijan, la propia."""
        calls = controls.get("levels")
        if calls is None:
            calls = [cfg.get("station", "callsign").upper().split("-")[0]]
        return calls + ([guest["call"]] if guest and guest["call"] not in calls else [])

    bad_login = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "rfnetd"
        guest = None         # invitado que hace la petición; None = dueño

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", extra=None):
            packed = len(body) > 1000 and not ctype.startswith("image/") and "gzip" in self.headers.get("Accept-Encoding", "")
            if packed:
                body = gzip.compress(body, 4)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if packed:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            if "Cache-Control" not in (extra or {}):
                self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode())

        def _err(self, code, msg):
            self._json({"error": msg}, code)

        def _authed(self):
            if not password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                    ok_u = hmac.compare_digest(u.encode(), user.encode())
                    ok_p = hmac.compare_digest(p.encode(), password.encode())
                    if ok_u and ok_p:
                        return True
                    self.guest = notifier.guests.login(u, p) if notifier and notifier.guests else None
                    if self.guest:
                        return True
                    with bad_login:          # de uno en uno: frena a quien pruebe contraseñas sin molestar a los demás
                        time.sleep(0.5)
                except (ValueError, UnicodeDecodeError):
                    pass
            self._send(401, b"autenticacion requerida", "text/plain",
                       {"WWW-Authenticate": 'Basic realm="rfnetd", charset="UTF-8"'})
            return False

        # ---------- GET ----------
        def do_GET(self):
            u = urlparse(self.path)
            if not OPEN_RE.fullmatch(u.path) and not self._authed():
                return
            q = {k: v[0] for k, v in parse_qs(u.query).items()}

            def num(key, default=0):
                try:
                    return int(q.get(key, default))
                except ValueError:
                    return default

            if self.guest and self._guest_get(u.path, q, num) is not False:
                return
            if u.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            m = re.fullmatch(r"/symbols/(aprs-symbols-48-[012]\.png)", u.path)
            if m:   # hojas de iconos APRS (aprs.fi, ver static/symbols/COPYRIGHT.md)
                with open(os.path.join(STATIC, "symbols", m[1]), "rb") as f:
                    return self._send(200, f.read(), "image/png", {"Cache-Control": "max-age=86400"})
            m = FILES_RE.fullmatch(u.path)
            if m and os.path.isfile(os.path.join(STATIC, m[1])):
                with open(os.path.join(STATIC, m[1]), "rb") as f:
                    return self._send(200, f.read(), TYPES[m[1].rsplit(".", 1)[1]],
                                      {"Cache-Control": "max-age=604800" if m[1].startswith("leaflet/") else "no-cache"})
            if u.path == "/api/notify":
                return self._json(dict(notifier.status(), watch=watch.status(), backup=backup.status(), control=control, now=time.time()))
            if u.path == "/api/book":
                return self._json(book())
            if u.path == "/api/coverage":
                return self._json(stats.coverage(min(max(num("hours", 720), 1), 8760), q.get("digi") == "1"))
            if u.path == "/api/status":
                st = supervisor.status()
                with hub.lock:
                    st["counters"] = dict(hub.counters)
                st["station"] = {"callsign": cfg.get("station", "callsign"),
                                 "lat": cfg.float("station", "lat"), "lon": cfg.float("station", "lon")}
                st["control"] = control
                dw = st["procs"].get("direwolf")
                st["igate"] = hub.igate if dw and dw["alive"] else {"state": None, "server": None, "since": None}
                st["radio"] = {k: v for k, v in radio.snapshot().items() if k != "channels"}
                st["audio"] = audio.status()
                st["now"] = time.time()
                return self._json(st)
            if u.path == "/api/logs":
                rows, last = hub.get_raw(q.get("src", "direwolf"), num("after"), min(num("limit", 500), 2000))
                return self._json({"rows": rows, "last": last})
            if u.path == "/api/events":
                rows, last = hub.get_events(num("after"), min(num("limit", 500), 2000))
                return self._json({"rows": rows, "last": last})
            if u.path == "/api/history/raw":
                src = q.get("src", "direwolf")
                if src not in hub.raw:
                    return self._err(400, "fuente desconocida")
                if q.get("q"):
                    return self._json(history.search("raw", q["q"][:100], src, num("before"), num("until"), min(num("limit", 200), 1000)))
                return self._json({"rows": history.raw(src, num("before"), num("until"), q.get("q", "")[:100],
                                                       min(num("limit", 200), 1000))})
            if u.path == "/api/history/events":
                if q.get("q"):
                    return self._json(history.search("events", q["q"][:100], q.get("src", ""), num("before"), num("until"),
                                                     min(num("limit", 200), 1000)))
                return self._json({"rows": history.events(q.get("src", ""), num("before"), num("until"),
                                                          q.get("q", "")[:100], min(num("limit", 200), 1000))})
            if u.path == "/api/conversations":
                return self._json({"rows": history.conversations()})
            if u.path == "/api/tx":
                return self._json(dict(tx.status(), control=control))
            if u.path == "/api/messages":
                if q.get("ids"):
                    ids = [i for i in q["ids"].split(",") if i.isdigit()]
                    return self._json({"rows": history.messages_by_ids(ids)})
                return self._json({"rows": history.messages(q.get("conv", ""), num("before"), num("after"),
                                                            q.get("q", "")[:100], min(num("limit", 100), 500), q.get("to", "")[:12],
                                                            q.get("peer", "")[:20], q.get("base", "")[:20].upper(), q.get("noack") == "1"),
                                   "me": cfg.get("station", "callsign").upper()})
            if u.path == "/api/ssids":
                ssid = q.get("ssid", "")
                win = num("window")
                pos, sent, rcvd = history.station_summaries()
                groups = build_groups(store.snapshot(), pos, sent, rcvd, q.get("q", "")[:30],
                                      int(ssid) if ssid.isdigit() and int(ssid) <= 15 else None,
                                      time.time() - win if win > 0 else 0)
                return self._json({"groups": groups, "now": time.time(), "me": cfg.get("station", "callsign").upper()})
            if u.path == "/api/positions":
                return self._json({"rows": history.positions(q.get("call", "")[:20], q.get("base", "")[:20],
                                                             num("before"), min(num("limit", 100), 1000))})
            if u.path == "/api/stats":
                hours = min(max(num("hours", 24), 1), 720)
                if q.get("call"):
                    return self._json({"rows": stats.level_series(q["call"][:12].upper(), hours)})
                if q.get("src"):
                    return self._json(stats.source_levels([c for c in q["src"].upper().split(",") if c][:12], hours))
                return self._json(dict(stats.report(hours), follow=follow(self.guest)))
            if u.path == "/api/far":
                return self._json(stats.far_report(min(max(num("hours", 720), 0), 8760), q.get("direct") == "1"))
            if u.path == "/api/stations":
                if "after" in q:     # incremental: solo lo que ha cambiado desde «after»
                    return self._json(dict(store.changes(q.get("boot", ""), num("after")), now=time.time()))
                return self._json({"stations": store.snapshot(), "now": time.time()})
            if u.path == "/api/radio":
                return self._json(dict(radio.snapshot(), control=control))
            if u.path == "/api/direwolf":
                return self._json(dict(dw_state(), control=control))
            if u.path == "/api/network":
                return self._json(supervisor.iface_info())
            if u.path == "/api/audio":
                return self._json(dict(audio.status(), control=control))
            if u.path == "/stream":
                return self._stream()
            self._send(404, b"not found", "text/plain")

        def _stream(self):
            if not control or not audio.enabled:
                return self._send(403, b"audio desactivado", "text/plain")
            q = audio.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    try:
                        chunk = q.get(timeout=10)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                audio.unsubscribe(q)

        # ---------- POST ----------
        def do_POST(self):
            if not control:
                return self._err(403, "control desactivado: define [web] password en rfnetd.conf")
            if not self._authed():
                return
            if self.headers.get("X-Requested-With") != "rfnetd" or \
                    not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._err(400, "falta X-Requested-With o Content-Type JSON")
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_BODY:
                    raise ValueError
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._err(400, "cuerpo JSON no válido")
            route = urlparse(self.path).path
            if self.guest:
                return self._guest_post(route, body)
            try:
                if route == "/api/radio":
                    return self._radio(body)
                if route == "/api/direwolf":
                    return self._direwolf(body)
                if route == "/api/tx":
                    return self._tx(body)
                if route == "/api/notify":
                    return self._json(notifier.command(body))
                if route == "/api/backup":
                    backup.start()
                    return self._json({"result": "ok"})
                if route == "/api/book":
                    return self._book(body)
            except TxError as e:
                return self._err(409, str(e))
            except (ValueError, KeyError, TypeError) as e:
                return self._err(400, str(e))
            except OSError as e:
                return self._err(503, str(e))
            self._err(404, "no existe")

        def _guest_get(self, path, q, num):
            """Lo que puede pedir un invitado: consulta sin configuración.
            Es una lista cerrada: lo que no está aquí no existe para él. Devuelve False si es un fichero común."""
            gs, g = notifier.guests, self.guest
            limit = lambda d, top: min(max(num("limit", d), 1), top)
            if path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:      # la página oculta lo que no le corresponde
                    page = f.read().replace('<html lang="es">', '<html lang="es" class="guest" data-guest="%s">' % g["call"], 1)
                return self._send(200, page.encode(), "text/html; charset=utf-8")
            if path == "/api/guest":
                return self._json(gs.web(g))
            if path == "/api/status":
                st = supervisor.status()
                r, a, dw = radio.snapshot(), audio.status(), st["procs"].get("direwolf")
                with hub.lock:
                    counters = dict(hub.counters)
                return self._json({
                    "state": st["state"], "interface": st["interface"], "interface_up": st["interface_up"], "ptt": None, "rx_silence": st["rx_silence"],
                    "procs": {n: {"alive": p["alive"], "restarts": 0} for n, p in st["procs"].items()}, "counters": counters, "control": False,
                    "station": {"callsign": cfg.get("station", "callsign"), "lat": cfg.float("station", "lat"), "lon": cfg.float("station", "lon")},
                    "igate": hub.igate if dw and dw["alive"] else {"state": None, "server": None, "since": None},
                    "radio": {"enabled": r["enabled"], "connected": r["connected"]},
                    "audio": {k: a[k] for k in ("enabled", "running", "listeners", "error")}, "now": time.time()})
            if path == "/api/logs":          # de los registros, solo Direwolf
                rows, last = hub.get_raw("direwolf", num("after"), limit(500, 2000))
                return self._json({"rows": rows, "last": last})
            if path == "/api/events":
                rows, last = hub.get_events(num("after"), limit(500, 2000))
                return self._json({"rows": [e for e in rows if e["src"] == "direwolf"], "last": last})
            if path in ("/api/history/raw", "/api/history/events"):
                table, text = path.rsplit("/", 1)[1], q.get("q", "")[:100]
                if text:
                    return self._json(history.search(table, text, "direwolf", num("before"), num("until"), limit(200, 1000)))
                return self._json({"rows": getattr(history, table)("direwolf", num("before"), num("until"), "", limit(200, 1000))})
            if path == "/api/messages":
                if q.get("ids"):
                    rows = history.messages_by_ids([i for i in q["ids"].split(",") if i.isdigit()])
                else:
                    to = (g["call"] if "-" in g["call"] else g["call"] + "*") if q.get("to") else ""
                    rows = history.messages(q.get("conv", ""), num("before"), num("after"), q.get("q", "")[:100], limit(100, 500), to, noack=q.get("noack") == "1")
                return self._json({"rows": rows, "me": g["call"]})
            if path == "/api/tx":
                return self._json(gs.tx_status(g))
            if path == "/stream":
                return self._stream()
            if path in GUEST_SHARED or path.startswith("/symbols/") or FILES_RE.fullmatch(path):
                return False                 # igual que para el dueño: no contienen configuración
            self._err(403, "sin acceso")

        def _guest_post(self, path, b):
            gs = notifier.guests
            if path != "/api/tx" or b.get("action") != "message":
                return self._err(403, "sin acceso")
            try:
                to = str(b.get("to", "")).strip().upper()
                parse_call(to)
                r = gs.send(self.guest, to, clean_text(str(b.get("text", "")).translate(PHONE)))
            except Limit as e:
                return self._err(429, str(e))
            except (TxError, ValueError) as e:
                return self._err(409, str(e))
            self._json(dict(gs.tx_status(self.guest), result=r))

        def _book(self, b):
            if "contacts" in b:
                rows = {}
                for c in list(b["contacts"])[:100]:
                    call = str(c["call"]).strip().upper()
                    parse_call(call)
                    rows[call] = {"call": call, "name": str(c.get("name", "")).strip()[:30]}
                controls.set("contacts", sorted(rows.values(), key=lambda c: c["call"]))
            if "templates" in b:
                controls.set("templates", list(dict.fromkeys(clean_text(str(t)) for t in list(b["templates"])[:50])))
            if "levels" in b:
                calls = list(dict.fromkeys(str(c).strip().upper() for c in list(b["levels"])[:12]))
                for c in calls:
                    parse_call(c)
                controls.set("levels", calls)
            self._json(dict(book(), levels=follow()))

        def _radio(self, b):
            if not radio.enabled or not radio.state["connected"]:
                return self._err(503, "radio no conectada")
            act = b.get("action")
            if act == "channel":
                radio.set_channel(int(b["channel"]), int(b.get("group", 1)))
            elif act == "monitor":
                radio.set_monitor(bool(b["on"]))
            elif act == "scan":
                radio.set_scan(bool(b["on"]))
            else:
                raise ValueError("acción desconocida")
            hub.log_src("radio", "Orden desde la web: %s %s" % (act, {k: v for k, v in b.items() if k != "action"}))
            self._json(radio.snapshot())

        def _tx(self, b):
            act = b.get("action")
            who = self.client_address[0]
            if act == "message":
                r = tx.send_message(str(b.get("to", "")), str(b.get("text", "")))
            elif act == "status":
                r = tx.send_status(str(b.get("text", "")))
            elif act == "position":
                r = tx.send_position(str(b.get("comment", "")))
            elif act == "via":
                tx.set_via(b.get("value"))
                hub.log("Envío APRS por %s desde la web (%s)" % (tx.VIA_NAMES[tx.via], who))
                return self._json(dict(tx.status(), result="ok"))
            elif act == "auto_ack":
                if not isinstance(b.get("value"), bool):
                    raise ValueError("value debe ser true o false")
                tx.set_auto_ack(b["value"])
                hub.log("Ack automático %s desde la web (%s)" % ("activado" if b["value"] else "desactivado", who))
                return self._json(dict(tx.status(), result="ok"))
            else:
                raise ValueError("acción desconocida")
            hub.log("Transmisión pedida desde la web (%s): %s" % (who, act))
            self._json(dict(tx.status(), result=r))

        def _direwolf(self, b):
            act = b.get("action")
            if act == "start":
                supervisor.set_chain(True)
            elif act == "stop":
                supervisor.set_chain(False)
            elif act == "restart":
                supervisor.restart()
            elif act == "apply":
                if not cfg.get("direwolf", "base_conf"):
                    raise ValueError("base_conf no configurado")
                opts = dwconf.validate(b.get("options") or {})
                saved = dict(controls.get("dw_opts"))
                saved.update(opts)
                controls.set("dw_opts", saved)
                hub.log("Opciones de Direwolf cambiadas desde la web: %s" % ", ".join(sorted(opts)))
                if supervisor.chain_on:
                    supervisor.restart()
            else:
                raise ValueError("acción desconocida")
            self._json(dw_state())

    return ThreadingHTTPServer((cfg.get("web", "bind"), cfg.int("web", "port")), Handler)
