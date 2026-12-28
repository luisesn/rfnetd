"""Órdenes por Telegram: alertas por indicativo, últimos mensajes, estado… Solo atiende a la conversación vinculada."""
import json
import re
import secrets
import time
import unicodedata

from .aprs import path_info
from .stats import bearing, distance_km

CALL = r"[A-Za-z0-9]{1,3}\d[A-Za-z]{1,4}(?:-\d{1,2})?"
CALL_RE = re.compile(r"(?<![A-Za-z0-9])(%s)(?![A-Za-z0-9-])" % CALL)
FROM_RE = re.compile(r"Mensaje de (%s)\b" % CALL)
AWAY = 3600             # s sin oír una estación para volver a avisar de que se oye
CONFIRM = 600           # s para confirmar un envío
WHAT = {"msg": "mensajes que envíe", "rf": "cuando se oiga por radio"}

COMMANDS = (
    ("mensajes", "últimos mensajes: /mensajes, /mensajes EA1ABC, /mensajes todos"),
    ("alerta", "avisar de un indicativo: /alerta EA1ABC [mensajes|oida|todo]"),
    ("alertas", "ver y quitar alertas"),
    ("enviar", "enviar un mensaje: /enviar EA1ABC-7 hola"),
    ("donde", "última posición: /donde EA1ABC"),
    ("oidas", "últimas estaciones oídas por radio"),
    ("lejanas", "las más lejanas por radio: /lejanas [días]"),
    ("estado", "estado de la estación"),
    ("invitar", "dar acceso a otra estación solo a lo suyo: /invitar EA1ABC"),
    ("usuarios", "ver y quitar invitados"),
    ("silencio", "pausar los avisos: /silencio 2h, /silencio no"),
    ("ayuda", "lista de órdenes"),
)


# lo que escribe el teclado del móvil y APRS no admite
PHONE = str.maketrans({"¿": "", "¡": "", "“": '"', "”": '"', "«": '"', "»": '"', "‘": "'", "’": "'", "…": "...", "–": "-", "—": "-"})


def plain(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def ago(secs):
    secs = max(0, secs)
    return "%d s" % secs if secs < 90 else "%d min" % (secs // 60) if secs < 5400 else "%d h" % round(secs / 3600) if secs < 172800 else "%d días" % (secs // 86400)


def when(ts):
    t = time.localtime(ts)
    return time.strftime("%H:%M" if t[:3] == time.localtime()[:3] else "%d/%m %H:%M", t)


def matches(alert, call):
    """Sin SSID vale para todos los del indicativo; con SSID, solo para ese."""
    return call == alert if "-" in alert else call.split("-")[0] == alert


class Alerts:
    """Avisos de estaciones concretas; se guardan junto al resto de ajustes de avisos."""

    def __init__(self, notifier, store):
        self.notifier, self.store = notifier, store
        self.seen = {}

    def list(self):
        return list(self.notifier.data.get("alerts") or [])

    def add(self, call, what):
        call = call.strip().upper()
        if not re.fullmatch(CALL, call):
            raise ValueError("indicativo no válido: %s" % call[:12])
        what = [w for w in WHAT if w in what]
        if not what:
            raise ValueError("elige mensajes, oida o todo")
        rows = [a for a in self.list() if a["call"] != call]
        if len(rows) >= 50:
            raise ValueError("demasiadas alertas: quita alguna")
        self._store(rows + [{"call": call, "what": what}])

    def remove(self, call):
        rows = self.list()
        left = [a for a in rows if a["call"] != call.strip().upper()]
        self._store(left)
        return len(left) < len(rows)

    def _store(self, rows):
        with self.notifier.lock:
            self.notifier.data["alerts"] = sorted(rows, key=lambda a: a["call"])
            self.notifier._save()

    def _find(self, call, what):
        return next((a for a in self.list() if what in a["what"] and matches(a["call"], call)), None)

    def on_heard(self, pkt, ts):
        """Antes de actualizar el almacén, para saber cuándo se oyó por última vez."""
        call = pkt["src"]
        if pkt["dir"] != "rx" or pkt.get("gateway") or not self._find(call, "rf"):
            return
        st = self.store.get(call) or {}
        last = self.seen.get(call) or st.get("rf_last") or 0
        self.seen[call] = ts
        if ts - last >= AWAY:
            via = " → ".join(pkt["digis"])
            self.notifier.alert("📻 Se oye a " + call, ("vía " + via if via else "directa, sin digipeaters") +
                                (". No se oía desde hace %s." % ago(ts - last) if last else "."), "map", "rf-" + call)

    def on_message(self, pkt):
        if self._find(pkt["src"], "msg"):
            self.notifier.alert("🔔 Mensaje de " + pkt["src"], "Para %s: %s" % (pkt["to"], pkt["text"]), "msgs", "al-%s-%d" % (pkt["src"], time.time()))


class Bot:
    def __init__(self, cfg, hub, history, store, stats, tx, notifier, alerts, watch=None, sup=None, radio=None):
        self.hub, self.history, self.store, self.stats, self.tx = hub, history, store, stats, tx
        self.notifier, self.alerts, self.watch, self.sup, self.radio = notifier, alerts, watch, sup, radio
        self.me = cfg.get("station", "callsign").upper()
        self.lat, self.lon = cfg.float("station", "lat"), cfg.float("station", "lon")
        self.guests = None       # lo pone __main__
        self.confirm = {}        # id -> (destino, texto, instante)
        self.waiting = {}        # mensaje enviado desde aquí -> (hasta cuándo se espera su confirmación, conversación o None si es la del dueño)

    # --- entrada ---
    def handle(self, text, reply=""):
        """Texto recibido -> (respuesta, botones o None). reply: el aviso al que se contesta."""
        text = (text or "").strip()
        try:
            if text.startswith("/"):
                name, _, arg = text[1:].partition(" ")
                fn = getattr(self, "cmd_" + plain(name.split("@")[0]).replace("start", "ayuda").replace("help", "ayuda"), None)
                r = fn(arg.strip()) if fn else "No conozco esa orden. Escribe /ayuda."
            else:
                r = self._free(text, reply)
        except (ValueError, KeyError) as e:      # TxError es ValueError o se trata igual
            r = "✗ %s" % e
        except Exception as e:  # noqa: BLE001 - una orden rara no debe parar el bot
            if type(e).__name__ != "TxError":
                self.hub.log("Bot de Telegram: %s: %s" % (type(e).__name__, e), "error")
            r = "✗ %s" % e
        return r if isinstance(r, tuple) else (r, None)

    def _free(self, text, reply):
        m = FROM_RE.search((reply or "").split("\n")[0])
        if m:                       # contestar a un aviso de mensaje = responder a esa estación
            return self.cmd_enviar("%s %s" % (m[1], text))
        low, call = plain(text), CALL_RE.search(text)
        if call and re.search(r"\b(quita|borra|elimina|olvida)", low):
            return self.cmd_quitar(call[1])
        if call and re.search(r"alert|avis", low):
            radio, msg = re.search(r"\b(oig|oye|oir|oid|escuch|radio|aparez|salga)", low), "mensaj" in low
            return self._alert(call[1], ["msg"] * (msg or not radio) + ["rf"] * bool(radio))
        if call and re.search(r"\b(donde|posicion|ubicacion)", low):
            return self.cmd_donde(call[1])
        if "mensaj" in low:
            return self.cmd_mensajes(call[1] if call else "")
        return "No te he entendido. Escribe /ayuda para ver lo que sé hacer."

    def callback(self, data):
        """Pulsación de un botón -> texto que sustituye al mensaje."""
        kind, _, arg = (data or "").partition(":")
        if kind == "del":
            return ("Alerta de %s quitada." if self.alerts.remove(arg) else "%s ya no tenía alerta.") % arg
        if kind == "guest" and self.guests:
            g = self.guests.remove(arg)
            return "%s (%s) ya no tiene acceso." % (g["name"], g["call"]) if g else "Ese invitado ya no estaba."
        if kind == "no":
            self.confirm.pop(arg, None)
            return "Envío cancelado."
        if kind == "tx":
            to, text, ts = self.confirm.pop(arg, (None, None, 0))
            if not to or time.time() - ts > CONFIRM:
                return "Ese envío ha caducado; vuelve a pedirlo."
            try:
                r = self.tx.send_message(to, text)
            except Exception as e:  # noqa: BLE001 - se le cuenta al usuario
                return "✗ No se ha enviado a %s: %s" % (to, e)
            self.hub.log("Transmisión pedida desde Telegram: mensaje a %s" % to)
            if r.get("id") and r.get("msgno"):
                self.waiting[r["id"]] = (time.time() + 900, None)
            return "📤 Enviado a %s por %s: %s" % (to, self.tx.VIA_NAMES[self.tx.via], text)
        return "Ese botón ya no sirve."

    def results(self):
        """Novedades de lo enviado desde aquí (confirmado, rechazado o sin respuesta) -> [(conversación, texto)]"""
        out = []
        for m in self.history.messages_by_ids(list(self.waiting)) if self.waiting else []:
            t = {"acked": "✅ %s ha confirmado: %s", "rejected": "🚫 %s ha rechazado: %s", "failed": "⌛ %s no ha confirmado: %s"}.get(m["status"])
            if t or time.time() > self.waiting[m["id"]][0]:
                chat = self.waiting.pop(m["id"])[1]
                if t:
                    out.append((chat, t % (m["dest"], m["text"])))
        return out

    # --- órdenes ---
    def cmd_ayuda(self, arg):
        return "Esto es lo que sé hacer:\n\n" + "\n".join("/%s — %s" % c for c in COMMANDS) + \
            "\n\nTambién entiendo frases como «avísame si llegan mensajes de EA1ABC», y puedes contestar a un aviso de mensaje para responder a esa estación."

    def cmd_alerta(self, arg):
        w = arg.split()
        if not w:
            return "Dime el indicativo, por ejemplo /alerta EA1ABC.\n· mensajes: cuando envíe un mensaje (lo normal)\n· oida: cuando se oiga por radio tras una hora sin hacerlo\n· todo: ambas cosas"
        call = CALL_RE.fullmatch(w[0])
        if not call:
            return self._free("avisa " + arg, "")
        opt = plain(" ".join(w[1:]))
        return self._alert(w[0], ["msg", "rf"] if "todo" in opt else ["rf"] if re.search(r"oid|oye|radio", opt) else ["msg"])

    def _alert(self, call, what):
        call = call.upper()
        self.alerts.add(call, what)
        return "🔔 Te avisaré de %s: %s%s.\n/alertas para verlas o quitarlas." % (
            call, " y ".join(WHAT[w] for w in what), "" if "-" in call else " (con cualquier SSID)")

    def cmd_alertas(self, arg):
        rows = self.alerts.list()
        if not rows:
            return "No tienes alertas. Crea una con /alerta EA1ABC."
        return ("Tus alertas:\n" + "\n".join("· %s: %s" % (a["call"], " y ".join(WHAT[w] for w in a["what"])) for a in rows),
                [[("Quitar " + a["call"], "del:" + a["call"])] for a in rows[:20]])

    def cmd_quitar(self, arg):
        if not arg:
            return self.cmd_alertas("")
        call = arg.split()[0].upper()
        return ("Alerta de %s quitada." if self.alerts.remove(call) else "%s no tenía alerta.") % call

    def cmd_mensajes(self, arg):
        w = arg.split()
        n = min(30, max(1, int(next((x for x in w if x.isdigit()), 10))))
        call = next((x.upper() for x in w if CALL_RE.fullmatch(x)), None)
        every = "todos" in plain(arg)
        if call and "-" in call:
            q, title = {"peer": call}, "de y para " + call
        elif call:
            q, title = {"base": call}, "de y para %s (cualquier SSID)" % call
        elif every:
            q, title = {}, "de todas las estaciones"
        else:
            q, title = {"peer": self.me}, "de esta estación"
        rows = self.history.messages(limit=n, noack=True, **q)
        if not rows:
            return "No hay mensajes %s." % title
        mark = {"acked": " ✓", "failed": " ✗ sin confirmar", "rejected": " ✗ rechazado", "pending": " … esperando"}
        return "Últimos mensajes %s:\n\n" % title + "\n".join(
            "%s  %s → %s\n%s%s" % (when(m["ts"]), m["src"], m["dest"], m["text"], mark.get(m["status"], "")) for m in rows)

    def cmd_enviar(self, arg):
        to, _, text = arg.partition(" ")
        if not CALL_RE.fullmatch(to) or not text.strip():
            return "Escribe el indicativo y el texto, por ejemplo /enviar EA1ABC-7 hola."
        from .tx import clean_text
        to, text = to.upper(), clean_text(text.translate(PHONE))
        why = self.tx.blocked()
        if why:
            return "✗ Ahora no se puede transmitir: " + why
        for k in [k for k, v in self.confirm.items() if time.time() - v[2] > CONFIRM]:
            del self.confirm[k]
        key = secrets.token_hex(6)
        self.confirm[key] = (to, text, time.time())
        return ("¿Lo envío por %s como %s?\n\nPara %s: %s" % (self.tx.VIA_NAMES[self.tx.via], self.me, to, text),
                [[("📤 Enviar", "tx:" + key), ("Cancelar", "no:" + key)]])

    def cmd_invitar(self, arg):
        if not arg:
            return "Dime el indicativo, por ejemplo /invitar EA1ABC (todos sus SSID) o /invitar EA1ABC-7."
        call = arg.split()[0].upper()
        url = self.guests.invite(call)
        return "👤 Envía este enlace a %s:\n%s\n\nVale 24 horas y para una sola persona. Quien lo abra podrá consultar todo menos la configuración, y enviar mensajes solo a %s: hasta %d por hora, que salen con tu indicativo %s." % (
            call, url, call, self.guests.hour, self.me)

    def cmd_usuarios(self, arg):
        rows = self.guests.status()["rows"]
        if not rows:
            return "No hay invitados. Añade uno con /invitar EA1ABC."
        return ("Invitados:\n" + "\n".join("· %s: %s, %d envíos en 24 h" % (g["call"], g["name"], g["today"]) for g in rows),
                [[("Quitar %s (%s)" % (g["call"], g["name"][:20]), "guest:" + g["id"])] for g in rows])

    def _where(self, lat, lon):
        if not (self.lat or self.lon):
            return "%.4f, %.4f" % (lat, lon)
        names = ("N", "NE", "E", "SE", "S", "SO", "O", "NO")
        return "a %d km al %s" % (round(distance_km(self.lat, self.lon, lat, lon)), names[round(bearing(self.lat, self.lon, lat, lon) / 45) % 8])

    def cmd_donde(self, arg):
        m = CALL_RE.search(arg)
        if not m:
            return "Dime el indicativo, por ejemplo /donde EA1ABC."
        call = m[1].upper()
        rows = self.history.last_seen(call)
        if not rows:
            return "No tengo ninguna posición de %s." % call
        out = []
        for r in rows[:5]:
            note = re.sub(r"<0x[0-9a-f]{2}>", "", r["comment"] or "").strip()
            digis = path_info(",".join(["-"] + json.loads(r["path"] or "[]")))[2]
            how = "por Internet" if r["dir"] == "ig" else "por el IGate " + r["gateway"] if r["gateway"] else "vía " + " → ".join(digis) if digis else "directa"
            out.append("📍 %s %s, hace %s, %s%s\nhttps://www.openstreetmap.org/?mlat=%.5f&mlon=%.5f#map=13/%.5f/%.5f" % (
                r["key"], self._where(r["lat"], r["lon"]), ago(time.time() - r["ts"]), how,
                "\n«%s»" % note if note else "", r["lat"], r["lon"], r["lat"], r["lon"]))
        return "\n\n".join(out)

    def cmd_oidas(self, arg):
        rows = sorted((s for s in self.store.snapshot() if s.get("rf_last") and s.get("dir") == "rx" and not s.get("gateway") and s["call"] != self.me
                       and s.get("type") not in ("object", "item")),
                      key=lambda s: -s["rf_last"])[:15]
        if not rows:
            return "No se ha oído ninguna estación por radio en los últimos días."
        return "Últimas oídas por radio:\n" + "\n".join("· %s hace %s%s, %s" % (
            s["call"], ago(time.time() - s["rf_last"]), ", " + self._where(s["lat"], s["lon"]) if "lat" in s else "",
            "vía " + " → ".join(s["route"][1:]) if len(s["route"]) > 1 else "directa") for s in rows)

    def cmd_lejanas(self, arg):
        days = min(30, max(1, int(next(iter(re.findall(r"\d+", arg)), 1))))
        rows = self.stats.farthest(time.time() - days * 86400, limit=10)
        if not rows:
            return "Ninguna estación con posición en ese periodo."
        return "Más lejanas por radio, %s:\n" % ("últimas 24 h" if days == 1 else "últimos %d días" % days) + "\n".join(
            "%d. %s, %d km, %s" % (i, r["key"], round(r["km"]), when(r["ts"])) for i, r in enumerate(rows, 1))

    def cmd_estado(self, arg):
        now, out = time.time(), []
        st = self.sup.status() if self.sup else {}
        out.append("%s Direwolf: %s" % ("🟢" if st.get("state") == "activo" else "🔴", st.get("state", "?")))
        r = self.radio.snapshot() if self.radio else {}
        if r.get("enabled"):
            out.append("📻 Radio: " + ("%s %s" % (r.get("name") or "", "%.3f MHz" % r["freq"] if r.get("freq") else "") if r.get("connected") else "no conectada"))
        ig = self.hub.igate
        out.append("🌐 APRS-IS: %s%s" % (ig["state"] or "sin conexión", " (%s)" % ig["server"] if ig["server"] else ""))
        c = self.hub.counters
        out.append("📥 Desde el arranque: %d por radio, %d de Internet, %d transmitidos%s" % (
            c["aprs_rx"], c["aprs_ig"], c["aprs_tx"], "; última por radio hace %s" % ago(now - c["last_rf_rx"]) if c["last_rf_rx"] else ""))
        why = self.tx.blocked()
        out.append("📤 Transmisión: " + ("✗ " + why if why else "lista, por " + self.tx.VIA_NAMES[self.tx.via]))
        for g in self.watch.status()["digis"] if self.watch else []:
            out.append("%s %s: oído hace %s" % ("🔴" if g["down"] else "🟢", g["call"], ago(now - g["last"]) if g["last"] else "?"))
        mute = self.notifier.muted()
        if mute:
            out.append("🔕 Avisos en pausa hasta las %s" % when(mute))
        return "\n".join(out)

    def cmd_silencio(self, arg):
        low = plain(arg)
        if re.search(r"\b(no|off|fin|quita)", low):
            self.notifier.mute(0)
            return "🔔 Avisos activados de nuevo."
        m = re.search(r"(\d+)\s*(m|h|d)?", low)
        if not m:
            until = self.notifier.muted()
            return ("🔕 En pausa hasta las %s. /silencio no para reactivarlos." % when(until)) if until else "Dime cuánto: /silencio 30m, /silencio 8h o /silencio 1d."
        secs = min(30 * 86400, int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2] or "h"])
        self.notifier.mute(time.time() + secs)
        return "🔕 Sin avisos en Telegram hasta las %s. /silencio no para reactivarlos." % when(time.time() + secs)
