"""Invitados (por Telegram o por la web): consultan sin tocar nada, solo ven los mensajes de su indicativo y solo pueden
enviarse mensajes a sí mismos.

Los límites de envío son por indicativo, sumando los dos accesos."""
import hashlib
import hmac
import re
import secrets
import threading
import time

from .bot import CALL, CALL_RE, CONFIRM, PHONE, ago, matches, plain
from .stats import distance_km

INVITE = 86400           # s que vale una invitación
ORDERS = 15              # órdenes por minuto; de ahí en adelante no se contesta

COMMANDS = (
    ("mensajes", "tus últimos mensajes"),
    ("enviar", "enviarte un mensaje: /enviar hola, o /enviar EA1ABC-7 hola"),
    ("donde", "última posición: la tuya, o /donde EA1ABC"),
    ("oidas", "últimas estaciones oídas por radio"),
    ("lejanas", "las más lejanas por radio: /lejanas [días]"),
    ("estado", "cómo te oye esta estación"),
    ("avisos", "avisarte aquí de los mensajes para ti: /avisos si, /avisos no"),
    ("salir", "darte de baja"),
    ("ayuda", "lista de órdenes"),
)


class Limit(Exception):
    """Envío no permitido ahora; el texto es para el invitado."""


def _hash(salt, password):
    # La contraseña la genera el servicio (95 bits al azar): no hace falta un hash lento, que además se repetiría en cada petición
    return hashlib.sha256((salt + password).encode()).hexdigest()


class Guests:
    def __init__(self, cfg, hub, notifier, bot):
        self.hub, self.notifier, self.bot = hub, notifier, bot
        self.hour, self.day = cfg.int("guests", "per_hour"), cfg.int("guests", "per_day")
        self.gap, self.total = cfg.int("guests", "min_interval"), cfg.int("guests", "total_per_hour")
        self.lock = threading.Lock()
        self.confirm = {}        # id -> (conversación, destino, texto, instante)
        self.orders = {}         # conversación -> instantes de sus últimas órdenes
        self.invites = {}        # código -> (indicativo, caducidad)

    # --- altas y bajas (solo el dueño) ---
    def rows(self):
        return self.notifier.data.setdefault("guests", [])

    def by_chat(self, chat):
        return next((g for g in self.rows() if g["chat"] is not None and g["chat"] == chat), None)

    def _save(self):
        with self.notifier.lock:
            self.notifier._save()

    def _check(self, call):
        call = call.strip().upper()
        if not re.fullmatch(CALL, call):
            raise ValueError("indicativo no válido: %s" % call[:12])
        if call.split("-")[0] == self.bot.me.split("-")[0]:
            raise ValueError("ese indicativo es el de esta estación")
        if len(self.rows()) >= 30:
            raise ValueError("demasiados invitados: quita alguno")
        return call

    def add_web(self, call):
        """Crea (o renueva) el acceso web de un indicativo -> usuario y contraseña, que no se guarda y solo se ve esta vez."""
        call = self._check(call)
        password = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(5)) for _ in range(4))[:23]
        salt = secrets.token_hex(8)
        with self.notifier.lock:
            old = next((g for g in self.rows() if g.get("pw") and g["call"] == call), None)
            self.notifier.data["guests"] = [g for g in self.rows() if g is not old] + [
                {"id": "w" + secrets.token_hex(6), "chat": None, "call": call, "name": "web", "added": time.time(),
                 "sent": old["sent"] if old else [], "news": False, "salt": salt, "pw": _hash(salt, password)}]
            self.notifier._save()
        self.hub.log("Acceso web de invitado %s para %s" % ("renovado" if old else "creado", call))
        return {"user": call, "password": password}

    def login(self, user, password):
        user, found = user.strip().upper(), None
        for g in list(self.rows()):
            if g.get("pw") and g["call"] == user and hmac.compare_digest(_hash(g["salt"], password), g["pw"]):
                found = g
        return found

    def invite(self, call):
        call = self._check(call)
        name = self.notifier.data["telegram"].get("bot")
        if not name:
            raise ValueError("primero hay que conectar el bot de Telegram")
        now = time.time()
        self.invites = {k: v for k, v in self.invites.items() if v[1] > now and v[0] != call}
        code = "g" + secrets.token_hex(12)
        self.invites[code] = (call, now + INVITE)
        return "https://t.me/%s?start=%s" % (name, code)

    def join(self, code, chat):
        """Canjea una invitación (de un solo uso) -> texto de bienvenida, o None si no vale."""
        call, until = self.invites.pop(code, (None, 0))
        if not call or time.time() > until:
            return None
        who = " ".join(x for x in (chat.get("first_name"), "@" + chat["username"] if chat.get("username") else None) if x)
        with self.notifier.lock:
            self.notifier.data["guests"] = [g for g in self.rows() if g["chat"] != chat["id"]] + [
                {"id": str(chat["id"]), "chat": chat["id"], "call": call, "name": who[:60], "added": time.time(), "sent": [], "news": False}]
            self.notifier._save()
        self.hub.log("Invitado nuevo en Telegram: %s como %s" % (who, call))
        self.notifier.alert("👤 Invitación aceptada", "%s ya puede consultar los datos de %s. Si no es quien esperabas: /usuarios" % (who, call), "notify", "guest")
        return "Hola. Estás dado de alta como %s en la estación %s.\n\n%s" % (call, self.bot.me, self.help())

    def remove(self, id_):
        g = next((g for g in self.rows() if g["id"] == str(id_)), None)
        if g:
            with self.notifier.lock:
                self.notifier.data["guests"] = [x for x in self.rows() if x is not g]
                self.notifier._save()
            self.confirm = {k: v for k, v in self.confirm.items() if v[0] != g["chat"]}
        return g

    def status(self):
        now = time.time()
        return {"limits": {"hour": self.hour, "day": self.day}, "rows": [
            {"id": g["id"], "call": g["call"], "name": g["name"], "web": bool(g.get("pw")), "added": g["added"], "today": len([t for t in g["sent"] if t > now - 86400])} for g in self.rows()],
            "invites": [{"call": c, "until": u, "url": "https://t.me/%s?start=%s" % (self.notifier.data["telegram"].get("bot"), k)}
                        for k, (c, u) in self.invites.items() if u > now]}

    # --- lo que puede hacer un invitado ---
    def help(self):
        return "\n".join("/%s — %s" % c for c in COMMANDS) + "\n\nPuedes enviarte hasta %d mensajes por hora y %d al día. Salen al aire con el indicativo %s." % (
            self.hour, self.day, self.bot.me)

    def flood(self, chat):
        now = time.time()
        q = self.orders[chat] = [t for t in self.orders.get(chat, []) if t > now - 60]
        q.append(now)
        del q[:-ORDERS * 2]
        return len(q) > ORDERS

    def _sent(self, g):
        """Envíos de las últimas 24 h de ese indicativo, por cualquiera de sus accesos."""
        base, since = g["call"].split("-")[0], time.time() - 86400
        return sorted(t for x in self.rows() if x["call"].split("-")[0] == base for t in x["sent"] if t > since)

    def _limit(self, g):
        """Motivo por el que ahora no puede enviar, o None."""
        now, sent = time.time(), self._sent(g)
        last_hour = [t for t in sent if t > now - 3600]
        if sent and now - sent[-1] < self.gap:
            return "espera %d s entre mensajes" % max(1, round(self.gap - (now - sent[-1])))
        if len(last_hour) >= self.hour:
            return "has llegado al límite de %d mensajes por hora; podrás enviar otro en %s" % (self.hour, ago(last_hour[-self.hour] + 3600 - now))
        if len(sent) >= self.day:
            return "has llegado al límite de %d mensajes al día" % self.day
        if sum(1 for x in self.rows() for t in x["sent"] if t > now - 3600) >= self.total:
            return "los invitados ya han usado todos los envíos de esta hora; prueba más tarde"
        return self.bot.tx.blocked()

    def send(self, g, to, text):
        """Comprueba permisos y límites y envía -> lo que devuelve el transmisor. Lanza Limit o TxError."""
        if not matches(g["call"], to):
            raise Limit("solo puedes enviarte mensajes a ti mismo (%s)" % g["call"])
        now = time.time()
        with self.lock:              # se apunta antes de enviar: dos peticiones a la vez no se saltan el límite
            why = self._limit(g)
            if why:
                raise Limit(why)
            g["sent"] = [t for t in g["sent"] if t > now - 86400] + [now]
        try:
            r = self.bot.tx.send_message(to, text)
        except Exception:
            g["sent"].remove(now)
            raise
        self._save()
        self.hub.log("Transmisión pedida por el invitado %s (%s): mensaje a %s" % (g["call"], g["name"], to))
        return r

    def _target(self, g):
        """A qué SSID enviar si no lo dice: el último que se haya oído."""
        if "-" in g["call"]:
            return g["call"]
        mine = [s for s in self.bot.store.snapshot() if matches(g["call"], s["call"]) and s.get("type") not in ("object", "item")]
        return max(mine, key=lambda s: s["last_heard"])["call"] if mine else g["call"]

    def handle(self, g, text):
        """-> (respuesta, botones o None)"""
        name, _, arg = text[1:].partition(" ") if text.startswith("/") else ("", "", text)
        name, arg = plain(name.split("@")[0]), arg.strip()
        try:
            if name == "mensajes":
                n = re.search(r"\d+", arg)
                return self.bot.cmd_mensajes("%s %s" % (g["call"], n[0] if n else 10)), None
            if name == "donde":
                return self.bot.cmd_donde(arg or g["call"]), None
            if name == "oidas":
                return self.bot.cmd_oidas(arg), None
            if name == "lejanas":
                return self.bot.cmd_lejanas(arg), None
            if name == "estado":
                return self._state(g), None
            if name == "enviar":
                return self._send(g, arg)
            if name == "avisos":
                if re.search(r"\b(si|no)\b", plain(arg)):
                    g["news"] = "si" in plain(arg).split()
                    self._save()
                return ("🔔 Te avisaré aquí de los mensajes para %s. /avisos no para quitarlo." if g["news"] else
                        "🔕 Avisos desactivados. /avisos si para recibir aquí los mensajes para %s.") % g["call"], None
            if name == "salir":
                self.remove(g["id"])
                self.hub.log("Invitado de Telegram dado de baja: %s (%s)" % (g["name"], g["call"]))
                return "Hecho: ya no tienes acceso. Para volver necesitarás otra invitación.", None
            return self.help(), None
        except Exception as e:  # noqa: BLE001 - se le cuenta al invitado sin parar el bot
            if type(e).__name__ != "TxError":
                self.hub.log("Bot de Telegram (invitado %s): %s: %s" % (g["call"], type(e).__name__, e), "error")
                return "✗ No se ha podido hacer.", None
            return "✗ %s" % e, None

    def _send(self, g, arg):
        from .tx import clean_text
        first, _, rest = arg.partition(" ")
        to = self._target(g)
        if CALL_RE.fullmatch(first):
            to, arg = first.upper(), rest.strip()
            if not matches(g["call"], to):
                return "✗ Solo puedes enviarte mensajes a ti mismo (%s)." % g["call"], None
        if not arg:
            return "Escribe el texto, por ejemplo /enviar hola.", None
        text = clean_text(arg.translate(PHONE))
        why = self._limit(g)
        if why:
            return "✗ " + why, None
        now = time.time()
        self.confirm = {k: v for k, v in self.confirm.items() if now - v[3] < CONFIRM and v[0] != g["chat"]}      # una por persona
        key = secrets.token_hex(6)
        self.confirm[key] = (g["chat"], to, text, now)
        return "¿Lo envío?\n\nPara %s: %s" % (to, text), [[("📤 Enviar", "tx:" + key), ("Cancelar", "no:" + key)]]

    def callback(self, g, data):
        kind, _, key = (data or "").partition(":")
        c = self.confirm.get(key)
        if not c or c[0] != g["chat"] or time.time() - c[3] > CONFIRM:
            return "Ese botón ha caducado."
        del self.confirm[key]
        if kind != "tx":
            return "Envío cancelado."
        _, to, text, _ = c
        try:
            r = self.send(g, to, text)
        except Exception as e:  # noqa: BLE001 - se le cuenta al invitado
            return "✗ No se ha enviado: %s" % e
        if r.get("id") and r.get("msgno"):
            self.bot.waiting[r["id"]] = (time.time() + 900, g["chat"])
        return "📤 Enviado a %s: %s" % (to, text)

    def heard(self, g):
        """Cómo oye esta estación a cada SSID del invitado."""
        b, now, out = self.bot, time.time(), []
        for s in sorted((s for s in b.store.snapshot() if matches(g["call"], s["call"]) and s.get("type") not in ("object", "item")), key=lambda s: -s["last_heard"])[:15]:
            lv = b.history.hourly(int(now // 3600) - 24, "level", s["call"])
            out.append({"call": s["call"], "last": s["last_heard"],
                        "how": "solo por Internet" if not s.get("rf_last") else "por el IGate " + s["gateway"] if s.get("gateway")
                        else "vía " + " → ".join(s["route"][1:]) if len(s["route"]) > 1 else "directa",
                        "km": round(distance_km(b.lat, b.lon, s["lat"], s["lon"])) if "lat" in s and (b.lat or b.lon) else None,
                        "level": round(sum(r["total"] for r in lv) / sum(r["n"] for r in lv)) if lv else None})
        return out

    def _state(self, g):
        out = ["· %s: hace %s, %s%s%s" % (h["call"], ago(time.time() - h["last"]), h["how"], ", a %d km" % h["km"] if h["km"] is not None else "",
                                            "; nivel de audio %d" % h["level"] if h["level"] is not None else "") for h in self.heard(g)[:8]]
        return ("Así te oye %s:\n%s" % (self.bot.me, "\n".join(out)) if out else "%s no te ha oído en los últimos días." % self.bot.me) + \
            "\n\nEnvíos hoy: %d de %d." % (len(self._sent(g)), self.day)

    # --- web: sus mensajes y el envío se filtran siempre por su indicativo ---
    @staticmethod
    def own(g):
        """Filtro de sus mensajes para History."""
        return {"peer": g["call"]} if "-" in g["call"] else {"base": g["call"]}

    def web(self, g):
        heard = self.heard(g)
        return {"now": time.time(), "call": g["call"], "station": self.bot.me, "heard": heard,
                "targets": [g["call"]] if "-" in g["call"] else list(dict.fromkeys([self._target(g)] + [h["call"] for h in heard] + [g["call"]])),
                "limits": {"hour": self.hour, "day": self.day, "today": len(self._sent(g)), "blocked": self._limit(g)}}

    def tx_status(self, g):
        st = self.bot.tx.status()
        return {"enabled": st["enabled"], "control": True, "blocked": self._limit(g), "me": st["me"], "path": st["path"], "tocall": st["tocall"], "via": st["via"],
                "pending": [], "sent_last_hour": len([t for t in self._sent(g) if t > time.time() - 3600]), "max_per_hour": self.hour,
                "auto_ack": False, "aprsis_blocked": None, "max_text": st["max_text"]}

    def on_message(self, pkt):
        """Mensaje nuevo dirigido a un invitado que ha pedido avisos."""
        for g in list(self.rows()):
            if g.get("news") and g["chat"] and matches(g["call"], pkt["to"].upper()):
                self.notifier.to_chat(g["chat"], "✉️ %s → %s\n%s" % (pkt["src"], pkt["to"], pkt["text"]))
