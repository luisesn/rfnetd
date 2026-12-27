import os
import tempfile
import unittest

from rfnetd import aprs
from rfnetd.store import StationStore


def pkt(line):
    return aprs.parse_line(line)


class StoreOriginTests(unittest.TestCase):
    def test_rf_and_internet_counted_apart(self):
        with tempfile.TemporaryDirectory() as d:
            st = StationStore(os.path.join(d, "s.json"))
            ig = pkt("[ig>tx] ED1ABC>APRS,TCPIP*,qAC,T2X:!4000.00N/00300.00W-hola")
            rf = pkt("[0.3] EA1XYZ>APRS,WIDE1-1:!4000.00N/00300.00W>coche")
            self.assertEqual((ig["dir"], rf["dir"]), ("ig", "rx"))
            st.update(ig, 100)
            st.update(rf, 101)
            st.update(ig, 102)
            s = {x["call"]: x for x in st.snapshot()}
            self.assertEqual((s["ED1ABC"].get("rf_count", 0), s["ED1ABC"]["ig_count"]), (0, 2))
            self.assertEqual((s["EA1XYZ"]["rf_count"], s["EA1XYZ"].get("ig_count", 0)), (1, 0))
            self.assertEqual((s["EA1XYZ"]["table"], s["EA1XYZ"]["symbol"]), ("/", ">"))

    def test_internet_copy_keeps_recent_radio_route(self):
        with tempfile.TemporaryDirectory() as d:
            st = StationStore(os.path.join(d, "s.json"))
            ig = pkt("[ig>tx] EA1XYZ>APRS,TCPIP*,qAC,T2X:!4000.00N/00300.00W>coche")
            st.update(pkt("[0.3] EA1XYZ>APRS,EA1DGP-3*:!4000.00N/00300.00W>coche"), 10000)
            st.update(ig, 10060)
            s = st.snapshot()[0]
            self.assertEqual((s["dir"], s["route"], s["last_heard"]), ("rx", ["EA1XYZ", "EA1DGP-3"], 10060))
            st.update(ig, 10000 + 7200)
            self.assertEqual(st.snapshot()[0]["dir"], "ig")

    def test_changes_are_incremental(self):
        with tempfile.TemporaryDirectory() as d:
            st = StationStore(os.path.join(d, "s.json"))
            a, b = (pkt("[0.3] %s>APRS:!4000.00N/00300.00W>x" % c) for c in ("EA1AAA", "EA1BBB"))
            st.update(a)
            first = st.changes()
            self.assertTrue(first["full"])
            self.assertEqual(st.changes(first["boot"], first["seq"])["stations"], [])
            st.update(b)
            d2 = st.changes(first["boot"], first["seq"])
            self.assertEqual((d2["full"], [s["call"] for s in d2["stations"]]), (False, ["EA1BBB"]))
            st.reset()
            self.assertTrue(st.changes(d2["boot"], d2["seq"])["full"])


if __name__ == "__main__":
    unittest.main()
