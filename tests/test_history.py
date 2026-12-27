import json
import os
import tempfile
import time
import unittest

from rfnetd import aprs
from rfnetd.config import Config
from rfnetd.history import History, import_logs
from rfnetd.pipeline import Hub
from rfnetd.store import StationStore


def make(tmp):
    cfg = Config()
    cfg.cp.set("logs", "dir", os.path.join(tmp, "logs"))
    cfg.cp.set("station", "callsign", "N0CALL-5")
    hist = History(os.path.join(tmp, "h.db"))
    store = StationStore(os.path.join(tmp, "s.json"))
    return cfg, hist, store, Hub(cfg, store, hist)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg, self.hist, self.store, self.hub = make(self.tmp)

    def test_pagination_backwards_and_search(self):
        for i in range(250):
            self.hub.ingest("capture", "line %d" % i)
        newest = self.hist.raw("capture", limit=100)
        self.assertEqual([r["text"] for r in newest][-1], "line 249")
        self.assertEqual(len(newest), 100)
        older = self.hist.raw("capture", before=newest[0]["seq"], limit=100)
        self.assertEqual(older[-1]["seq"], newest[0]["seq"] - 1)  # sin huecos ni solapes
        self.assertEqual(len(self.hist.raw("capture", q="line 24")), 11)  # 24, 240..249
        self.assertEqual(len(self.hist.raw("capture", q="100%_")), 0)   # comodines escapados

    def test_search_in_chunks_covers_everything(self):
        for i in range(300):
            self.hist.add_raw(1000 + i * 700, 5000 + i, "capture" if i % 2 else "radio", "aguja %d" % i if i % 50 == 1 else "paja")
        got, before, calls = [], 0, 0
        while True:
            d = self.hist.search("raw", "aguja", "capture", before, limit=2, budget=0)   # sin tiempo: un tramo por petición
            got = [r["text"] for r in d["rows"]] + got
            calls += 1
            if d["done"]:
                break
            before = d["next"]
        self.assertEqual(got, ["aguja %d" % i for i in (1, 51, 101, 151, 201, 251)])
        self.assertGreater(calls, 3)
        self.assertEqual(self.hist.search("raw", "aguja", "radio")["rows"], [])
        self.assertEqual([r["text"] for r in self.hist.search("raw", "aguja", until=5101)["rows"]], ["aguja 1", "aguja 51", "aguja 101"])

    def test_reads_do_not_wait_for_the_writer_lock(self):
        self.hub.ingest("capture", "a")
        self.hist.flush()
        with self.hist.lock:
            self.assertEqual(len(self.hist.raw("capture")), 1)
            self.assertEqual(self.hist.conversations(), [])

    def test_igate_downlink_stays_out_of_the_database(self):
        for text in ("[ig>tx] EA1AAA>APRS,TCPIP*:>hola", "[rx>ig] #", "[ig>tx] EA1AAA>APRS,TCPIP*::N0CALL-5 :para mi{1", "[0.3] EA1AAA>APRS:>rf"):
            self.hub.ingest("direwolf", text)
        self.assertEqual([r["text"][:7] for r in self.hist.raw("direwolf")], ["[ig>tx]", "[0.3] E"])
        self.assertEqual(len(self.hub.get_raw("direwolf")[0]), 4)       # en directo se ve todo

    def test_direwolf_lines_of_a_packet_share_a_row(self):
        lines = ["Digipeater EA1D-3 audio level = 28(4/3)   [NONE]   _|||||___", "[0.3] EA1AAA>APRS,EA1D-3*:>hola", "Status Report", "hola",
                 "[rx>ig] EA1AAA>APRS,EA1D-3*,qAR,N0CALL-5:>hola", "EA1D-3 audio level = 30(4/3)   [NONE]   _|||||___", "[0.3] EA1D-3>APRS:>otro"]
        t = time.time()
        for ln in lines:
            self.hub.ingest("direwolf", ln, ts=t)
        rows = self.hist.raw("direwolf")
        self.assertEqual([r["text"].split("\n") for r in rows], [lines[:5], lines[5:]])
        self.assertEqual(rows[-1]["seq"], self.hub.raw_id)      # el directo sigue justo donde acaba el histórico
        self.assertEqual(len(self.hist.search("raw", "Status Report", "direwolf")["rows"]), 1)
        self.assertEqual(len(self.hub.get_raw("direwolf")[0]), 7)

    def test_malformed_packets_are_summarised(self):
        for i in range(3):
            self.hub.ingest("direwolf", "[0.3] EA1AAA>BEACON:- texto", ts=1000 + i)
            self.hub.ingest("direwolf", 'ERROR!!!  Unknown APRS Data Type Indicator "-"', ts=1000 + i)
        self.hub.ingest("direwolf", "Don't be surprised if it takes 100% CPU, direwolf can't keep up", ts=1010)
        self.assertEqual([e for e in self.hist.events() if e["level"] == "error"], [])
        self.hub.ingest("direwolf", "[0.3] EA1BBB>APRS:>hola", ts=5000)
        self.assertIn("última hora: 3 (EA1AAA 3)", "".join(e["text"] for e in self.hist.events()))

    def test_igate_state(self):
        for ln, want in (("Now connected to IGate server euro.aprs2.net (1.2.3.4)", "conectando"),
                         ("[ig] # logresp N0CALL-5 verified, server T2UK", "conectado"),
                         ("Error reading from server .  Closing connection.", "caído")):
            self.hub.ingest("direwolf", ln)
            self.assertEqual(self.hub.igate["state"], want)
        self.assertEqual([e["level"] for e in self.hist.events()], ["info", "info", "error"])

    def test_ids_continue_after_restart(self):
        self.hub.ingest("capture", "a")
        self.hist.flush()
        last = self.hub.raw_id
        hub2 = Hub(self.cfg, self.store, self.hist)
        self.assertEqual(hub2.raw_id, last)

    def test_messages_dedup_and_conversations(self):
        pkt = aprs.parse_line("[0.3] EA1AAA>APRS,EA1D*::EA1BBB   :hola{1")
        self.assertIsNotNone(self.hist.add_message(time.time(), pkt))
        self.assertIsNone(self.hist.add_message(time.time() + 5, pkt))  # misma copia digipeada
        rep = aprs.parse_line("[0.3] EA1BBB>APRS::EA1AAA   :ack1")
        self.hist.add_message(time.time(), rep)
        bln = aprs.parse_line("[0.3] EA1CCC>APRS::BLN1     :aviso a todos")
        self.hist.add_message(time.time(), bln)
        msgs = self.hist.messages("EA1AAA|EA1BBB")
        self.assertEqual([m["kind"] for m in msgs], ["msg", "ack"])
        self.assertEqual(msgs[0]["heard"], 2)
        convs = {c["conv"]: c for c in self.hist.conversations()}
        self.assertEqual(set(convs), {"EA1AAA|EA1BBB", "BLN:BLN1"})  # los ack no cuentan como conversación
        self.assertTrue(convs["BLN:BLN1"]["bulletin"])
        self.assertEqual(self.hist.messages("EA1AAA|EA1BBB", after=msgs[0]["id"])[0]["kind"], "ack")

    def test_replay_logs_rebuilds_stations_correctly(self):
        d = os.path.join(self.tmp, "logs")
        os.makedirs(d, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400))   # dentro de [history] days
        with open(os.path.join(d, "direwolf.log"), "w") as f:
            f.write(day + " 18:05:42,004 [0.2] EA1DGP-3>APDW15,WIDE1-1,WIDE2-1:}EA1DGP-3>APDW15,TCPIP,EA1DGP-3*:!/8TNuMR(4#  !IGATE\n")
            f.write(day + " 18:05:42,056 [0H] EA1DGP-3>APDW15,N0CALL-5*,WIDE2-1:}EA1DGP-3>APDW15,TCPIP,EA1DGP-3*:!/8TNuMR(4#  !IGATE\n")
            f.write(day + " 18:07:19,875 [0.2] EA1DGP-3>APDW15,WIDE1-1,WIDE2-1:}EB1XYZ-11>APLRG1,TCPIP,EA1DGP-3*:!L8WO>MH%^_  G.../...g...t358h00b-148-4DIGI/IGATE/METEO LoRa\n")
            f.write("linea sin fecha\n")
        n = import_logs(self.hub, self.cfg, ("direwolf",))
        self.assertEqual(n, 3)
        st = {s["call"]: s for s in self.store.snapshot()}
        self.assertAlmostEqual(st["EB1XYZ-11"]["lon"], -4.215, places=2)   # Cabezón de la Sal
        self.assertAlmostEqual(st["EA1DGP-3"]["lon"], -3.78, places=2)     # cerro del IGate: ya no se pisa
        self.assertEqual(len(st["EA1DGP-3"]["track"]), 1)
        self.assertEqual(st["EB1XYZ-11"]["route"], ["EB1XYZ-11", "EA1DGP-3"])
        ev = self.hist.events(src="direwolf")
        self.assertEqual(len(ev), 3)
        self.assertLess(ev[0]["ts"], ev[-1]["ts"])
        self.assertEqual(st["EA1DGP-3"]["count"], 1)  # la copia [0H] no cuenta dos veces
        self.assertTrue(ev[1]["text"].startswith("Digipeado"))

    def test_gated_copy_is_not_another_reception(self):
        for tag in ("[0.3]", "[rx>ig]"):
            self.hub.ingest("direwolf", tag + " EA1AAA>APRS,EA1D*::EA1BBB   :hola{1")
            self.hub.ingest("direwolf", tag + " EA1CCC>APRS:!4000.00N/00300.00W>coche")
        self.assertEqual(self.hist.messages()[0]["heard"], 1)
        self.assertEqual((self.hub.counters["aprs_rx"], self.hub.counters["aprs_ig"], self.hub.counters["aprs_gated"]), (2, 0, 2))
        s = {x["call"]: x for x in self.store.snapshot()}["EA1CCC"]
        self.assertEqual((s["dir"], s["count"]), ("rx", 1))
        rows = self.hist.raw("direwolf")
        self.assertEqual("\n".join(r["text"] for r in rows).count("EA1"), 8)   # en el log en bruto sí queda
        self.assertEqual(len(rows), 2)

    def test_prune_by_age(self):
        old = time.time() - 40 * 86400
        self.hub.ingest("capture", "viejo", ts=old, replay=True)
        self.hub.ingest("capture", "nuevo")
        self.hist.flush()
        self.hist.prune()
        self.assertEqual([r["text"] for r in self.hist.raw("capture")], ["nuevo"])


if __name__ == "__main__":
    unittest.main()


class CopiesTests(unittest.TestCase):
    def test_extra_routes_with_delay(self):
        tmp = tempfile.mkdtemp()
        h = History(os.path.join(tmp, "h.db"))
        base = {"src": "EA1AAA-12", "to": "EA1TST-5", "text": "Test", "msgno": "001", "dir": "rx", "gateway": None}
        t0 = 1000000.0
        self.assertTrue(h.add_message(t0, dict(base, path=["WIDE1-1", "WIDE2-2"])))
        self.assertIsNone(h.add_message(t0 + 2.04, dict(base, path=["EA1DGP-3*", "WIDE2-2"])))
        self.assertIsNone(h.add_message(t0 + 31, dict(base, path=["TCPIP"], gateway="ED1ZZB-1")))
        row = h.messages("")[0]
        self.assertEqual(row["heard"], 3)
        self.assertEqual(json.loads(row["path"]), ["WIDE1-1", "WIDE2-2"])     # la primera ruta no cambia
        c = json.loads(row["copies"])
        self.assertEqual([x["dt"] for x in c], [2.0, 31.0])
        self.assertEqual(c[0]["path"], ["EA1DGP-3*", "WIDE2-2"])
        self.assertEqual(c[1]["gateway"], "ED1ZZB-1")
