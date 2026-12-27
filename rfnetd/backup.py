"""Copia de seguridad periódica: base de datos, configuración y ajustes en un .tar.gz (solo legible por root)."""
import glob
import os
import sqlite3
import tarfile
import tempfile
import threading
import time


class Backup:
    def __init__(self, cfg, hub, conf_path):
        self.hub = hub
        self.data = cfg.get("data", "dir")
        self.dir = cfg.get("backup", "dir") or os.path.join(self.data, "backups")
        self.enabled, self.days, self.keep = cfg.bool("backup", "enabled"), cfg.int("backup", "days"), max(1, cfg.int("backup", "keep"))
        self.files = [(conf_path, "rfnetd.conf"), (cfg.get("direwolf", "base_conf"), "direwolf-base.conf"), ("/etc/asound.conf", "asound.conf")] + \
                     [(os.path.join(self.data, n), n) for n in ("stations.json", "controls.json", "notify.json")]
        self.lock = threading.Lock()
        self.error = None
        self.failed_at = 0

    def list(self):
        return sorted(glob.glob(os.path.join(self.dir, "rfnetd-*.tar.gz")), reverse=True)

    def due(self):
        last = self.list()
        return self.enabled and time.time() - self.failed_at > 86400 and (not last or time.time() - os.path.getmtime(last[0]) > self.days * 86400 - 1800)

    def run(self):
        """Hace una copia, la comprueba y borra las que sobran. -> ruta"""
        if not self.lock.acquire(blocking=False):
            raise ValueError("ya hay una copia en marcha")
        try:
            try:
                os.nice(15)       # en Linux solo afecta a este hilo
            except OSError:
                pass
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            out = os.path.join(self.dir, "rfnetd-%s.tar.gz" % time.strftime("%Y-%m-%d-%H%M"))
            with tempfile.TemporaryDirectory(dir=self.dir, prefix=".tmp-") as tmp:
                db = os.path.join(tmp, "history.db")
                con = sqlite3.connect("file:%s?mode=ro" % os.path.join(self.data, "history.db"), uri=True, timeout=30)
                try:
                    con.execute("VACUUM INTO ?", (db,))      # instantánea coherente sin parar el servicio
                finally:
                    con.close()
                con = sqlite3.connect(db)
                try:
                    ok = con.execute("PRAGMA quick_check").fetchone()[0]
                finally:
                    con.close()
                if ok != "ok":
                    raise OSError("la copia de la base de datos no es correcta: %s" % ok)
                part = os.path.join(tmp, "copia.tar.gz")
                with tarfile.open(part, "w:gz", compresslevel=4) as t:
                    t.add(db, "history.db")
                    for path, name in self.files:
                        if path and os.path.exists(path):
                            t.add(path, name)
                with tarfile.open(part) as t:      # se relee entero: detecta una escritura dañada
                    if "history.db" not in [m.name for m in t]:
                        raise OSError("el archivo de copia está incompleto")
                os.chmod(part, 0o600)
                os.replace(part, out)
            for old in self.list()[self.keep:]:
                os.remove(old)
            self.error = None
            self.hub.log("Copia de seguridad hecha: %s (%.1f MB)" % (out, os.path.getsize(out) / 1e6))
            return out
        except (OSError, sqlite3.Error, tarfile.TarError) as e:
            self.error, self.failed_at = str(e), time.time()
            self.hub.log("La copia de seguridad ha fallado: %s" % e, "error")
            raise OSError(str(e))
        finally:
            self.lock.release()

    def start(self):
        if self.lock.locked():
            raise ValueError("ya hay una copia en marcha")

        def job():
            try:
                self.run()
            except (OSError, ValueError):
                pass
        threading.Thread(target=job, daemon=True, name="backup").start()

    def status(self):
        rows = []
        for p in self.list():
            try:
                rows.append({"name": os.path.basename(p), "ts": os.path.getmtime(p), "size": os.path.getsize(p)})
            except OSError:
                pass
        return {"enabled": self.enabled, "days": self.days, "keep": self.keep, "dir": self.dir, "running": self.lock.locked(),
                "error": self.error, "files": rows}
