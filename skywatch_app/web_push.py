"""Private, opt-in Web Push for supported browser push services."""

import base64
import binascii
import http.client
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import stat
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit, urlunsplit

import certifi

CONTACT = "https://github.com/kartikmandar/skywatch"
PAYLOAD = b'{"title":"Sky Watch","body":"Open Sky Watch to review the latest weather.","url":"/#tonight"}'
CONNECT_TIMEOUT = 5
IO_TIMEOUT = 5
KEY_FILENAME = "push-vapid.sqlite3"

_PROVIDER_PATHS = {
    "fcm.googleapis.com": ("/wp/", "/fcm/send/"),
    "updates.push.services.mozilla.com": ("/wpush/v1/", "/wpush/v2/"),
}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ADDRESS_RESOLVERS = BoundedSemaphore(2)
_PUBLIC_IPV6 = ipaddress.IPv6Network("2000::/3")
_PROVIDER_REASONS = frozenset({
    "BadAuthorizationHeader", "BadJwtToken", "BadPath", "BadTtl", "BadUrgency",
    "BadVapidPublicKey", "BadWebPushRequest", "BadWebPushTopic", "IdleTimeout",
    "InternalServerError", "MethodNotAllowed", "PayloadTooLarge", "ServiceUnavailable",
    "Shutdown", "TooManyRequests", "VapidPkHashMismatch",
})


class PushUnavailable(RuntimeError):
    """The browser push option cannot be used on this installation."""


class _AddressPolicyError(ValueError):
    """Resolved peer addresses failed the public address policy."""


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    retry_after_seconds: int | None = None
    http_status: int | None = None
    reason: str | None = None


def _crypto():
    try:
        import http_ece
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from py_vapid import Vapid
    except ImportError as exc:
        raise PushUnavailable("Web Push requires the push install extra.") from exc
    return http_ece, serialization, ec, Vapid


def available():
    """Check whether the optional Web Push libraries are installed."""
    try:
        _crypto()
        return True
    except PushUnavailable:
        return False


def _ascii_url(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048
            or any(not 33 <= ord(char) <= 126 for char in value)
            or "\\" in value or "#" in value):
        raise ValueError("Invalid Web Push URL.")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("Invalid Web Push URL.") from None
    if parts.scheme != "https" or host is None or "@" in parts.netloc:
        raise ValueError("Web Push URLs must use HTTPS without credentials.")
    encoded_host = f"[{host}]" if ":" in host else host
    canonical_authority = f"{encoded_host}:{port}" if port is not None else encoded_host
    if parts.netloc.lower() != canonical_authority:
        raise ValueError("Invalid Web Push authority.")
    return parts, host, port


def _endpoint(value):
    parts, host, port = _ascii_url(value)
    if port not in (None, 443):
        raise ValueError("Web Push endpoints must use HTTPS port 443.")
    prefixes = _PROVIDER_PATHS.get(host)
    apple = (len(host) <= 253 and host.endswith(".push.apple.com")
             and all(_DNS_LABEL.fullmatch(label) for label in host.split(".")))
    if not prefixes and not apple:
        raise ValueError("Unsupported browser push provider.")
    if prefixes and not any(parts.path.startswith(prefix) and len(parts.path) > len(prefix) for prefix in prefixes):
        raise ValueError("Invalid browser push endpoint path.")
    if len(parts.path) < 2 or parts.path.startswith("//"):
        raise ValueError("Invalid browser push endpoint path.")
    return urlunsplit(("https", host, parts.path, parts.query, ""))


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(value, size):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,90}={0,2}", value):
        raise ValueError("Invalid browser push keys.")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise ValueError("Invalid browser push keys.") from None
    if len(raw) != size or value.rstrip("=") != _encode(raw):
        raise ValueError("Invalid browser push keys.")
    return raw


def _validate_topic(topic):
    if not isinstance(topic, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", topic):
        raise ValueError("Invalid Web Push topic.")
    try:
        raw = base64.b64decode(topic + "=" * (-len(topic) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        raise ValueError("Invalid Web Push topic.") from None
    if _encode(raw) != topic:
        raise ValueError("Invalid Web Push topic.")


def validate_subscription(subscription):
    """Return the canonical endpoint and browser keys, without network activity."""
    if not isinstance(subscription, dict) or not isinstance(subscription.get("keys"), dict):
        raise ValueError("Invalid browser push subscription.")
    endpoint = _endpoint(subscription.get("endpoint"))
    expiry = subscription.get("expirationTime")
    if expiry is not None and (type(expiry) not in (int, float) or not 0 <= expiry <= 8_640_000_000_000_000):
        raise ValueError("Invalid browser push expiration.")
    public = _decode(subscription["keys"].get("p256dh"), 65)
    auth = _decode(subscription["keys"].get("auth"), 16)
    if public[0] != 4:
        raise ValueError("Invalid browser push keys.")
    _, _, ec, _ = _crypto()
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public)
    except ValueError:
        raise ValueError("Invalid browser push keys.") from None
    canonical = {"endpoint": endpoint, "keys": {"p256dh": _encode(public), "auth": _encode(auth)}}
    if expiry is not None:
        canonical["expirationTime"] = expiry
    return canonical


def _read_key(path, *, create, serialization, ec):
    try:
        if create:
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
            raise PushUnavailable("Web Push key storage must be a private regular file.")

        connection_mode = "rw" if create else "ro"
        with closing(sqlite3.connect(path.absolute().as_uri() + f"?mode={connection_mode}", uri=True)) as db, db:
            if create:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS vapid (slot INTEGER PRIMARY KEY CHECK (slot=1), der BLOB)")
            elif db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vapid'").fetchone() is None:
                return None
            row = db.execute("SELECT der FROM vapid WHERE slot=1 AND length(der)<=512").fetchone()
            if row is not None:
                key = serialization.load_der_private_key(row[0], password=None)
                if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
                    raise ValueError("Invalid VAPID key type")
                return key
            if not create:
                return None
            key = ec.generate_private_key(ec.SECP256R1())
            der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            db.execute("INSERT INTO vapid VALUES (1, ?)", (der,))
            return key
    except (OSError, sqlite3.Error, TypeError, ValueError):
        raise PushUnavailable("Web Push key storage is unavailable.") from None


def _lookup(host, timeout):
    if not _ADDRESS_RESOLVERS.acquire(blocking=False):
        raise TimeoutError("Browser push DNS workers are busy.")
    answer = Queue(maxsize=1)

    def resolve():
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
            answer.put(addresses)
        except OSError as exc:
            answer.put(exc)
        finally:
            _ADDRESS_RESOLVERS.release()

    try:
        Thread(target=resolve, daemon=True).start()
    except RuntimeError as exc:
        _ADDRESS_RESOLVERS.release()
        raise TimeoutError("Browser push DNS is unavailable.") from exc
    try:
        result = answer.get(timeout=timeout)
    except Empty:
        raise TimeoutError("Browser push DNS timed out.") from None
    if isinstance(result, OSError):
        raise result
    return result


def _public_address(family, sockaddr):
    address = ipaddress.ip_address(sockaddr[0])
    if family == socket.AF_INET6:
        supported = (address.version == 6 and address in _PUBLIC_IPV6 and not address.sixtofour
                     and not address.teredo and len(sockaddr) == 4 and sockaddr[3] == 0)
    else:
        supported = family == socket.AF_INET and address.version == 4
    return supported and sockaddr[1] == 443 and address.is_global and not address.is_multicast


class _PushConnection(http.client.HTTPSConnection):
    def __init__(self, host):
        self._verified_tls = ssl.create_default_context(cafile=certifi.where())
        super().__init__(host, port=443, timeout=IO_TIMEOUT, context=self._verified_tls)

    def connect(self):
        # Connect only to a validated numeric address. TLS still authenticates the
        # provider hostname. There is no second DNS lookup, proxy or redirect.
        deadline = time.monotonic() + CONNECT_TIMEOUT
        answers = _lookup(self.host, CONNECT_TIMEOUT)
        addresses = list(dict.fromkeys((family, address) for family, _, _, _, address in answers))
        if not addresses:
            raise OSError("Browser push provider has no addresses.")
        if not all(_public_address(family, address) for family, address in addresses):
            raise _AddressPolicyError("Browser push provider resolved to a non-public address.")
        last_error = OSError("Browser push provider could not be reached.")
        for family, address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            peer = None
            try:
                peer = socket.socket(family, socket.SOCK_STREAM)
                peer.settimeout(remaining)
                peer.connect(address)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Browser push connection timed out.")
                peer.settimeout(remaining)
                self.sock = self._verified_tls.wrap_socket(peer, server_hostname=self.host)
                self.sock.settimeout(IO_TIMEOUT)
                return
            except OSError as exc:
                if peer is not None:
                    peer.close()
                last_error = exc
        raise last_error


def _post(endpoint, headers, body):
    parts = urlsplit(_endpoint(endpoint))
    request_target = parts.path + (f"?{parts.query}" if parts.query else "")
    with closing(_PushConnection(parts.hostname)) as connection:
        connection.request("POST", request_target, body=body, headers=headers)
        with closing(connection.getresponse()) as response:
            return response.status, response.getheader("Retry-After"), _provider_reason(response)


def _provider_reason(response):
    """Keep only recognized provider codes, never an arbitrary response body."""
    if not 400 <= response.status < 600:
        return None
    try:
        payload = json.loads(response.read(513))
        reason = payload.get("reason") if isinstance(payload, dict) else None
        return reason if isinstance(reason, str) and reason in _PROVIDER_REASONS else None
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        return None


def _retry_after(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    if value.isascii() and value.isdigit():
        return min(int(value), 3600)
    try:
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is not None:
            return max(0, min(int((stamp - datetime.now(UTC)).total_seconds()), 3600))
    except (ValueError, OverflowError):
        pass
    return None


class PushDelivery:
    def __init__(self, data_dir, origin):
        self._path = Path(data_dir) / KEY_FILENAME
        try:
            parts, host, port = _ascii_url(origin)
            self._secure_origin = (host not in ("localhost", "127.0.0.1", "::1")
                                   and parts.path in ("", "/") and not parts.query and port != 0)
        except ValueError:
            self._secure_origin = False

    def available(self):
        return self._secure_origin and available()

    def public_key(self, *, create=False):
        """Read the public key. Only explicit browser setup should pass create=True."""
        if not self.available():
            if create:
                raise PushUnavailable("Web Push needs an HTTPS host and the push install extra.")
            return None
        _, serialization, ec, _ = _crypto()
        key = _read_key(self._path, create=create, serialization=serialization, ec=ec)
        if key is None:
            return None
        return _encode(key.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint))

    def send(self, subscription, *, ttl=300, topic=None):
        """Submit one alert. Retry scheduling and subscription removal belong to the caller."""
        if not self.available():
            return DeliveryResult("unavailable")
        if type(ttl) is not int or not 0 <= ttl <= 3600:
            raise ValueError("Web Push TTL must be between 0 and 3600 seconds.")
        if topic is not None:
            _validate_topic(topic)
        try:
            target = validate_subscription(subscription)
        except ValueError:
            return DeliveryResult("rejected", reason="invalid_subscription")
        http_ece, serialization, ec, Vapid = _crypto()
        try:
            key = _read_key(self._path, create=False, serialization=serialization, ec=ec)
        except PushUnavailable:
            return DeliveryResult("unavailable")
        if key is None:
            return DeliveryResult("unavailable")

        endpoint = target["endpoint"]
        # RFC 8292 VAPID signing and RFC 8291 encryption use different key pairs.
        vapid = Vapid(private_key=key, conf={"no-strict": True})
        headers = vapid.sign({"aud": f"https://{urlsplit(endpoint).hostname}",
                              "sub": CONTACT, "exp": int(time.time()) + 3600})
        body = http_ece.encrypt(PAYLOAD, private_key=ec.generate_private_key(ec.SECP256R1()),
                                dh=_decode(target["keys"]["p256dh"], 65),
                                auth_secret=_decode(target["keys"]["auth"], 16), version="aes128gcm")
        headers.update({"TTL": str(ttl), "Content-Encoding": "aes128gcm",
                        "Content-Type": "application/octet-stream", "Urgency": "normal"})
        if topic is not None:
            headers["Topic"] = topic
        try:
            status, retry, reason = _post(endpoint, headers, body)
        except _AddressPolicyError:
            return DeliveryResult("rejected", reason="address_policy")
        except (OSError, http.client.HTTPException):
            return DeliveryResult("retry")
        if 200 <= status < 300:
            return DeliveryResult("sent", http_status=status)
        if status in (404, 410):
            return DeliveryResult("expired", http_status=status, reason=reason)
        if status in (408, 429) or 500 <= status < 600:
            return DeliveryResult("retry", _retry_after(retry), status, reason)
        return DeliveryResult("rejected", http_status=status, reason=reason)
