"""Browser push (Web Push): alerts shown by the installed LoCal web app.

A browser that turns notifications on in Settings registers a *subscription*:
an endpoint URL at its vendor's push service plus two keys. Sending means
encrypting the message for that browser (RFC 8291, ``aes128gcm``) and POSTing
it to the endpoint, signed with this server's VAPID key (RFC 8292) so the push
service knows which server the subscription belongs to.

Written against ``cryptography`` and ``PyJWT``, which LoCal already depends on,
rather than pulling in pywebpush and its HTTP stacks.

Configuration (operator environment, never per tenant; the keys only identify
this server, while each tenant's subscriptions live in its own database):

* ``VAPID_PUBLIC_KEY``  base64url, uncompressed P-256 point (65 bytes)
* ``VAPID_PRIVATE_KEY`` base64url, the 32-byte private scalar
* ``VAPID_SUBJECT``     ``mailto:`` or ``https:`` contact for the push service
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

PUBLIC_KEY_ENV = "VAPID_PUBLIC_KEY"
PRIVATE_KEY_ENV = "VAPID_PRIVATE_KEY"
SUBJECT_ENV = "VAPID_SUBJECT"
DEFAULT_SUBJECT = "mailto:local-calendar@localhost"

# How long the push service keeps trying a phone that is offline. A tour-date
# alert is still worth having a day late.
TTL_SECONDS = 24 * 60 * 60
TIMEOUT_SECONDS = 10
RECORD_SIZE = 4096
# Push services cap the encrypted body at 4096 bytes; 86 go to the header,
# 17 to the delimiter and tag. Leave room rather than run up to the edge.
MAX_PAYLOAD_BYTES = 3800

# Sending POSTs to whatever endpoint a browser registered, from a server on a
# home network. Only the real push services are accepted, over HTTPS on the
# default port, checked at registration and again at send time. Anything else
# (a LAN address, localhost, an arbitrary host) would turn alert delivery into
# a request-forgery tool against the box's own network.
PUSH_SERVICE_HOSTS = frozenset({
    "fcm.googleapis.com",                  # Chrome, Edge on Android, Brave, Samsung Internet
    "updates.push.services.mozilla.com",   # Firefox
    "web.push.apple.com",                  # Safari, iOS home-screen web apps
})
PUSH_SERVICE_SUFFIXES = (".notify.windows.com",)  # Edge on Windows (WNS)


def is_allowed_endpoint(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    if url.scheme != "https" or port is not None or url.username or url.password:
        return False
    host = (url.hostname or "").lower()
    return host in PUSH_SERVICE_HOSTS or any(
        host.endswith(suffix) and len(host) > len(suffix) for suffix in PUSH_SERVICE_SUFFIXES)


def b64url_decode(value: str) -> bytes:
    value = value.strip()
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Subscription:
    endpoint: str
    p256dh: str
    auth: str


class InvalidSubscription(ValueError):
    """A browser sent a subscription we will not store or send to."""


def parse_subscription(data) -> Subscription:
    """Validate a browser's ``PushSubscription.toJSON()``."""
    if not isinstance(data, dict):
        raise InvalidSubscription("expected a JSON object")
    endpoint = data.get("endpoint")
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not isinstance(endpoint, str) or len(endpoint) > 1024 or not is_allowed_endpoint(endpoint):
        raise InvalidSubscription("not a recognised push service")
    if not isinstance(p256dh, str) or not isinstance(auth, str):
        raise InvalidSubscription("missing keys")
    try:
        point, secret = b64url_decode(p256dh), b64url_decode(auth)
    except (ValueError, TypeError):
        raise InvalidSubscription("keys are not base64url") from None
    if len(point) != 65 or point[0] != 4 or len(secret) != 16:
        raise InvalidSubscription("keys have the wrong length")
    return Subscription(endpoint, p256dh, auth)


# --- keys --------------------------------------------------------------------

def configured() -> bool:
    return bool(os.getenv(PUBLIC_KEY_ENV) and os.getenv(PRIVATE_KEY_ENV))


def public_key() -> str | None:
    return os.getenv(PUBLIC_KEY_ENV) or None


def generate_keys() -> tuple[str, str]:
    """A new VAPID key pair as (public, private), both base64url."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return b64url_encode(public), b64url_encode(private.private_numbers().private_value.to_bytes(32, "big"))


def _vapid_private_key(value: str):
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec.derive_private_key(int.from_bytes(b64url_decode(value), "big"), ec.SECP256R1())


def vapid_authorization(endpoint: str, public: str, private: str, subject: str,
                        now: float | None = None) -> str:
    """The ``Authorization`` header: a short-lived ES256 JWT for this push service."""
    import jwt

    url = urlsplit(endpoint)
    claims = {
        "aud": f"{url.scheme}://{url.netloc}",
        "exp": int((now or time.time()) + 12 * 60 * 60),
        "sub": subject,
    }
    token = jwt.encode(claims, _vapid_private_key(private), algorithm="ES256")
    return f"vapid t={token}, k={public}"


# --- encryption (RFC 8291 over RFC 8188 aes128gcm) ------------------------------

def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(plaintext: bytes, p256dh: str, auth: str,
            sender_private=None, salt: bytes | None = None) -> bytes:
    """Encrypt one message for one browser. Returns the full request body."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    if len(plaintext) > MAX_PAYLOAD_BYTES:
        raise ValueError("push payload too large")
    ua_public = b64url_decode(p256dh)
    auth_secret = b64url_decode(auth)
    sender_private = sender_private or ec.generate_private_key(ec.SECP256R1())
    as_public = sender_private.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint)
    shared = sender_private.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public))

    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    # One record: the message, then 0x02 to mark it as the last one.
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public
    return header + ciphertext


# --- sending -------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The endpoint was checked; a redirect would send us somewhere that wasn't."""

    def redirect_request(self, *_args, **_kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)

# Outcomes of one send.
SENT, GONE, FAILED = "sent", "gone", "failed"


def send(subscription: Subscription, payload: dict, urgency: str = "normal",
         ttl: int = TTL_SECONDS) -> str:
    """Deliver one payload to one browser: SENT, GONE (forget it) or FAILED (retry)."""
    if not configured() or not is_allowed_endpoint(subscription.endpoint):
        return FAILED
    body = encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                   subscription.p256dh, subscription.auth)
    request = urllib.request.Request(
        subscription.endpoint, data=body, method="POST", headers={
            "Authorization": vapid_authorization(
                subscription.endpoint, os.environ[PUBLIC_KEY_ENV], os.environ[PRIVATE_KEY_ENV],
                os.getenv(SUBJECT_ENV) or DEFAULT_SUBJECT),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(ttl),
            "Urgency": urgency,
        })
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return SENT if 200 <= response.status < 300 else FAILED
    except urllib.error.HTTPError as exc:
        # 404/410: the browser unsubscribed or the app was uninstalled.
        return GONE if exc.code in (404, 410) else FAILED
    except (urllib.error.URLError, TimeoutError, OSError):
        return FAILED


# --- storage (in the tenant's own database) ------------------------------------

def save_subscription(conn: sqlite3.Connection, sub: Subscription, user_agent: str = "") -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    conn.execute(
        "INSERT INTO push_subscription (endpoint,p256dh,auth,user_agent,created_at,last_seen_at) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET "
        "p256dh=excluded.p256dh, auth=excluded.auth, user_agent=excluded.user_agent, "
        "last_seen_at=excluded.last_seen_at",
        (sub.endpoint, sub.p256dh, sub.auth, user_agent[:300], now, now))


def delete_subscription(conn: sqlite3.Connection, endpoint: str) -> bool:
    return bool(conn.execute("DELETE FROM push_subscription WHERE endpoint=?", (endpoint,)).rowcount)


def subscriptions(conn: sqlite3.Connection, endpoint: str | None = None) -> list[Subscription]:
    try:
        rows = conn.execute(
            "SELECT endpoint,p256dh,auth FROM push_subscription"
            + (" WHERE endpoint=?" if endpoint else "") + " ORDER BY id",
            (endpoint,) if endpoint else ()).fetchall()
    except sqlite3.OperationalError:
        return []  # a database from before this table existed
    return [Subscription(row[0], row[1], row[2]) for row in rows]


def send_all(conn: sqlite3.Connection, payload: dict, urgency: str = "normal",
             endpoint: str | None = None) -> dict[str, int]:
    """Send to every subscription (or one), forgetting those the service says are gone."""
    counts = {SENT: 0, GONE: 0, FAILED: 0}
    for sub in subscriptions(conn, endpoint):
        outcome = send(sub, payload, urgency)
        counts[outcome] += 1
        if outcome == GONE:
            delete_subscription(conn, sub.endpoint)
    return counts
