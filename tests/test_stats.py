import os
import tempfile
import time
import unittest

from rfnetd import aprs
from rfnetd.config import Config
from rfnetd.history import History
from rfnetd.pipeline import Hub
from rfnetd.stats import Stats, airtime, distance_km, parse_level
from rfnetd.store import StationStore


class StatsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        cfg = Config()
        for sec, key, v in (("logs", "dir", os.path.join(tmp, "logs")), ("station", "callsign", "N0CALL-5"),
                            ("station", "lat", "40"), ("station", "lon", "-3")):
            cfg.cp.set(sec, key, v)
        self.hist = History(os.path.join(tmp, "h.db"))
        self.hub = Hub(cfg, StationStore(os.path.join(tmp, "s.json")), self.hist)
        self.stats = self.hub.stats = Stats(cfg, self.hist)

    def test_parse_level(self):
        self.assertEqual(parse_level("Digipeater WIDE2 (probably EA1D-3) audio level = 28(4/3)   [NONE]   _|||"), ("EA1D-3", 28))
        self.assertEqual(parse_level("EA1AAA-9 audio level = 14(3/3)   [NONE]"), ("EA1AAA-9", 14))
        self.assertIsNone(parse_level("Digipeater WIDE2 audio level = 28(4/3)"))
        self.assertIsNone(parse_level("[0.3] EA1AAA>APRS:>audio"))

    def test_distance_and_airtime(self):
        self.assertAlmostEqual(distance_km(40, -3, 41, -3), 111.2, delta=.3)
        self.assertAlmostEqual(airtime(aprs.parse_line("[0.3] EA1AAA>APRS:>" + "x" * 99)), .4 + 118 * 8 * 1.03 / 1200, places=3)

    def test_report(self):
        for i in range(3):
            self.hub.ingest("direwolf", "Digipeater EA1D-3 audio level = %d(4/3)   [NONE]" % (20 + i * 10))
            self.hub.ingest("direwolf", "[0.3] EA1AAA>APRS,EA1D-3*:!4100.00N/00300.00W>x")
            self.hub.ingest("direwolf", "[rx>ig] EA1AAA>APRS,EA1D-3*,qAR,N0CALL-5:!4100.00N/00300.00W>x")
        self.hub.ingest("direwolf", "[0L] N0CALL-5>APRS:>yo")
        self.hub.ingest("direwolf", "[ig>tx] EA1ZZZ>APRS,TCPIP*:!4500.00N/00300.00W>solo de Internet")
        self.hist.add_position(time.time(), "EA1BAD", {"lat": -40, "lon": 100, "dir": "rx"})     # GPS erróneo
        self.hub.ingest("direwolf", "EA1BAD audio level = 20(4/3)   [NONE]")
        r = self.stats.report(24)
        self.assertEqual({l["call"]: l["km"] for l in r["levels"]}, {"EA1D-3": None, "EA1BAD": None})
        last = r["buckets"][-1]
        self.assertEqual((len(r["buckets"]), last["rx"], last["gated"], last["tx"]), (24, 3, 3, 1))
        self.assertEqual(r["top"], [{"call": "EA1AAA", "n": 3}])
        self.assertEqual((r["levels"][0]["call"], r["levels"][0]["avg"], r["levels"][0]["lo"], r["levels"][0]["hi"]), ("EA1D-3", 30, 20, 40))
        self.assertEqual(r["far"]["call"], "EA1AAA")
        self.assertGreater(last["air_rx"], 0)
        self.assertEqual(self.stats.level_series("EA1D-3", 24)[0]["n"], 3)
        for hours in (168, 720):
            self.assertEqual(sum(b["rx"] for b in self.stats.report(hours)["buckets"]), 3)

    def test_levels_by_source(self):
        for lv, ln in ((20, "EA1AAA-7>APRS,EA1D-3*:>a"), (40, "EA1AAA-7>APRS,EA1D-3*:>b"), (33, "EA1AAA-7>APRS:>directa"), (50, "EA1AAAB>APRS,EA1D-3*:>otra")):
            by = "EA1D-3" if "*" in ln else ln.split(">")[0]
            self.hub.ingest("direwolf", ("Digipeater " if "*" in ln else "") + "%s audio level = %d(4/3)   [NONE]" % (by, lv))
            self.stats.flush()                                                                    # el volcado no separa el nivel de su paquete
            self.hub.ingest("direwolf", "[0.3] " + ln)
        self.hub.ingest("direwolf", "[0.3] EA1AAA-7>APRS:>sin nivel")
        for hours in (24, 168, 720):
            d = self.stats.source_levels(["EA1AAA"], hours)
            self.assertEqual([(s["call"], s["via"], s["n"], s["avg"], s["lo"], s["hi"]) for s in d["series"]], [("EA1AAA-7", "EA1D-3", 2, 30, 20, 40), ("EA1AAA-7", None, 1, 33, 33, 33)])
            self.assertEqual((d["series"][0]["points"][0]["i"], d["ts"]), (len(d["ts"]) - 1, [b["ts"] for b in self.stats.report(hours)["buckets"]]))
        self.assertEqual(self.stats.source_levels(["EA1AAA-9"], 24)["series"], [])
        self.assertEqual(self.stats.level_series("EA1D-3", 24)[0]["n"], 3)
        # recálculo a partir del log guardado: mismo resultado y una sola vez
        self.hist.flush()
        before = self.stats.source_levels(["EA1AAA"], 24)["series"]
        self.hist.db.execute("DELETE FROM hourly WHERE kind = 'lvsrc'")
        self.hist.db.execute("PRAGMA user_version = 3")
        self.stats.started = time.time() + 1
        self.assertGreater(self.stats.backfill_sources(), 0)
        self.assertEqual(self.stats.backfill_sources(), 0)
        self.assertEqual(self.stats.source_levels(["EA1AAA"], 24)["series"], before)

    def test_farthest_by_radio(self):
        t = time.time() - 90000
        for i, ln in enumerate((
                "[0.3] EA1AAA-9>APRS,EA1D-3*,WIDE2-1:!4100.00N/00300.00W>cerca",
                "[0.3] EA1AAA-9>APRS,EA1D-3*,WIDE2-1:!4300.00N/00300.00W>lejos",          # creíble: tres horas después
                "[0.3] EA1BBB>APRS,WIDE2-1:!4200.00N/00300.00W>directa",
                "[0.3] EA1D-3>APRS:!4030.00N/00300.00W#digi",
                "[ig>tx] EA1NET>APRS,TCPIP*:!4500.00N/00300.00W>solo de Internet",
                "[0.3] EA1GW>APRS:}EA1TER>APRS,TCPIP,EA1GW*:!4500.00N/00300.00W>traída por un IGate",
                "[0.3] EA1D-3>APRS:;ED1OBJ   *111111z4500.00N/00300.00Wrobjeto",
                "[0.3] F1ABC/R>APRS:!4500.00N/00300.00Wrnombre libre")):
            self.hub.ingest("direwolf", ln, ts=t + i * 10800)
        self.hist.add_position(t + 11000, "EA1AAA-9", {"src": "EA1AAA-9", "lat": 48, "lon": -3, "dir": "rx"})   # 550 km en 3 min
        d = self.stats.far_report(48)
        self.assertEqual([(r["call"], round(r["km"]), r["direct"], r["digis"], r["n"]) for r in d["rows"]],
                         [("EA1AAA-9", 334, False, ["EA1D-3"], 3), ("EA1BBB", 222, True, [], 1), ("EA1D-3", 56, True, [], 1)])
        self.assertEqual(list(d["digis"]), ["EA1D-3"])
        self.assertEqual([r["call"] for r in self.stats.far_report(48, True)["rows"]], ["EA1BBB", "EA1D-3"])
        self.assertEqual(self.stats.far_report(1)["rows"], [])

    def test_level_warning_once_a_day(self):
        now = time.time()
        warns = [self.stats.level("EA1AAA", 4, now + i) for i in range(40)]
        self.assertEqual(len([w for w in warns if w]), 1)
        self.assertIn("bajo", next(w for w in warns if w))
        self.assertFalse(any(self.stats.level("EA1BBB", 40, now + i) for i in range(40)))

    def test_backfill_once_and_only_before_start(self):
        old = self.stats.started - 7200
        self.hist.add_raw(1, old, "direwolf", "EA1D-3 audio level = 30(4/3)\n[0.3] EA1D-3>APRS:>a")
        self.hist.add_raw(2, self.stats.started + 5, "direwolf", "[0.3] EA1D-3>APRS:>ya contado en directo")
        self.hist.flush()
        self.assertEqual(self.stats.backfill(), 1)
        self.assertEqual(self.stats.backfill(), 0)
        self.assertEqual(sum(b["rx"] for b in self.stats.report(24)["buckets"]), 1)


if __name__ == "__main__":
    unittest.main()
