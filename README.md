# rfnetd

Servicio para una red IP sobre radio de paquetes (AX.25/APRS) con
[Direwolf](https://github.com/wb2osz/direwolf) y
[tncattach](https://github.com/markqvist/tncattach), con control de una radio **Kenwood TK-780**,
audio en directo, histórico completo y una web con estilo *WinBox legacy*.

- Arranca **direwolf → tncattach → comandos post-arranque → tcpdump** en orden, espera a que cada
  uno esté listo y reinicia el conjunto si algo muere. Direwolf + red se pueden **activar/desactivar**
  desde la web.
- **Mapa** OpenStreetMap con estaciones APRS, su ruta (origen → digipeaters/IGate → esta estación) y rastro.
  «Histórico solo radio» muestra las estaciones más lejanas oídas por RF (24 h, 7 o 30 días, o los récords de siempre;
  todas o solo directas),
  sin objetos, posiciones imposibles ni lo que un IGate trae de Internet. «Cobertura directa» pinta las zonas
  que se oyen en directo o solo por un digipeater, y el alcance por rumbo. Las listas y los rastros se exportan a CSV y GPX.
- **SSID**: estaciones agrupadas por indicativo base (EA1ABC → -1, -7, -9…), con filtro por texto, SSID y
  tiempo, y el histórico de posiciones y mensajes de cada una (o de todos sus SSID), con rastro en el mapa.
- **Mensajes** APRS con conversaciones y boletines (histórico completo, carga dinámica).
- **Estadísticas**: paquetes, ocupación estimada del canal, estaciones más oídas, distancias y nivel de audio por estación.
- **Avisos** por Telegram (con asistente para crear el bot) y como notificación del navegador en segundo plano: mensajes
  para esta estación, aperturas y récords, y digipeaters que dejan de oírse.
- **Aplicación**: se puede instalar en el móvil o el ordenador; Leaflet va incluido, solo el fondo del mapa usa Internet.
- **Copia de seguridad** semanal de la base de datos y la configuración (`[backup]`).
- **Radio**: canal, frecuencia, señal, squelch y scan del TK-780.
- **Direwolf**: opciones habituales (módem, tiempos, baliza, digipeater, IGate…) sin tocar tu `direwolf.conf`.
- **Audio** de la radio en el navegador, a la vez que Direwolf (ALSA `dsnoop`).
- **Eventos** en español y **logs** en bruto, con histórico persistente, búsqueda e «ir a fecha».
- IPv6 desactivado en `tnc0`. Solo biblioteca estándar de Python 3.9+; sin `pip install`.

Requisitos y diseño: [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

## Instalación (Raspberry Pi / Debian)

```bash
git clone <este repo> && cd rfnetd
sudo ./install.sh --audio-share   # /opt/rfnetd, /etc/rfnetd/rfnetd.conf, unidad systemd, dsnoop
sudoedit /etc/rfnetd/rfnetd.conf  # indicativo, base_conf, [radio], [audio], [web] password…
sudo systemctl enable --now rfnetd
```

Si ya tienes `direwolf`/`tncattach` lanzados a mano, páralos antes (comparten audio y puerto KISS).
Web: `http://<ip>:8088/` · Logs del servicio: `journalctl -u rfnetd -f`.

### Audio a la vez que Direwolf

Una tarjeta USB solo puede abrirse una vez para capturar. `etc/asound.conf.example` define `rf_cap`
(un `dsnoop` sobre `hw:1,0`; ajusta el número de tarjeta) y rfnetd lo usa con
`[direwolf] audio_in = rf_cap` y `[audio] device = rf_cap`. La reproducción (TX) no cambia.

### Opciones de Direwolf desde la web

Con `[direwolf] base_conf` rfnetd genera `/var/lib/rfnetd/direwolf.conf` a partir de tu fichero y de las
opciones guardadas, y lo pasa a Direwolf (`-c {conf}`). Tu fichero nunca se modifica ni se muestra
(contiene el passcode de APRS-IS). IL2P (Direwolf 1.7+) se activa en la transmisión con un desplegable (añade `-I`/`-i` al lanzarlo; la recepción es automática).
Los cambios se validan (sin comillas ni saltos de línea) y piden reinicio.

## Seguridad

- **Sin contraseña** (`[web] password` vacío): web de **solo lectura**, sin audio ni control.
- **Con contraseña**: toda la web pide login (Basic auth). Las órdenes (POST) exigen además la cabecera
  `X-Requested-With: rfnetd` y JSON, para evitar CSRF desde otras webs. No hay TLS: úsalo en red de confianza o VPN.
- El servicio corre como root (tncattach, `ip` y captura lo necesitan); Direwolf se lanza con `[direwolf] user`.
- Todo texto recibido por radio se muestra como texto, nunca como HTML.
- No subas `direwolf.conf` ni `/etc/rfnetd/rfnetd.conf` (contraseñas, passcode APRS-IS).
- El navegador necesita Internet para las teselas de OSM y Leaflet (CDN), no la Pi.

## API (JSON)

| Ruta | Contenido |
|---|---|
| `GET /api/status` | procesos, interfaz, contadores, radio, audio |
| `GET /api/events?after=N`, `/api/logs?src=…&after=N` | tiempo real (ids crecientes) |
| `GET /api/history/events`, `/api/history/raw` | histórico: `before`, `until`, `q`, `limit`, `src`. Con `q` busca por tramos: repetir con `before=next` hasta `done` |
| `GET /api/conversations`, `/api/messages` | mensajes APRS: `conv`, `before`, `after`, `q`, `to` |
| `GET/POST /api/tx` | transmisión APRS: `{"action":"message\|status\|position\|via\|auto_ack",…}` (ver sección Transmitir) |
| `GET /api/stations` | estaciones con posición, ruta y rastro; con `boot=…&after=N`, solo las que han cambiado |
| `GET/POST /api/radio` | TK-780: `{"action":"channel\|monitor\|scan",…}` |
| `GET/POST /api/direwolf` | `{"action":"start\|stop\|restart\|apply","options":{…}}` |
| `GET /api/stats` | estadísticas: `hours` (máx. 720); con `call=…`, nivel de audio por hora de esa estación |
| `GET /api/far?hours=&direct=1` | estaciones más lejanas oídas por radio |
| `GET /api/stats?hours=&src=EA1ABC,EA1XYZ-7` | nivel de audio de los paquetes de esas estaciones, separado por quién los transmitió |
| `GET /api/coverage?hours=&digi=1` | zonas oídas en directo y alcance por rumbo; con `digi=1`, también lo oído solo por digipeater |
| `GET/POST /api/notify`, `/api/book`, `POST /api/backup` | avisos, agenda y copia de seguridad |
| `GET /api/network`, `/api/audio`, `/stream` | interfaz, audio, MP3 en directo |

## Notas sobre APRS

- `[rx>ig]` (lo que subimos a APRS-IS) es copia de algo ya oído por radio: solo suma en «subidos». `[ig>tx]` es lo que
  llega de APRS-IS; queda en el fichero de log, pero no en la base de datos salvo `[history] igate_raw = yes`.
  Lo que llega por Internet (de APRS-IS o retransmitido por un IGate) se conserva `[history] internet_days` (7) días, salvo los mensajes de esta estación y los
  que también se oyeron por radio sin IGate.
- Los paquetes **de tercero** (`}`) que reenvía un IGate se atribuyen a la estación **interior**, no al IGate.
  El IGate aparece como pasarela en la ruta («recibido de Internet por el IGate X»).
- `[0H]` de Direwolf (copia digipeada por nuestra estación) y `[0L]` (transmitido por nosotros) no
  actualizan el mapa; las definiciones de telemetría (`PARM.`, `UNIT.`, `EQNS.`, `BITS.`) no son mensajes.

## Avisos

Se configuran en la pestaña **Avisos**. Los secretos (token de Telegram y clave de los avisos del navegador) se guardan en
`notify.json`, legible solo por root, y no salen por la web.

- **Telegram**: el asistente guía por BotFather, comprueba el token y vincula la conversación con un código de un solo uso.
- **Órdenes del bot** (`/ayuda`): `/mensajes`, `/alerta EA1ABC`, `/alertas`, `/enviar`, `/donde`, `/oidas`, `/lejanas`, `/estado` y
  `/silencio`. También entiende frases («avísame si llegan mensajes de EA1ABC») y contestar a un aviso responde a esa
  estación. Los envíos piden confirmación y respetan los límites de `[tx]`. Solo se atiende a la conversación vinculada.
- **Invitados**: otra estación puede consultar el mapa, los mensajes, el histórico, las estadísticas, el audio y el log de Direwolf, sin ver ni
  tocar la configuración; solo puede enviarse mensajes a sí misma, con los
  límites de `[guests]` (por indicativo, sumando accesos). Por Telegram entra con un enlace de un solo uso (`/invitar EA1ABC`);
  por la web, con su indicativo y una contraseña generada en **Avisos**. `/usuarios` los lista.
- **Navegador**: necesita entrar por **HTTPS** con un certificado válido y el paquete `python3-cryptography`. La Pi solo
  hace conexiones salientes al servicio de avisos del navegador (Google, Mozilla, Apple o Microsoft) y el contenido va
  cifrado de extremo a extremo. En iPhone hay que instalar antes la página en la pantalla de inicio.
- `[notify] dx_km`: distancia para avisar de una estación oída directamente. Los digipeaters vigilados y su plazo se
  calculan con lo oído en los últimos 7 días.

## Copias de seguridad

Cada `[backup] days` (7) días se guarda un `.tar.gz` comprobado en `[backup] dir` (por omisión `<data>/backups`) y se conservan
los `keep` (4) últimos. Contiene contraseñas. Restaurar: parar el servicio, extraer `history.db` y los `.json` en `/var/lib/rfnetd`
(borrando `history.db-wal` y `history.db-shm`) y `rfnetd.conf` en `/etc/rfnetd`, y arrancar.

## Pruebas

```bash
python3 -m unittest discover tests     # sin hardware: radio simulada con un pty
```

## Transmitir APRS

Con `[tx] enabled = yes` y `[web] password`, la pestaña **Mensajes** permite enviar:

- **Mensajes** a una estación (hasta 67 caracteres, sin acentos ni `{ | ~`): llevan número de mensaje, se
  reintentan según `retry_seconds` y se marcan como entregado (ack), rechazado o sin confirmación.
  Los destinos `BLN…`/`NWS…` se envían una vez, sin ack.
- **Estado** y **posición fija** (la de `[station]`), de un solo disparo.

En la web se elige la **vía**: radio, Internet o ambas. Por Internet se usa el puerto de solo envío de APRS-IS (HTTP 8080)
con `IGSERVER` e `IGLOGIN` del `base_conf`, sin tocar la sesión de Direwolf; se desactiva con `aprsis = no`. Cada mensaje
muestra hasta dónde llegó: transmitido, repetido por un digipeater, subido a APRS-IS y confirmado.

Cada envío queda en el histórico. Por radio no se transmite si no hay indicativo propio,
si la radio no está en `require_freq` ni en un canal de `allow_channels` (por nombre, p. ej. `DATA`), está en scan o desconectada, si se supera `max_per_hour` o si no pasa
`min_interval`. Con `auto_ack = yes` también se confirman los mensajes recibidos para esta estación.
Los envíos pendientes se pierden si se reinicia el servicio (quedan marcados como fallidos).

## Limitaciones

Telemetría y meteorología se muestran como comentario; no hay mensajes multitrama ni cifrado;
el mapa necesita Internet en el navegador; Squelch y Scan de la radio solo se conocen tras conmutarlos
(la radio no los informa).
