import json
import os
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from rfnetd import notify, webpush
from rfnetd.backup import Backup
from rfnetd.bot import Alerts, Bot
from rfnetd.guests import Guests
from rfnetd.config import Config
from rfnetd.history import History
from rfnetd.pipeline import Hub
from rfnetd.stats import Stats
from rfnetd.store import StationStore
from rfnetd.watch import Watcher, silence_limit

TOKEN = "123456789:" + "A" * 35


def wait(cond, secs=5):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class FakeTelegram:
    def __init__(self):
        self.sent, self.updates, self.fail = [], [], 0

    def call(self, token, method, http_timeout=15, **p):
        if method == "getMe":
            if token != TOKEN:
                raise notify.Permanent("Telegram no reconoce el token")
            return {"username": "mi_bot"}
        if method == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= p.get("offset", 0)]
        if method in ("setMyCommands", "deleteMyCommands", "answerCallbackQuery"):
            return True
        if self.fail:
            self.fail -= 1
            raise OSError("sin conexión con Telegram")
        self.sent.append((p["chat_id"], p["text"]))
        self.last = p


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "notify.json")
        self.hub = mock.Mock()
        self.n = notify.Notifier(self.path, self.hub)
        self.n.tg = self.tg = FakeTelegram()
        self.addCleanup(self.n.shutdown)
        self.n.start()

    def link(self):
        self.n.command({"action": "token", "token": TOKEN})
        code = self.n.status()["telegram"]["code"]
        self.tg.updates = [{"update_id": 5, "message": {"text": "/start intruso", "chat": {"id": 666}}},
                           {"update_id": 6, "message": {"text": "/start " + code, "chat": {"id": 42, "first_name": "Ana"}}}]
        self.assertTrue(wait(lambda: self.tg.sent))

    def test_wizard(self):
        with self.assertRaises(notify.NotifyError):
            self.n.command({"action": "token", "token": "hola"})
        with self.assertRaises(notify.NotifyError):
            self.n.command({"action": "token", "token": "987654321:" + "B" * 35})
        self.link()
        st = self.n.status()
        self.assertEqual((st["telegram"]["linked"], st["telegram"]["name"], self.tg.sent[0][0]), (True, "Ana", 42))    # no el intruso
        self.assertNotIn(TOKEN, json.dumps(st))                    # el token no sale nunca por la web
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertTrue(notify.Notifier(self.path, self.hub).status()["telegram"]["linked"])
        self.assertFalse(self.n.command({"action": "forget"})["telegram"]["linked"])

    def test_kinds_and_retry(self):
        self.link()
        self.n.command({"action": "kinds", "kinds": {"dx": False}})
        self.tg.sent.clear()
        self.tg.fail = 1
        with mock.patch.object(notify, "RETRY", (0.05,)):
            self.n.notify("dx", "no", "desactivado")
            self.n.notify("msg", "Mensaje de EA1AAA", "hola")
            self.assertTrue(wait(lambda: self.tg.sent))
        self.assertEqual(self.tg.sent, [(42, "Mensaje de EA1AAA\nhola")])

    def test_token_not_in_errors(self):
        import urllib.error
        tg = notify.Telegram()
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError(OSError("x"))):
            with self.assertRaises(OSError) as e:
                tg.call(TOKEN, "getMe")
        self.assertNotIn("AAAA", str(e.exception))

    @unittest.skipUnless(webpush.AVAILABLE, "sin python3-cryptography")
    def test_push_subscription_lifecycle(self):
        ua = webpush.new_key()
        sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abcdefghijklmnopqrstuvwxyz0123",
               "keys": {"p256dh": webpush.b64(webpush.raw_public(ua)), "auth": webpush.b64(b"a" * 16)}}
        with mock.patch.object(webpush, "send") as send:
            st = self.n.command({"action": "subscribe", "sub": sub, "name": "Chrome en Android<b>"})
            self.assertEqual(st["subs"][0]["name"], "Chrome en Androidb")
            self.assertTrue(wait(lambda: send.called))
            self.n.command({"action": "subscribe", "sub": sub})            # repetir no duplica ni avisa otra vez
            self.assertEqual((len(self.n.status()["subs"]), send.call_count), (1, 1))
            send.side_effect = webpush.Gone()
            self.n.notify("msg", "t", "x")
            self.assertTrue(wait(lambda: not self.n.status()["subs"]))     # el navegador se dio de baja
        for bad in ("http://fcm.googleapis.com/x", "https://192.168.1.1/x", "https://fcm.googleapis.com.evil.com/x"):
            with self.assertRaises(ValueError):
                self.n.command({"action": "subscribe", "sub": dict(sub, endpoint=bad)})


@unittest.skipUnless(webpush.AVAILABLE, "sin python3-cryptography")
class WebPushTests(unittest.TestCase):
    def test_rfc8291_example(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        key = lambda s: ec.derive_private_key(int.from_bytes(webpush.unb64(s), "big"), ec.SECP256R1())
        ua, server = key("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"), key("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")
        body = webpush.encrypt(b"When I grow up, I want to be a watermelon", webpush.b64(webpush.raw_public(ua)), "BTBZMqHH6r4Tts7J_aSIgg",
                               server, webpush.unb64("DGv6ra1nlYgDCS1FRnbzlw"))
        self.assertEqual(webpush.b64(body), "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8"
                         "wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_vapid_signature(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        key = webpush.key_from_pem(webpush.key_to_pem(webpush.new_key()))
        h = webpush.vapid_header("https://web.push.apple.com/abc", key, "mailto:a@b.c", 1000)
        tok = h.split("t=")[1].split(",")[0]
        head, claims, sig = tok.split(".")
        self.assertEqual(json.loads(webpush.unb64(claims)), {"aud": "https://web.push.apple.com", "exp": 44200, "sub": "mailto:a@b.c"})
        raw = webpush.unb64(sig)
        key.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                                (head + "." + claims).encode(), ec.ECDSA(hashes.SHA256()))


class StationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = Config()
        for sec, key, v in (("logs", "dir", os.path.join(self.tmp, "logs")), ("station", "callsign", "N0CALL-5"), ("data", "dir", self.tmp),
                            ("station", "lat", "40"), ("station", "lon", "-3")):
            self.cfg.cp.set(sec, key, v)
        self.hist = History(os.path.join(self.tmp, "history.db"), me="N0CALL-5")
        self.hub = Hub(self.cfg, StationStore(os.path.join(self.tmp, "s.json")), self.hist)
        self.stats = self.hub.stats = Stats(self.cfg, self.hist)
        self.hub.notifier = self.note = mock.Mock(data={"kinds": {"msg": True}})
        self.w = self.hub.watch = Watcher(self.cfg, self.hub, self.hist, self.stats, self.note)
        self.w.sup = mock.Mock(state="activo")

    def told(self):
        r = [c[0][1] for c in self.note.notify.call_args_list]
        self.note.notify.reset_mock()
        return r


class WatcherTests(StationCase):
    def test_openings_and_records(self):
        t = time.time() - 5000
        self.hub.ingest("direwolf", "[0.3] EA1AAA>APRS,WIDE1-1:!4300.00N/00300.00W>x", ts=t)        # 334 km, antes de empezar a vigilar
        self.w.refresh_records()
        self.assertEqual({k: round(v) for k, v in self.w.best.items()}, {True: 334, False: 334})
        rx = lambda ln, dt: self.hub.ingest("direwolf", ln, ts=t + dt)
        rx("[0.3] EA1AAA>APRS,WIDE1-1:!4300.00N/00300.00W>ya oída hoy", 700)
        rx("[0.3] EA1BBB>APRS,EA1D-3*:!4230.00N/00300.00W>lejos, pero por digi", 701)
        rx("[0.3] EA1CCC>APRS:!4100.00N/00300.00W>cerca", 702)
        rx("[0.3] EA1D-3>APRS:;ED1OBJ   *111111z4230.00N/00300.00Wrobjeto", 703)
        rx("[ig>tx] EA1NET>APRS,TCPIP*:!4230.00N/00300.00W>Internet", 704)
        self.assertEqual(self.told(), [])
        rx("[0.3] EA1EEE>APRS:!4230.00N/00300.00W>apertura", 710)
        rx("[0.3] EA1EEE>APRS:!4231.00N/00300.00W>otra vez", 1500)
        self.assertEqual(self.told(), ["📡 Posible apertura"])
        rx("[0.3] EA1FFF>APRS:!4400.00N/00300.00W>récord", 1600)
        self.assertEqual(self.told(), ["🏆 Récord de distancia directa"])
        rx("[0.3] EA1CCC>APRS:!4900.00N/00300.00W>salto de GPS", 1610)
        self.assertEqual(self.told(), [])
        self.w.refresh_records()
        self.assertEqual([r["key"] for r in self.hist.records(True)][:2], ["EA1FFF", "EA1AAA"])
        self.hist.db.execute("DELETE FROM positions")
        self.assertEqual(self.stats.far_report(0)["rows"][0]["call"], "EA1FFF")                     # sobreviven al histórico

    def test_silence_limit(self):
        self.assertEqual(silence_limit([100] * 60), 30)
        self.assertEqual(silence_limit([10] * 60), 60)
        self.assertIsNone(silence_limit([0] * 20 + [50] * 40))      # no es regular
        self.assertIsNone(silence_limit([100] * 10))                # pocos datos

    def test_digipeater_lost_and_back(self):
        now = time.time()
        h = int(now // 3600)
        self.hist.add_hourly({(h - i, "level", c): [60, 1800, 20, 40] for i in range(1, 100) for c in ("EA1D-3", "EA1E-3")})
        self.w.refresh_limits(now)
        self.assertEqual(self.w.limits, {"EA1D-3": 30, "EA1E-3": 30})
        self.w.check_digis(now)
        for m in range(1, 41):
            self.w.heard("EA1E-3", now + m * 60)
            self.w.check_digis(now + m * 60)
        self.assertEqual(self.told(), ["⚠️ EA1D-3 ha dejado de oírse"])                 # una sola vez
        self.w.heard("EA1D-3", now + 2500)
        self.w.check_digis(now + 2510)
        self.assertEqual(self.told(), ["✅ EA1D-3 vuelve a oírse"])
        self.w.check_digis(now + 9000)                                                   # todas a la vez: el problema está aquí
        self.assertEqual(self.told(), ["⚠️ No se oye ninguna estación"])

    def test_no_alarm_when_not_listening(self):
        now = time.time()
        self.w.limits = {"EA1D-3": 30}
        self.w.sup.state = "desactivado"
        self.w.check_digis(now)
        self.w.sup.state = "activo"
        self.w.check_digis(now + 7200)
        self.assertEqual(self.told(), [])                                                # el plazo cuenta desde que se escucha

    def test_own_message_notifies_once(self):
        for ln in ("[0.3] EA1AAA>APRS,EA1D-3*::N0CALL-5 :hola{1", "[0.3] EA1AAA>APRS,EA1E-3*::N0CALL-5 :hola{1", "[0.3] EA1AAA>APRS::N0CALL-5 :ack12", "[0.3] EA1AAA>APRS::EA1ZZZ   :ajeno{2"):
            self.hub.ingest("direwolf", ln)
        self.assertEqual([c[0][:3] for c in self.note.notify.call_args_list], [("msg", "✉️ Mensaje de EA1AAA", "hola")])


class BotTests(StationCase):
    def setUp(self):
        super().setUp()
        self.n = notify.Notifier(os.path.join(self.tmp, "notify.json"), self.hub)
        self.addCleanup(self.n.shutdown)
        self.n.tg = self.tg = FakeTelegram()
        self.n.data["telegram"] = {"token": TOKEN, "bot": "mi_bot", "chat": 42}
        self.tx = mock.Mock(via="rf", VIA_NAMES={"rf": "radio"})
        self.tx.blocked.return_value = None
        self.al = self.n.alerts = self.hub.alerts = Alerts(self.n, self.hub.store)
        self.b = self.n.bot = Bot(self.cfg, self.hub, self.hist, self.hub.store, self.stats, self.tx, self.n, self.al, self.w, None, None)
        self.g = self.n.guests = self.b.guests = Guests(self.cfg, self.hub, self.n, self.b)
        self.hub.notifier = self.n
        self.out = []
        self.n._enqueue = lambda m, only=None: self.out.append(m["title"] + "|" + m["text"])

    def say(self, text, reply=""):
        return self.b.handle(text, reply)[0]

    def test_alerts_by_command_and_sentence(self):
        self.assertIn("EA1KBB", self.say("alértame si llegan mensajes de Ea1kbb"))
        self.assertIn("radio", self.say("/alerta ea1xyz-9 oida"))
        self.say("avísame cuando oigas a EA1OIR y si manda mensajes")
        self.assertEqual({a["call"]: a["what"] for a in self.al.list()}, {"EA1KBB": ["msg"], "EA1XYZ-9": ["rf"], "EA1OIR": ["msg", "rf"]})
        self.assertIn("indicativo", self.say("/alerta"))
        text, buttons = self.b.handle("/alertas")
        self.assertEqual(buttons[0][0][1], "del:EA1KBB")
        self.assertIn("quitada", self.b.callback("del:EA1KBB"))
        self.assertIn("quitada", self.say("/quitar ea1oir"))
        self.assertEqual([a["call"] for a in notify.Notifier(self.n.path, self.hub).data["alerts"]], ["EA1XYZ-9"])     # queda guardado

    def test_alerts_fire(self):
        self.al.add("EA1KBB", ["msg"])
        self.al.add("EA1XYZ-9", ["rf"])
        rx = lambda ln, ts=None: self.hub.ingest("direwolf", ln, ts=ts)
        rx("[ig>tx] EA1KBB-7>APRS,TCPIP*,qAC,X::EA1ZZZ   :hola{1")
        rx("[0.3] EA1KBB-7>APRS,EA1D-3*::EA1ZZZ   :hola{1")                      # copia
        rx("[0.3] EA1KBB-7>APRS::EA1ZZZ   :ack5")
        rx("[0.3] EA1KBBX>APRS::EA1ZZZ   :otro{2")
        self.assertEqual(self.out, ["🔔 Mensaje de EA1KBB-7|Para EA1ZZZ: hola"])
        self.out.clear()
        rx("[0.3] EA1KBB>APRS::N0CALL-5 :para mí{3")                             # un solo aviso, no dos
        self.assertEqual(self.out, ["✉️ Mensaje de EA1KBB|para mí"])
        self.out.clear()
        t = time.time() - 9000
        for dt in (0, 1800, 3600, 8000):
            rx("[0.3] EA1XYZ-9>APRS,EA1D-3*:>hola", t + dt)
        rx("[0.3] EA1XYZ-7>APRS:>otro SSID", t)
        rx("[0.3] EA1GW>APRS:}EA1XYZ-9>APRS,TCPIP,EA1GW*:>de Internet", t + 8900)
        self.assertEqual([o.split("|")[0] for o in self.out], ["📻 Se oye a EA1XYZ-9"] * 2)

    def test_messages_and_queries(self):
        for i in range(3):
            self.hub.ingest("direwolf", "[0.3] EA1AAA-7>APRS::EA1BBB   :número %d{%d" % (i, i))
        self.hub.ingest("direwolf", "[0.3] EA1AAA-7>APRS::N0CALL-5 :para mí{9")
        self.hub.ingest("direwolf", "[0.3] EA1AAA-7>APRS,EA1D-3*:!4100.00N/00300.00W>x")
        self.assertIn("para mí", self.say("/mensajes"))
        self.assertNotIn("número", self.say("/mensajes"))
        self.assertEqual(self.say("/mensajes ea1bbb 2").count("número"), 2)
        self.assertIn("número 0", self.say("/mensajes todos"))
        self.assertIn("No hay", self.say("/mensajes EA9ZZZ"))
        self.assertIn("EA1AAA-7 a 111 km al N", self.say("¿Dónde está ea1aaa?"))
        self.assertIn("EA1AAA-7", self.say("/oidas"))
        self.assertIn("111 km", self.say("/lejanas 7"))
        for c in ("/ayuda", "/start", "/estado@mi_bot", "/silencio"):
            self.assertNotIn("✗", self.say(c), c)
        self.assertIn("No conozco", self.say("/__init__"))
        self.assertIn("/ayuda", self.say("blablabla"))

    def test_send_needs_confirmation(self):
        text, buttons = self.b.handle("sí, te copio", "✉️ Mensaje de EA1AAA-7\nhola")
        self.assertIn("EA1AAA-7: que tal", self.say("/enviar EA1AAA-7 ¿qué tal"))
        self.assertIn("EA1AAA-7: si, te copio", text)
        self.tx.send_message.assert_not_called()
        self.hist.add_message(time.time(), {"src": "N0CALL-5", "to": "EA1AAA-7", "text": "si, te copio", "msgno": "1", "dir": "tx", "path": []}, status="pending", tries=1)
        self.tx.send_message.return_value = {"id": 1, "msgno": "1"}
        self.assertIn("Enviado", self.b.callback(buttons[0][0][1]))
        self.assertIn("caducado", self.b.callback(buttons[0][0][1]))                # el botón no vale dos veces
        self.tx.send_message.assert_called_once_with("EA1AAA-7", "si, te copio")
        self.assertEqual(self.b.results(), [])
        self.hist.settle_tx("EA1AAA-7", "1", "acked")
        self.assertEqual(self.b.results(), [(None, "✅ EA1AAA-7 ha confirmado: si, te copio")])
        self.assertFalse(self.b.waiting)
        self.tx.blocked.return_value = "radio no conectada"
        self.assertIn("radio no conectada", self.say("/enviar EA1AAA-7 hola"))

    def test_only_linked_chat_is_served(self):
        now = time.time()
        msg = lambda i, chat, text, date=now: {"update_id": i, "message": {"message_id": i, "date": date, "text": text, "chat": {"id": chat, "type": "private"}}}
        self.tg.updates = [msg(1, 666, "/mensajes"), msg(2, 42, "/estado", now - 5000), msg(3, 42, "/alerta EA1KBB"), msg(4, 42, "/alertas"),
                           {"update_id": 5, "callback_query": {"id": "q", "data": "del:EA1KBB", "message": {"message_id": 9, "chat": {"id": 666}}}},
                           {"update_id": 6, "callback_query": {"id": "q", "data": "del:EA1KBB", "message": {"message_id": 9, "chat": {"id": 42}}}}]
        with mock.patch.object(self.b, "waiting", {}):
            self.n.start()
            self.assertTrue(wait(lambda: len(self.tg.sent) >= 3))
        self.assertEqual({c for c, _ in self.tg.sent}, {42})
        self.assertEqual([t.split("\n")[0][:12] for _, t in self.tg.sent[:3]], ["🔔 Te avisaré"[:12], "Tus alertas:", "Alerta de EA"])

    def guest(self, call="EA1KBB", chat=77):
        url = self.say("/invitar " + call).split("\n")[1]
        self.assertIn("alta", self.g.join(url.split("start=")[1], {"id": chat, "first_name": "Luis", "username": "kbb"}))
        return self.g.by_chat(chat)

    def test_guest_invitation(self):
        code = self.say("/invitar ea1kbb").split("\n")[1].split("start=")[1]
        self.assertIsNone(self.g.join("gfalso", {"id": 1}))
        self.assertTrue(self.g.join(code, {"id": 77, "first_name": "Luis"}))
        self.assertIsNone(self.g.join(code, {"id": 78}))                                     # de un solo uso
        self.assertIn("Invitación aceptada", self.out[-1])
        self.assertEqual(notify.Notifier(self.n.path, self.hub).data["guests"][0]["call"], "EA1KBB")
        code = self.say("/invitar EA1CAD").split("\n")[1].split("start=")[1]
        self.g.invites[code] = ("EA1CAD", time.time() - 1)
        self.assertIsNone(self.g.join(code, {"id": 79}))                                     # caducada
        self.assertIn("✗", self.say("/invitar N0CALL-7"))
        self.assertIn("ya no tiene acceso", self.b.callback(self.b.handle("/usuarios")[1][0][0][1]))
        self.assertIsNone(self.g.by_chat(77))

    def test_guest_queries(self):
        g = self.guest()
        for ln in ("[0.3] EA1KBB-7>APRS,EA1D-3*::EA1ZZZ   :lo mío{1", "[0.3] EA1AAA>APRS::EA1ZZZ   :ajeno{1", "[0.3] EA1KBBX>APRS::EA1ZZZ   :parecido{1",
                   "[0.3] EA1KBB-7>APRS:!4100.00N/00300.00W>x", "[0.3] EA1AAA>APRS:!4200.00N/00300.00W>x"):
            self.hub.ingest("direwolf", ln)
        ask = lambda t: self.g.handle(g, t)[0]
        for t in ("/mensajes", "/mensajes 5"):                                               # sin decir de quién, los suyos
            self.assertIn("lo mío", ask(t))
            self.assertNotIn("ajeno", ask(t))
            self.assertNotIn("parecido", ask(t))
        self.assertIn("ajeno", ask("/mensajes EA1AAA"))
        self.assertIn("ajeno", ask("/mensajes todos"))
        self.assertIn("EA1KBB-7", ask("/donde"))
        self.assertIn("EA1AAA", ask("/donde EA1AAA"))
        self.assertIn("EA1KBB-7", ask("/estado"))
        for t in ("/alertas", "/usuarios", "/invitar EA1KBB", "/silencio 1d", "hola"):      # órdenes del dueño: solo la ayuda
            self.assertEqual(ask(t), self.g.help())
        self.al.add("EA1XYZ", ["msg"])
        for d in ("del:EA1XYZ", "guest:77", "tx:x", ""):
            self.assertIn("caducado", self.g.callback(g, d))
        self.assertEqual((len(self.al.list()), len(self.g.rows())), (1, 1))

    def test_guest_sends_only_to_self_with_limits(self):
        g, other = self.guest(), self.guest("EA1OTR", 88)
        self.hub.ingest("direwolf", "[0.3] EA1KBB-7>APRS:>hola")
        self.tx.send_message.return_value = {"id": None, "msgno": "1"}
        self.assertIn("Solo puedes", self.g.handle(g, "/enviar EA1AAA hola")[0])
        text, bt = self.g.handle(g, "/enviar ¡hola!")
        self.assertIn("Para EA1KBB-7: hola!", text)                                         # el último SSID oído
        self.assertIn("caducado", self.g.callback(other, bt[0][0][1]))                       # el botón de otro no vale
        self.assertIn("caducado", self.b.callback(bt[0][0][1]))
        self.assertIn("Enviado", self.g.callback(g, bt[0][0][1]))
        self.tx.send_message.assert_called_once_with("EA1KBB-7", "hola!")
        self.assertIn("espera", self.g.handle(g, "/enviar otra")[0])
        now = time.time()
        g["sent"] = [now - 3000, now - 2000, now - 1000]
        self.assertIn("3 mensajes por hora", self.g.handle(g, "/enviar otra")[0])
        g["sent"] = [now - 80000 + i * 5000 for i in range(10)]
        self.assertIn("10 mensajes al día", self.g.handle(g, "/enviar otra")[0])
        g["sent"], other["sent"] = [], [now - 500 - i for i in range(6)]
        self.assertIn("todos los envíos", self.g.handle(g, "/enviar otra")[0])
        other["sent"] = []
        _, bt = self.g.handle(g, "/enviar EA1KBB-9 otra")
        g["sent"] = [now - 10]                                                               # el límite se mira también al confirmar
        self.assertIn("espera", self.g.callback(g, bt[0][0][1]))
        self.assertEqual(self.tx.send_message.call_count, 1)
        self.assertFalse(any(self.g.flood(5) for _ in range(15)))
        self.assertTrue(self.g.flood(5))

    def test_guest_web_and_telegram_share_limits(self):
        g = self.guest()
        new = self.g.add_web("ea1kbb")
        w = self.g.login("ea1kbb", new["password"])
        self.assertEqual(w["call"], "EA1KBB")
        self.assertIsNone(self.g.login("EA1KBB", new["password"] + "x"))
        self.assertNotIn(new["password"], open(self.n.path).read())
        self.assertNotIn("pw", json.dumps(self.n.status()["guests"]["rows"]))
        w["sent"] = [time.time() - 10]
        self.assertIn("espera", self.g.handle(g, "/enviar hola")[0])
        self.assertIsNone(self.g.login("EA1KBB", self.g.add_web("EA1KBB")["password"][:-1]))
        self.assertIsNone(self.g.login("EA1KBB", new["password"]))                            # renovar anula la anterior
        self.assertEqual(len(self.g.status()["rows"]), 2)

    def test_guest_web_access(self):
        import base64
        import queue
        import urllib.error
        import urllib.request
        from rfnetd.web import make_server

        def chunks():
            q = queue.Queue()
            for c in (b"mp3", None):
                q.put(c)
            return q
        self.cfg.cp.set("web", "bind", "127.0.0.1"); self.cfg.cp.set("web", "port", "0"); self.cfg.cp.set("web", "password", "clave")
        parts = [mock.Mock() for _ in range(4)]
        for p in parts:              # el audio es uno de ellos
            p.enabled = True
            p.subscribe.side_effect = lambda: chunks()
        parts[3].get.return_value = ["EA1AAA"]
        srv = make_server(self.cfg, self.hub, self.hub.store, *parts, self.hist, self.tx, self.stats, self.n, self.w, mock.Mock())
        import threading
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        pw = self.g.add_web("EA1KBB")["password"]
        for ln in ("[0.3] EA1KBB-7>APRS::EA1ZZZ   :lo mio{1", "[0.3] EA1AAA>APRS::EA1ZZZ   :ajeno{1", "[0.3] EA1KBB-7>APRS:!4100.00N/00300.00W>x"):
            self.hub.ingest("direwolf", ln)

        def req(path, body=None, user="EA1KBB", password=pw):
            h = {"Authorization": "Basic " + base64.b64encode((user + ":" + password).encode()).decode(), "Content-Type": "application/json", "X-Requested-With": "rfnetd"}
            try:
                with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:%d%s" % (srv.server_address[1], path), json.dumps(body).encode() if body is not None else None, h), timeout=5) as r:
                    return r.status, r.read().decode(errors="replace")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        for p in ("/api/notify", "/api/book", "/api/direwolf", "/api/network", "/api/radio", "/api/audio", "/x", "/api/notify/", "//api/notify"):
            self.assertEqual(req(p)[0], 403, p)
        for p in ("/api/tx", "/api/notify", "/api/radio", "/api/direwolf", "/api/backup", "/api/book", "/api/guest"):
            for act in ("status", "position", "via", "auto_ack", "stop", "guest_web", "run"):
                self.assertEqual(req(p, {"action": act, "text": "x", "value": "is", "call": "EA1KBB"})[0], 403, p)
        self.tx.send_message.assert_not_called()
        for p in ("/api/stations", "/api/stats", "/api/far", "/api/coverage", "/api/ssids", "/api/positions?base=EA1AAA", "/extra.js", "/leaflet/leaflet.min.js", "/symbols/aprs-symbols-48-0.png"):
            self.assertEqual(req(p)[0], 200, p)
        for p in ("/api/messages", "/api/messages?ids=1,2,3", "/api/messages?q=ajeno", "/api/conversations"):      # ve los de todos
            self.assertIn("ajeno", req(p)[1], p)
        self.assertIn("lo mio", req("/api/messages")[1])
        self.assertIn("EA1KBB-7", req("/api/conversations")[1])
        self.hub.ingest("direwolf", "[0.3] EA1AAA>APRS::EA1KBB-7 :para ti{3")
        self.assertEqual([m["text"] for m in json.loads(req("/api/messages?to=EA1AAA")[1])["rows"]], ["para ti"])
        self.assertEqual(json.loads(req("/api/stats")[1])["follow"], ["EA1AAA", "EA1KBB"])      # las del dueño y la suya
        self.assertEqual(json.loads(req("/api/stats?src=EA1KBB")[1])["series"], [])
        self.assertEqual(req("/stream"), (200, "mp3"))
        self.assertEqual(req("/stream", password="mala")[0], 401)
        # registros: solo Direwolf
        self.hub.log("secreto de configuracion")
        for p in ("/api/logs?src=rfnetd", "/api/events", "/api/history/raw?src=rfnetd", "/api/history/events?src=rfnetd", "/api/history/raw?src=rfnetd&q=secreto", "/api/history/events?q=secreto"):
            code, d = req(p)
            self.assertEqual((code, "secreto" in d), (200, False), p)
        self.assertIn("lo mio", req("/api/logs")[1])
        page = req("/")[1]
        self.assertIn('data-guest="EA1KBB"', page)
        self.assertNotIn("data-guest=", req("/", user="admin", password="clave")[1])
        self.assertEqual(req("/api/guest", user="admin", password="clave")[0], 404)
        self.assertEqual(req("/api/guest", password="mala")[0], 401)
        send = lambda to: req("/api/tx", {"action": "message", "to": to, "text": "hola"})[0]
        self.tx.status.return_value = {"enabled": True, "me": "N0CALL-5", "path": [], "tocall": "X", "via": "rf", "max_text": 67}
        self.tx.send_message.return_value = {"id": None, "msgno": "1"}
        self.assertEqual([send("EA1AAA"), send("EA1KBB-7"), send("EA1KBB-7")], [429, 200, 429])
        self.tx.send_message.assert_called_once_with("EA1KBB-7", "hola")
        self.g.remove(self.g.status()["rows"][0]["id"])
        self.assertEqual(req("/api/guest")[0], 401)

    def test_guest_through_telegram(self):
        code = self.say("/invitar EA1KBB").split("\n")[1].split("start=")[1]
        msg = lambda i, chat, text: {"update_id": i, "message": {"message_id": i, "date": time.time(), "text": text, "chat": {"id": chat, "type": "private"}}}
        self.tg.updates = [msg(1, 666, "/mensajes"), msg(2, 77, "/start " + code), msg(3, 77, "/avisos si"), msg(4, 666, "/start " + code), msg(5, 666, "/estado")]
        self.n.start()
        self.assertTrue(wait(lambda: len(self.tg.sent) >= 2))
        self.hub.ingest("direwolf", "[ig>tx] EA1AAA>APRS,TCPIP*::EA1KBB-7 :para ti{1")
        self.hub.ingest("direwolf", "[ig>tx] EA1AAA>APRS,TCPIP*::EA1ZZZ   :para otro{2")
        self.assertTrue(wait(lambda: len(self.tg.sent) >= 3))
        self.assertEqual({c for c, _ in self.tg.sent}, {77})
        self.assertEqual(self.tg.sent[-1][1], "✉️ EA1AAA → EA1KBB-7\npara ti")

    def test_mute(self):
        del self.n._enqueue
        self.assertIn("hasta las", self.say("/silencio 2h"))
        self.n.notify("msg", "a", "b")
        self.assertTrue(self.n.q.empty() and not self.tg.sent)
        self.say("/silencio no")
        self.n.notify("msg", "a", "b")
        self.assertTrue(wait(lambda: self.tg.sent))


class CoverageTests(StationCase):
    def test_cells_and_sectors(self):
        for ln in ("[0.3] EA1AAA>APRS:!4030.00N/00300.00W>norte directa", "[0.3] EA1AAA>APRS,EA1D-3*:!4030.00N/00300.00W>y por digi",
                   "[0.3] EA1BBB>APRS,EA1D-3*:!4000.00N/00230.00W>este solo por digi", "[0.3] EA1CCC>APRS,EA1D-3*:!4400.00N/00300.00W>demasiado lejos", "[0.3] EA1DDD>APRS,EA1D-3*:!3800.00N/00300.00W>sur a más de 100 km",
                   "[0.3] EA1GLB>APRS:!4100.00N/00300.00WOglobo", "[0.3] EA1AVI>APRS:!4100.00N/00300.00W>/A=035000"):
            self.hub.ingest("direwolf", ln)
        d = self.stats.coverage(24)
        self.assertEqual([c["calls"] for c in d["cells"]], [["EA1AAA"]])                      # sin digipeaters, solo lo directo
        self.assertEqual((d["near"], sum(s["via"] for s in d["sectors"]), max(s["via_km"] for s in d["sectors"])), (100, 0, 0))
        d = self.stats.coverage(24, True)
        self.assertEqual(sorted((c["calls"], bool(c["direct"])) for c in d["cells"]), [(["EA1AAA"], True), (["EA1BBB"], False), (["EA1DDD"], False)])
        n = max(d["sectors"], key=lambda s: s["via_km"])
        self.assertEqual((n["via_call"], n["km"]), ("EA1DDD", 0))
        n = max(d["sectors"], key=lambda s: s["km"])
        self.assertEqual((n["call"], n["direct"], sum(s["via"] for s in d["sectors"])), ("EA1AAA", 1, 1))
        self.assertIn(d["sectors"].index(n), (0, 35))


class BackupTests(StationCase):
    def test_backup_rotation_and_content(self):
        conf = os.path.join(self.tmp, "x.conf")
        open(conf, "w").write("[station]\n")
        self.hist.add_raw(1, time.time(), "direwolf", "hola")
        self.hist.flush()
        b = Backup(self.cfg, self.hub, conf)
        self.assertTrue(b.due())
        os.makedirs(b.dir)
        for i in range(5):
            p = os.path.join(b.dir, "rfnetd-2020-01-0%d-0000.tar.gz" % (i + 1))
            open(p, "w").close()
            os.utime(p, (1, 1))
        out = b.run()
        self.assertFalse(b.due())
        self.assertEqual((len(b.list()), b.list()[0], os.stat(out).st_mode & 0o777), (4, out, 0o600))
        with tarfile.open(out) as t:
            self.assertEqual(sorted(t.getnames())[-2:], ["history.db", "rfnetd.conf"])
        self.assertEqual([n for n in os.listdir(b.dir) if n.startswith(".tmp")], [])
        b.data = "/no/existe"
        with self.assertRaises(OSError):
            b.run()
        self.assertTrue(b.status()["error"])


if __name__ == "__main__":
    unittest.main()
