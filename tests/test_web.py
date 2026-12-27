import gzip
import json
import os
import tempfile
import threading
import unittest
import urllib.request

from rfnetd import aprs
from rfnetd.config import Config
from rfnetd.history import History
from rfnetd.pipeline import Hub
from rfnetd.store import StationStore
from rfnetd.web import make_server


class StationsApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        cfg = Config()
        cfg.cp.set("logs", "dir", os.path.join(tmp, "logs"))
        cfg.cp.set("web", "bind", "127.0.0.1")
        cfg.cp.set("web", "port", "0")
        self.store = StationStore(os.path.join(tmp, "s.json"))
        hist = History(os.path.join(tmp, "h.db"))
        self.srv = make_server(cfg, Hub(cfg, self.store, hist), self.store, None, None, None, None, hist, None)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def get(self, path, **headers):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.srv.server_address[1], path), headers=headers)
        with urllib.request.urlopen(req, timeout=5) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return r.headers.get("Content-Encoding"), json.loads(body)

    def test_static_files_and_book(self):
        import urllib.error
        base = "http://127.0.0.1:%d/" % self.srv.server_address[1]
        for f, t in (("sw.js", "text/javascript"), ("manifest.webmanifest", "application/manifest+json"), ("icon-192.png", "image/png"),
                     ("extra.js", "text/javascript"), ("leaflet/leaflet.min.css", "text/css"), ("leaflet/images/layers.png", "image/png")):
            with urllib.request.urlopen(base + f, timeout=5) as r:
                self.assertTrue(r.headers["Content-Type"].startswith(t), f)
        for f in ("leaflet/../web.py", "leaflet/images/../../../web.py", "web.py", "icon-x.png"):
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(base + f, timeout=5)

    def test_first_request_is_full_and_next_only_changes(self):
        for i in range(20):
            self.store.update(aprs.parse_line("[0.3] EA1AAA-%d>APRS:!4000.00N/00300.00W>x" % i))
        enc, d = self.get("/api/stations?boot=&after=0", **{"Accept-Encoding": "gzip"})     # como la primera vez en la página
        self.assertEqual((enc, d["full"], len(d["stations"])), ("gzip", True, 20))
        enc, d = self.get("/api/stations?boot=%s&after=%d" % (d["boot"], d["seq"]))
        self.assertEqual((enc, d["full"], d["stations"]), (None, False, []))
        self.assertEqual(len(self.get("/api/stations")[1]["stations"]), 20)     # sin parámetros, la lista de siempre


if __name__ == "__main__":
    unittest.main()
