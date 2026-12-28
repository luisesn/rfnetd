"""Avisos fuera de la web: Telegram y notificaciones del navegador en segundo plano."""
import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

from . import webpush

KINDS = ("msg", "dx", "digi")
TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,60}$")
RETRY = (10, 60, 300, 1800)      # s entre intentos si no hay Internet
PAIR_SECONDS = 900


class NotifyError(ValueError):
    pass


class Permanent(Exception):
    """Fallo que no se arregla reintentando."""


class Telegram:
    API = "https://api.telegram.org"

    def call(self, token, method, http_timeout=15, **params):
        req = urllib.request.Request("%s/bot%s/%s" % (self.API, token, method), json.dumps(params).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                return json.loads(r.read())["result"]
        except urllib.error.HTTPError as e:      # nunca se incluye la URL en el error: lleva el token
            try:
                why = json.loads(e.read()).get("description", "")
            except ValueError:
                why = ""
            if e.code in (401, 404):
                raise Permanent("Telegram no reconoce el token")
            if e.code in (400, 403):
                raise Permanent("Telegram: " + (why or "HTTP %d" % e.code))
            raise OSError("Telegram: " + (why or "HTTP %d" % e.code))
        except (urllib.error.URLError, OSError) as e:
            raise OSError("sin conexión con Telegram (%s)" % type(getattr(e, "reason", e)).__name__)


class Notifier:
    def __init__(self, path, hub, contact="mailto:admin@example.com"):
        self.path, self.hub, self.contact = path, hub, contact
        self.lock = threading.Lock()
        self.tg = Telegram()
        self.data = {"kinds": {k: True for k in KINDS}, "telegram": {}, "vapid": None, "subs": [], "alerts": [], "mute": 0}
        try:
            with open(path) as f:
                saved = json.load(f)
            saved["kinds"] = dict(self.data["kinds"], **saved.get("kinds", {}))
            self.data.update(saved)
        except (OSError, ValueError):
            pass
        self.pairing = None          # {"code", "until", "error"}
        self.last_error = {}         # canal -> texto
        self.stop_evt = threading.Event()
        self.bot = self.alerts = None        # los pone __main__
        self.wake = threading.Event()        # hay token o código nuevos: no esperar
        self.q = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="notify").start()

    def _save(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)

    # --- envío ---
    def notify(self, kind, title, text, tab="map", tag=None):
        if self.data["kinds"].get(kind):
            self._enqueue({"title": title, "text": text, "tab": tab, "tag": tag or kind})

    def alert(self, title, text, tab, tag):
        """Alerta creada a propósito por el usuario: no depende de los tipos de aviso marcados."""
        self._enqueue({"title": title, "text": text, "tab": tab, "tag": tag})

    def muted(self):
        """Hasta cuándo están en pausa los avisos de Telegram, o 0."""
        return self.data["mute"] if self.data["mute"] > time.time() else 0

    def mute(self, until):
        with self.lock:
            self.data["mute"] = until
            self._save()

    def _enqueue(self, msg, only=None):
        now = time.time()
        with self.lock:
            tg, subs = self.data["telegram"].get("chat"), [s["endpoint"] for s in self.data["subs"]]
        if tg and only in (None, "telegram") and (only or msg["tag"] == "test" or not self.muted()):
            self.q.put((now, 0, "telegram", None, msg))
        for ep in subs:
            if only in (None, ep):
                self.q.put((now, 0, "push", ep, msg))

    def _worker(self):
        pend = []
        while not self.stop_evt.is_set():
            try:
                pend.append(self.q.get(timeout=1 if pend else 30))
            except queue.Empty:
                pass
            for item in [p for p in pend if p[0] <= time.time()]:
                pend.remove(item)
                _, tries, channel, ep, msg = item
                try:
                    self._deliver(channel, ep, msg)
                    self.last_error.pop(ep or channel, None)
                except Exception as e:  # noqa: BLE001 - un aviso fallido no debe parar los demás
                    self.last_error[ep or channel] = str(e)
                    if not isinstance(e, Permanent) and tries < len(RETRY):
                        pend.append((time.time() + RETRY[tries], tries + 1, channel, ep, msg))
                    else:
                        self.hub.log("Aviso por %s no entregado: %s" % ("Telegram" if channel == "telegram" else "el navegador", e), "warn")

    def _deliver(self, channel, ep, msg):
        with self.lock:
            tg = dict(self.data["telegram"])
            sub = next((s for s in self.data["subs"] if s["endpoint"] == ep), None)
        if channel == "telegram":
            if tg.get("chat"):
                self.tg.call(tg["token"], "sendMessage", chat_id=tg["chat"], text=("%s\n%s" % (msg["title"], msg["text"])).strip())
        elif sub:
            try:
                webpush.send(sub, msg, self._vapid(), self.contact)
            except webpush.Gone:
                self.unsubscribe(ep)

    # --- navegador ---
    def _vapid(self):
        if not webpush.AVAILABLE:
            raise NotifyError("falta el paquete python3-cryptography")
        with self.lock:
            if not self.data["vapid"]:
                self.data["vapid"] = webpush.key_to_pem(webpush.new_key())
                self._save()
            return webpush.key_from_pem(self.data["vapid"])

    def subscribe(self, sub, name=""):
        s = dict(webpush.check_subscription(sub), name=re.sub(r"[^\w .()/-]", "", str(name))[:40], added=time.time())
        with self.lock:
            old = next((x for x in self.data["subs"] if x["endpoint"] == s["endpoint"]), None)
            if old:
                s["added"] = old["added"]
                self.data["subs"].remove(old)
            elif len(self.data["subs"]) >= 20:
                raise NotifyError("demasiados dispositivos suscritos: quita alguno")
            self.data["subs"].append(s)
            self._save()
        return not old

    def unsubscribe(self, endpoint):
        with self.lock:
            self.data["subs"] = [s for s in self.data["subs"] if s["endpoint"] != endpoint]
            self._save()

    # --- Telegram ---
    def set_token(self, token):
        """Paso 2 del asistente: comprueba el token de BotFather y espera a que el usuario pulse Iniciar en su bot."""
        token = token.strip()
        if not TOKEN_RE.match(token):
            raise NotifyError("eso no parece un token de BotFather (números, dos puntos y unas 35 letras)")
        try:
            me = self.tg.call(token, "getMe")
        except (Permanent, OSError) as e:
            raise NotifyError(str(e))
        with self.lock:
            self.data["telegram"] = {"token": token, "bot": me["username"]}
            self._save()
        self.pair()

    def pair(self):
        with self.lock:
            tg = dict(self.data["telegram"])
            if not tg.get("token"):
                raise NotifyError("primero hace falta el token del bot")
            p = self.pairing = {"code": secrets.token_hex(6), "until": time.time() + PAIR_SECONDS, "error": None}
        self.wake.set()

    def start(self):
        threading.Thread(target=self._listen, daemon=True, name="telegram-bot").start()

    def _listen(self):
        """Lee lo que llega al bot: el código del asistente y, ya vinculado, las órdenes de esa conversación."""
        offset, current, wait = 0, None, 2
        while not self.stop_evt.is_set():
            with self.lock:
                tg = dict(self.data["telegram"])
            p = self.pairing if self.pairing and time.time() < self.pairing["until"] else None
            if not tg.get("token") or not (p or tg.get("chat")):
                self.wake.wait(5)
                self.wake.clear()
                continue
            token = tg["token"]
            try:
                if token != current:
                    offset, current = 0, token
                    if tg.get("chat"):
                        self._menu(token)
                hold = 0 if p or (self.bot and self.bot.waiting) else 25      # espera larga: responde al momento sin preguntar sin parar
                ups = self.tg.call(token, "getUpdates", http_timeout=hold + 15, offset=offset, timeout=hold, allowed_updates=["message", "callback_query"])
                if p:
                    p["error"] = None
                wait = 2
            except (Permanent, OSError) as e:
                if p:
                    p["error"] = str(e)
                self.last_error["telegram"] = str(e)
                wait = 300 if isinstance(e, Permanent) else min(120, wait * 2)
                self.wake.wait(wait)
                self.wake.clear()
                continue
            self.last_error.pop("telegram", None)
            for u in ups:
                offset = u["update_id"] + 1
                try:
                    self._update(token, u)
                except (Permanent, OSError) as e:
                    self.hub.log("Bot de Telegram: %s" % e, "warn")
                except Exception as e:  # noqa: BLE001 - un mensaje raro no debe parar el bot
                    self.hub.log("Bot de Telegram: %s: %s" % (type(e).__name__, e), "error")
            if self.bot and self.bot.waiting:
                try:
                    for text in self.bot.results():
                        self._enqueue({"title": text, "text": "", "tab": "msgs", "tag": "tx"}, "telegram")
                except Exception as e:  # noqa: BLE001
                    self.hub.log("Bot de Telegram: %s: %s" % (type(e).__name__, e), "error")
            if not hold:
                self.stop_evt.wait(2)

    def _menu(self, token):
        if self.bot:
            from .bot import COMMANDS
            self.tg.call(token, "setMyCommands", commands=[{"command": c, "description": d[:200]} for c, d in COMMANDS])

    def _update(self, token, u):
        cb = u.get("callback_query")
        m = (cb or {}).get("message") or u.get("message") or {}
        chat, text, p = m.get("chat") or {}, (m.get("text") or "").strip(), self.pairing
        if not cb and p and time.time() < p["until"] and text == "/start " + p["code"] and chat.get("type", "private") == "private":
            with self.lock:      # el código evita que se vincule otra persona
                self.data["telegram"].update(chat=chat["id"], name=chat.get("first_name") or "")
                self._save()
                self.pairing = None
            self.hub.log("Telegram vinculado: los avisos llegarán por @%s" % self.data["telegram"]["bot"])
            self._enqueue({"title": "✅ Conectado", "text": "Aquí recibirás los avisos de tu estación. Escribe /ayuda para ver las órdenes.", "tab": "notify", "tag": "test"}, "telegram")
            self._menu(token)
            return
        with self.lock:
            mine = self.data["telegram"].get("token") == token and chat.get("id") is not None and chat.get("id") == self.data["telegram"].get("chat")
        if not mine or not self.bot:      # cualquiera puede escribir al bot: solo se atiende a la conversación vinculada
            return
        if cb:
            self.tg.call(token, "answerCallbackQuery", callback_query_id=cb["id"])
            self.tg.call(token, "editMessageText", chat_id=chat["id"], message_id=m["message_id"], text=self.bot.callback(cb.get("data"))[:4000])
        elif time.time() - m.get("date", time.time()) < 600:      # órdenes atrasadas (servicio parado): se descartan
            out, buttons = self.bot.handle(text, (m.get("reply_to_message") or {}).get("text", ""))
            extra = {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}} if buttons else {}
            self.tg.call(token, "sendMessage", chat_id=chat["id"], text=out[:4000], disable_web_page_preview=True, **extra)

    def forget_telegram(self):
        with self.lock:
            self.data["telegram"], self.pairing = {}, None
            self._save()
        self.last_error.pop("telegram", None)

    # --- web ---
    def status(self):
        key = b""
        if webpush.AVAILABLE:
            key = webpush.raw_public(self._vapid())
        with self.lock:
            tg, p = self.data["telegram"], self.pairing
            waiting = bool(p and time.time() < p["until"])
            return {"kinds": dict(self.data["kinds"]), "alerts": list(self.data["alerts"]), "muted": self.muted(), "push": webpush.AVAILABLE, "key": webpush.b64(key) if key else None,
                    "subs": [{"id": s["endpoint"][-24:], "name": s["name"], "added": s["added"], "error": self.last_error.get(s["endpoint"])}
                             for s in self.data["subs"]],
                    "telegram": {"bot": tg.get("bot"), "linked": bool(tg.get("chat")), "name": tg.get("name"),
                                 "code": p["code"] if waiting else None, "error": self.last_error.get("telegram") or (p["error"] if p else None)}}

    def command(self, b):
        act = b.get("action")
        if act == "kinds":
            for k, v in dict(b["kinds"]).items():
                if k not in KINDS or not isinstance(v, bool):
                    raise ValueError("aviso desconocido")
                self.data["kinds"][k] = v
            with self.lock:
                self._save()
        elif act == "subscribe":
            if self.subscribe(b.get("sub") or {}, b.get("name", "")):
                self._enqueue({"title": "Avisos activados", "text": "Este dispositivo recibirá los avisos de tu estación.", "tab": "notify", "tag": "test"},
                              b["sub"]["endpoint"])
        elif act == "unsubscribe":
            for s in list(self.data["subs"]):
                if b.get("endpoint") == s["endpoint"] or b.get("id") == s["endpoint"][-24:]:
                    self.unsubscribe(s["endpoint"])
        elif act == "token":
            self.set_token(str(b.get("token", "")))
        elif act == "pair":
            self.pair()
        elif act == "forget":
            self.forget_telegram()
        elif act == "alert_add":
            self.alerts.add(str(b.get("call", "")), list(b.get("what") or []))
        elif act == "alert_del":
            self.alerts.remove(str(b.get("call", "")))
        elif act == "unmute":
            self.mute(0)
        elif act == "test":
            self._enqueue({"title": "Prueba", "text": "Si lees esto, los avisos funcionan.", "tab": "notify", "tag": "test"})
        else:
            raise ValueError("acción desconocida")
        return self.status()

    def shutdown(self):
        self.stop_evt.set()
        self.wake.set()
