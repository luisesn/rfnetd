import argparse
import os
import signal
import threading
import traceback

from . import aprs
from .backup import Backup
from .bot import Alerts, Bot
from .guests import Guests
from .notify import Notifier
from .watch import Watcher
from .audio import Streamer
from .config import Config
from .dwconf import Controls
from .history import History, import_logs
from .pipeline import Hub
from .radio import Radio
from .stats import Stats
from .store import StationStore
from .supervisor import Supervisor
from .tx import Transmitter
from .web import make_server


def main():
    ap = argparse.ArgumentParser(prog="rfnetd")
    ap.add_argument("-c", "--config", default="/etc/rfnetd/rfnetd.conf")
    ap.add_argument("--no-supervisor", action="store_true", help="solo web (con datos existentes)")
    args = ap.parse_args()

    cfg = Config(args.config if os.path.exists(args.config) else None)
    data_dir = cfg.get("data", "dir")
    os.makedirs(data_dir, exist_ok=True)
    store = StationStore(os.path.join(data_dir, "stations.json"),
                         cfg.int("data", "max_age_hours"), cfg.int("data", "track_points"))
    history = History(os.path.join(data_dir, "history.db"), cfg.int("history", "days"),
                      cfg.int("history", "max_raw_rows"), cfg.int("history", "internet_days"), cfg.get("station", "callsign"))
    first_run = history.empty()
    n = history.backfill_positions(aprs.parse_line)
    hub = Hub(cfg, store, history)
    stats = hub.stats = Stats(cfg, history)
    controls = Controls(os.path.join(data_dir, "controls.json"))
    radio = Radio(cfg, hub)
    audio = Streamer(cfg, hub)
    tx = hub.tx = Transmitter(cfg, hub, history, radio, controls)
    notifier = hub.notifier = Notifier(os.path.join(data_dir, "notify.json"), hub, cfg.get("notify", "contact"))
    watch = Watcher(cfg, hub, history, stats, notifier)
    backup = Backup(cfg, hub, args.config)
    sup = Supervisor(cfg, hub, controls)
    httpd = make_server(cfg, hub, store, sup, radio, audio, controls, history, tx, stats, notifier, watch, backup)
    watch.sup, watch.radio, hub.watch = sup, radio, watch
    alerts = notifier.alerts = hub.alerts = Alerts(notifier, store)
    notifier.bot = Bot(cfg, hub, history, store, stats, tx, notifier, alerts, watch, sup, radio)
    notifier.guests = notifier.bot.guests = Guests(cfg, hub, notifier, notifier.bot)
    stop = threading.Event()

    if n:
        hub.log("Histórico de posiciones: reconstruidas %d posiciones desde los logs de Direwolf" % n)
    if first_run:
        store.reset()  # las estaciones se reconstruyen con el parser actual
        n = import_logs(hub, cfg, ("rfnetd", "direwolf", "tncattach", "capture", "radio", "audio"))
        hub.log("Histórico inicial: importadas %d líneas de los logs existentes" % n)

    def saver():
        k = 0
        while not stop.wait(60):
            store.save()
            stats.flush()
            k += 1
            if ready.is_set():
                try:
                    watch.tick()
                    if k % 10 == 0 and backup.due():
                        backup.start()
                except Exception:  # noqa: BLE001 - la vigilancia no debe parar el guardado
                    traceback.print_exc()
            if k % 60 == 0:
                history.prune()
                history.prune_internet()

    ready = threading.Event()

    def backfill():
        rows = 0 if first_run else stats.backfill()
        if rows:
            hub.log("Estadísticas: calculadas a partir de %d registros ya guardados" % rows)
        history.mark_objects(aprs.parse_line)
        rows = 0 if first_run else stats.backfill_sources()
        if rows:
            hub.log("Nivel de audio por estación: calculado a partir de %d registros ya guardados" % rows)
        n = history.prune_internet()          # después de lo anterior, que lee el log guardado
        if any(n.values()):
            hub.log("Limpieza de lo recibido por Internet hace más de %d días: %d posiciones, %d mensajes, %d eventos y %d líneas de log" % (
                history.internet_days, n["positions"], n["messages"], n["events"], n["raw"]))
        ready.set()

    threading.Thread(target=saver, daemon=True).start()
    if first_run:
        history.skip_backfill_hourly()      # import_logs ya ha pasado por las estadísticas
    threading.Thread(target=backfill, daemon=True).start()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    hub.log("rfnetd arrancado; web en http://%s:%s" % (cfg.get("web", "bind"), cfg.get("web", "port")))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    if not args.no_supervisor:
        sup.start()
        radio.start()
        tx.start()
        notifier.start()
    stop.wait()
    hub.log("Parando rfnetd")
    sup.shutdown()
    radio.shutdown()
    tx.shutdown()
    audio.shutdown()
    notifier.shutdown()
    httpd.shutdown()
    store.save()
    stats.flush()
    history.flush()


if __name__ == "__main__":
    main()
