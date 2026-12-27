"""Web Push: avisos cifrados al navegador aunque la página esté cerrada (RFC 8291, 8188 y 8292).

Necesita python3-cryptography; sin él, el resto del servicio funciona igual.
"""
import base64
import json
import os
import re
import struct
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

# Servicios de los navegadores: no se envía nada a otras direcciones aunque las mande un cliente
HOSTS_RE = re.compile(r"(^|\.)(fcm\.googleapis\.com|push\.services\.mozilla\.com|push\.apple\.com|notify\.windows\.com)$")


class Gone(Exception):
    """La suscripción ya no existe (el usuario la quitó o desinstaló la aplicación)."""


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def raw_public(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


def key_to_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def key_from_pem(pem):
    return serialization.load_pem_private_key(pem.encode(), None)


def check_subscription(sub):
    """Valida lo que manda el navegador -> {"endpoint", "p256dh", "auth"}."""
    url = str(sub.get("endpoint", ""))
    u = urlparse(url)
    if u.scheme != "https" or not HOSTS_RE.search(u.hostname or "") or len(url) > 1000:
        raise ValueError("servicio de avisos del navegador no reconocido")
    keys = sub.get("keys") or {}
    out = {"endpoint": url, "p256dh": str(keys.get("p256dh", "")), "auth": str(keys.get("auth", ""))}
    if len(unb64(out["p256dh"])) != 65 or len(unb64(out["auth"])) != 16:
        raise ValueError("claves de suscripción no válidas")
    return out


def _hkdf(salt, ikm, info, n):
    return HKDF(hashes.SHA256(), n, salt, info).derive(ikm)


def encrypt(data, p256dh, auth, key=None, salt=None):
    """Cuerpo «aes128gcm» que solo puede leer el navegador suscrito."""
    key, salt, ua = key or new_key(), salt or os.urandom(16), unb64(p256dh)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua))
    mine = raw_public(key)
    ikm = _hkdf(unb64(auth), shared, b"WebPush: info\0" + ua + mine, 32)
    cek, nonce = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\0", 16), _hkdf(salt, ikm, b"Content-Encoding: nonce\0", 12)
    return salt + struct.pack("!IB", 4096, len(mine)) + mine + AESGCM(cek).encrypt(nonce, data + b"\x02", None)


def vapid_header(endpoint, key, contact, now=None):
    u = urlparse(endpoint)
    claims = {"aud": "%s://%s" % (u.scheme, u.netloc), "exp": int(now or time.time()) + 43200, "sub": contact}
    part = b64(b'{"typ":"JWT","alg":"ES256"}') + "." + b64(json.dumps(claims).encode())
    r, s = decode_dss_signature(key.sign(part.encode(), ec.ECDSA(hashes.SHA256())))
    return "vapid t=%s.%s, k=%s" % (part, b64(r.to_bytes(32, "big") + s.to_bytes(32, "big")), b64(raw_public(key)))


def send(sub, payload, key, contact, ttl=86400):
    req = urllib.request.Request(sub["endpoint"], encrypt(json.dumps(payload).encode(), sub["p256dh"], sub["auth"]), {
        "Authorization": vapid_header(sub["endpoint"], key, contact), "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream", "TTL": str(ttl), "Urgency": "high"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise Gone()
        raise OSError("el servicio de avisos respondió HTTP %d" % e.code)
