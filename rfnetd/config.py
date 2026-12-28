"""Carga de rfnetd.conf (INI)."""
import configparser
import shlex

DEFAULTS = """
[station]
callsign = N0CALL
lat = 0.0
lon = 0.0

[direwolf]
enabled = yes
cmd = direwolf -t 0 -c /etc/direwolf.conf
user =
kiss_host = 127.0.0.1
kiss_port = 8001
ready_timeout = 30
# Si se indica, rfnetd genera la configuración efectiva a partir de este fichero + las
# opciones editables desde la web; usar {conf} en cmd. El fichero base no se modifica.
base_conf =
# Dispositivo ALSA de captura para Direwolf (p. ej. rf_cap, un dsnoop, para poder escuchar a la vez).
# Vacío = el que ponga el fichero base. La salida (TX) no se toca.
audio_in =
# Vigila el puerto serie del PTT (línea «PTT /dev/...» del fichero de Direwolf): avisa y bloquea la
# transmisión desde la web si el adaptador USB se ha desconectado, y con ptt_autorestart reinicia
# Direwolf cuando el puerto vuelve (como mucho una vez cada 2 minutos).
ptt_watch = yes
ptt_autorestart = yes
# Vigilancia de silencio RX: si Direwolf no decodifica ninguna trama RECIBIDA POR RADIO (no cuentan
# APRS-IS ni las propias) durante estos minutos, se reinicia (se queda colgado sin dar error).
# El plazo cuenta desde el último arranque, así que como mucho se reinicia una vez por plazo.
# 0 = desactivado. Ponlo por encima del mayor silencio normal de tu canal.
rx_watchdog_minutes = 30
# Nivel de audio recomendado; fuera de él se avisa en Eventos (una vez al día por estación)
level_low = 10
level_high = 110

[tncattach]
enabled = yes
cmd = tncattach -T -H 127.0.0.1 -P 8001 --mtu 250 --noipv6 --ipv4 44.0.0.2/24 -v
ready_timeout = 20

[network]
interface = tnc0
disable_ipv6 = yes
post_up =

[capture]
enabled = yes
cmd = tcpdump -l -nn -tttt -i {interface}

[radio]
enabled = no
port = /dev/ttyUSB0
command_timeout_ms = 500
channel_delay_ms = 250
poll_ms = 500
reconnect_delay_ms = 3000
# Un canal por línea, en el orden de la radio (el primero es el canal 0): NOMBRE | MHz
channels =

[tx]
# Transmisión APRS (mensajes, estado, posición) por el puerto KISS de Direwolf. Exige [web] password.
enabled = no
tocall = APZRFN
path = WIDE1-1
# Segundos mínimos entre transmisiones y tope por hora (protege de bucles y abusos)
min_interval = 5
max_per_hour = 30
# Espera antes de cada reintento de un mensaje sin ack (3 valores = 3 reintentos)
retry_seconds = 30, 60, 120
# Solo transmite si la radio controlada está en esta frecuencia (MHz); 0 = no comprobar
# Envío directo a APRS-IS (se elige en la web): usa IGSERVER e IGLOGIN de base_conf y el puerto de solo envío
aprsis = yes
aprsis_port = 8080
require_freq = 0
# Canales de la radio (por NOMBRE, separados por comas) en los que TAMBIÉN se permite transmitir además de
# require_freq; p. ej. DATA si lo usas como canal de datos privado. Se compara el nombre, no la frecuencia.
allow_channels =
# Responder con ack a los mensajes recibidos para esta estación
auto_ack = no
# Símbolo de la posición manual: tabla + código (/- = casa)
symbol = /-

[audio]
enabled = no
device = default
rate = 22050
bitrate = 32
idle_stop_seconds = 5

[web]
bind = 0.0.0.0
port = 8088
user = admin
# Sin contraseña la web es solo de lectura y no hay audio ni control de la radio/Direwolf
password =

[logs]
dir = /var/log/rfnetd
buffer_lines = 2000
max_bytes = 5000000
backups = 3

[history]
# Días que se conservan logs y eventos (los mensajes APRS se guardan siempre)
days = 30
# Tope de líneas en bruto (tcpdump puede generar muchas)
max_raw_rows = 1000000
# Guardar también lo que baja de APRS-IS ([ig>tx]); siempre queda en el fichero de log
igate_raw = no
# Días que se conserva lo que llega por Internet (de APRS-IS o retransmitido por un IGate): posiciones, eventos,
# líneas en bruto y mensajes ajenos
internet_days = 7
# Guardar en una sola fila todas las líneas que Direwolf escribe por paquete
group_direwolf = yes

[notify]
# Avisa cuando se oye DIRECTAMENTE (sin digipeaters) una estación a esta distancia o más, en km (0 = no avisar)
dx_km = 200
# Dirección de contacto que se envía a los servicios de avisos de los navegadores (lo exige el estándar)
contact = mailto:admin@example.com

[guests]
# Invitados del bot de Telegram: solo ven su indicativo y solo se envían mensajes a sí mismos. Límites de envío de cada
# uno, segundos mínimos entre envíos y tope por hora de todos juntos (cuentan además para [tx] max_per_hour)
per_hour = 3
per_day = 10
min_interval = 120
total_per_hour = 6

[backup]
# Copia de la base de datos, la configuración y los ajustes. dir vacío = <data>/backups; mejor en otro disco
enabled = yes
days = 7
keep = 4
dir =

[data]
dir = /var/lib/rfnetd
max_age_hours = 48
track_points = 50
"""


class Config:
    def __init__(self, path=None):
        self.cp = configparser.ConfigParser(interpolation=None)
        self.cp.read_string(DEFAULTS)
        if path:
            if not self.cp.read(path):
                raise FileNotFoundError(path)

    def get(self, section, key):
        return self.cp.get(section, key).strip()

    def int(self, section, key):
        return self.cp.getint(section, key)

    def float(self, section, key):
        return self.cp.getfloat(section, key)

    def bool(self, section, key):
        return self.cp.getboolean(section, key)

    def argv(self, section, key="cmd"):
        iface = self.get("network", "interface")
        return shlex.split(self.get(section, key).replace("{interface}", iface))

    def commands(self, section, key):
        """Valor multilínea -> lista de argv, ignorando vacías y #comentarios."""
        out = []
        for line in self.get(section, key).splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                out.append(shlex.split(line.replace("{interface}", self.get("network", "interface"))))
        return out
