"""Browser alerts: encryption, signing, endpoint safety, routes and delivery."""

import http.server
import json
import struct
import threading

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from local_calendar import db, notifications, web, webpush
from local_calendar.webpush import b64url_decode, b64url_encode

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


class Browser:
    """The receiving side of RFC 8291, as a browser implements it."""

    def __init__(self):
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint)
        self.auth = b"0123456789abcdef"

    def subscription(self, endpoint=FCM):
        return {"endpoint": endpoint,
                "keys": {"p256dh": b64url_encode(self.public), "auth": b64url_encode(self.auth)}}

    def decrypt(self, body: bytes) -> bytes:
        salt, (rs, idlen) = body[:16], struct.unpack("!IB", body[16:21])
        sender_public, ciphertext = body[21:21 + idlen], body[21 + idlen:]
        assert rs == 4096 and len(ciphertext) <= rs
        shared = self.private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), sender_public))
        ikm = webpush._hkdf(self.auth, shared, b"WebPush: info\x00" + self.public + sender_public, 32)
        cek = webpush._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = webpush._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
        padded = AESGCM(cek).decrypt(nonce, ciphertext, None)
        assert padded.endswith(b"\x02")
        return padded[:-1]


@pytest.fixture
def keys(monkeypatch):
    public, private = webpush.generate_keys()
    monkeypatch.setenv(webpush.PUBLIC_KEY_ENV, public)
    monkeypatch.setenv(webpush.PRIVATE_KEY_ENV, private)
    monkeypatch.setenv(webpush.SUBJECT_ENV, "mailto:test@example.com")
    return public, private


# --- endpoint safety ---------------------------------------------------------

@pytest.mark.parametrize("endpoint", [
    FCM,
    "https://updates.push.services.mozilla.com/wpush/v2/x",
    "https://web.push.apple.com/QAbc",
    "https://wns2-par02p.notify.windows.com/w/?token=x",
])
def test_real_push_services_are_allowed(endpoint):
    assert webpush.is_allowed_endpoint(endpoint)


@pytest.mark.parametrize("endpoint", [
    "http://fcm.googleapis.com/fcm/send/x",          # not https
    "https://fcm.googleapis.com:8443/fcm/send/x",    # odd port
    "https://user:pw@fcm.googleapis.com/x",          # credentials
    "https://fcm.googleapis.com.evil.example/x",     # lookalike host
    "https://notify.windows.com/x",                  # bare suffix
    "https://192.168.0.1/x",
    "https://localhost/x",
    "https://[::1]/x",
    "not a url",
    "",
])
def test_anything_else_is_refused(endpoint):
    assert not webpush.is_allowed_endpoint(endpoint)


def test_subscription_keys_are_checked():
    good = Browser().subscription()
    assert webpush.parse_subscription(good).endpoint == FCM
    for bad in (
        None, [], {"endpoint": FCM},
        {**good, "endpoint": "https://192.168.0.1/x"},
        {**good, "keys": {"p256dh": good["keys"]["p256dh"][:-4], "auth": good["keys"]["auth"]}},
        {**good, "keys": {"p256dh": good["keys"]["p256dh"], "auth": "AAAA"}},
        {**good, "keys": {"p256dh": "!!!", "auth": good["keys"]["auth"]}},
    ):
        with pytest.raises(webpush.InvalidSubscription):
            webpush.parse_subscription(bad)


# --- crypto -------------------------------------------------------------------

def test_a_browser_can_decrypt_what_we_send():
    browser = Browser()
    sub = webpush.parse_subscription(browser.subscription())
    message = json.dumps({"title": "Big Thief — Charlotte"}).encode()

    body = webpush.encrypt(message, sub.p256dh, sub.auth)

    assert browser.decrypt(body) == message
    # A fresh sender key and salt every time: two sends never look alike.
    assert webpush.encrypt(message, sub.p256dh, sub.auth)[:16] != body[:16]


def test_oversized_payloads_are_refused():
    sub = webpush.parse_subscription(Browser().subscription())
    with pytest.raises(ValueError):
        webpush.encrypt(b"x" * (webpush.MAX_PAYLOAD_BYTES + 1), sub.p256dh, sub.auth)


def test_vapid_header_is_a_valid_es256_token_for_the_push_service(keys):
    public, private = keys
    header = webpush.vapid_authorization(FCM, public, private, "mailto:test@example.com", now=1000)

    token = header.removeprefix("vapid t=").split(", k=")[0]
    assert header.endswith(f", k={public}")
    verifier = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(public))
    claims = jwt.decode(token, verifier, algorithms=["ES256"], audience="https://fcm.googleapis.com",
                        options={"verify_exp": False})
    assert claims == {"aud": "https://fcm.googleapis.com", "exp": 1000 + 12 * 3600,
                      "sub": "mailto:test@example.com"}


# --- sending -------------------------------------------------------------------

class _PushService(http.server.BaseHTTPRequestHandler):
    received: list = []
    status = 201

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.headers, body))  # case-insensitive, like HTTP
        self.send_response(type(self).status)
        self.end_headers()

    def log_message(self, *_args):
        pass


@pytest.fixture
def push_service(monkeypatch):
    """A local stand-in for FCM. The allow-list is relaxed for this test only."""
    _PushService.received = []
    _PushService.status = 201
    server = http.server.HTTPServer(("127.0.0.1", 0), _PushService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(webpush, "is_allowed_endpoint", lambda _endpoint: True)
    yield f"http://127.0.0.1:{server.server_port}/push/1", _PushService
    server.shutdown()


@pytest.fixture
def conn(tmp_path):
    with db.session(tmp_path / "calendar.db") as connection:
        yield connection


def test_send_delivers_an_encrypted_signed_message(keys, push_service, conn):
    endpoint, service = push_service
    browser = Browser()
    webpush.save_subscription(conn, webpush.parse_subscription(browser.subscription(endpoint)))

    counts = webpush.send_all(conn, {"title": "LoCal", "body": "hi"}, urgency="high")

    assert counts == {"sent": 1, "gone": 0, "failed": 0}
    headers, body = service.received[0]
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["TTL"] == str(webpush.TTL_SECONDS) and headers["Urgency"] == "high"
    assert headers["Authorization"].startswith("vapid t=")
    assert json.loads(browser.decrypt(body)) == {"title": "LoCal", "body": "hi"}


def test_a_gone_browser_is_forgotten_and_a_failing_one_kept(keys, push_service, conn):
    endpoint, service = push_service
    webpush.save_subscription(conn, webpush.parse_subscription(Browser().subscription(endpoint)))

    service.status = 500
    assert webpush.send_all(conn, {"title": "x"})["failed"] == 1
    assert len(webpush.subscriptions(conn)) == 1

    service.status = 410
    assert webpush.send_all(conn, {"title": "x"})["gone"] == 1
    assert webpush.subscriptions(conn) == []


def test_redirects_are_not_followed(keys, push_service, conn):
    endpoint, service = push_service
    service.status = 307
    sub = webpush.parse_subscription(Browser().subscription(endpoint))
    assert webpush.send(sub, {"title": "x"}) == webpush.FAILED
    assert len(service.received) == 1


def test_without_keys_nothing_is_sent(monkeypatch, conn):
    monkeypatch.delenv(webpush.PUBLIC_KEY_ENV, raising=False)
    sub = webpush.parse_subscription(Browser().subscription())
    assert webpush.send(sub, {"title": "x"}) == webpush.FAILED


# --- alert delivery --------------------------------------------------------------

def _queue(conn, ticket_url="https://tickets.example/1"):
    conn.execute("INSERT INTO web_source (name,url,source_type,notify,added_at) "
                 "VALUES ('Big Thief','https://bigthief.example','performer',1,'2026-01-01')")
    notifications.enqueue(conn, 1, "ev-1", "h1", "new", "Big Thief", "2027-03-03 · The Fillmore",
                          ticket_url)


def test_alerts_go_to_subscribed_browsers_with_a_ticket_link(keys, push_service, conn, monkeypatch):
    endpoint, service = push_service
    monkeypatch.delenv(notifications.NTFY_URL_ENV, raising=False)
    monkeypatch.setattr(notifications, "_send_macos", lambda _row: pytest.fail("browser took it"))
    browser = Browser()
    webpush.save_subscription(conn, webpush.parse_subscription(browser.subscription(endpoint)))
    _queue(conn)

    assert notifications.deliver_pending(conn) == 1
    assert json.loads(browser.decrypt(service.received[0][1])) == {
        "title": "Big Thief", "body": "2027-03-03 · The Fillmore",
        "url": "https://tickets.example/1", "tag": "alert-1-ev-1", "kind": "new"}


def test_ntfy_still_gets_alerts_alongside_browsers(keys, push_service, conn, monkeypatch):
    endpoint, service = push_service
    monkeypatch.setenv(notifications.NTFY_URL_ENV, "http://ntfy.invalid/topic")
    sent = []
    monkeypatch.setattr(notifications, "_send_ntfy", lambda row: sent.append(row) or False)
    webpush.save_subscription(conn, webpush.parse_subscription(Browser().subscription(endpoint)))
    _queue(conn)

    # ntfy failed but the browser got it: delivered, not retried.
    assert notifications.deliver_pending(conn) == 1
    assert len(sent) == 1 and len(service.received) == 1


def test_a_browser_failure_keeps_the_alert_queued_when_nothing_else_took_it(
        keys, push_service, conn, monkeypatch):
    endpoint, service = push_service
    service.status = 503
    monkeypatch.delenv(notifications.NTFY_URL_ENV, raising=False)
    webpush.save_subscription(conn, webpush.parse_subscription(Browser().subscription(endpoint)))
    _queue(conn)

    assert notifications.deliver_pending(conn) == 0


def test_only_web_links_become_the_tap_target():
    row = {"title": "t", "body": "b", "ticket_url": "javascript:alert(1)"}
    assert "url" not in notifications.web_push_payload(row)


# --- routes ------------------------------------------------------------------------

@pytest.fixture
def client(keys, tmp_path, monkeypatch):
    monkeypatch.setitem(web.app.config, "DB", str(tmp_path / "calendar.db"))
    return web.app.test_client()


def _stored(tmp_path):
    with db.session(tmp_path / "calendar.db") as connection:
        return [sub.endpoint for sub in webpush.subscriptions(connection)]


def test_settings_page_offers_alerts_with_the_public_key(client, keys):
    page = client.get("/settings")
    assert b"Alerts on this device" in page.data
    assert f'data-key="{keys[0]}"'.encode() in page.data


def test_settings_page_explains_when_keys_are_missing(client, monkeypatch):
    monkeypatch.delenv(webpush.PUBLIC_KEY_ENV)
    page = client.get("/settings")
    assert b"aren't set up on this server" in page.data and b"data-key" not in page.data


def test_subscribe_and_unsubscribe(client, tmp_path):
    sub = Browser().subscription()
    assert client.post("/push/web/subscribe", json=sub).status_code == 200
    assert client.post("/push/web/subscribe", json=sub).status_code == 200  # idempotent
    assert _stored(tmp_path) == [FCM]

    assert client.post("/push/web/unsubscribe", json={"endpoint": FCM}).get_json()["removed"]
    assert _stored(tmp_path) == []


def test_subscribe_refuses_unsafe_or_cross_site_requests(client, tmp_path, monkeypatch):
    sub = Browser().subscription()
    assert client.post("/push/web/subscribe",
                       json={**sub, "endpoint": "https://192.168.0.1/x"}).status_code == 400
    assert client.post("/push/web/subscribe", data=json.dumps(sub)).status_code == 400  # not JSON
    assert client.post("/push/web/subscribe", json=sub,
                       headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    monkeypatch.delenv(webpush.PRIVATE_KEY_ENV)
    assert client.post("/push/web/subscribe", json=sub).status_code == 503
    assert _stored(tmp_path) == []


def test_test_send_goes_only_to_the_asking_browser(client, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(webpush, "send", lambda sub, payload, urgency="normal":
                        sent.append(sub.endpoint) or webpush.SENT)
    other = "https://fcm.googleapis.com/fcm/send/other"
    client.post("/push/web/subscribe", json=Browser().subscription())
    client.post("/push/web/subscribe", json=Browser().subscription(other))

    assert client.post("/push/web/test", json={"endpoint": FCM}).status_code == 200
    assert sent == [FCM]
    assert client.post("/push/web/test",
                       json={"endpoint": "https://fcm.googleapis.com/x"}).status_code == 404
