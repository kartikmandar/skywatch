import base64
import json
import os
import socket
import stat
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from skywatch_app import web_push


class PushEndpointTests(unittest.TestCase):
    def test_browser_provider_urls_are_canonical(self):
        cases = {
            "https://FCM.googleapis.com:443/wp/synthetic": "https://fcm.googleapis.com/wp/synthetic",
            "https://fcm.googleapis.com/fcm/send/synthetic": "https://fcm.googleapis.com/fcm/send/synthetic",
            "https://updates.push.services.mozilla.com/wpush/v2/synthetic":
                "https://updates.push.services.mozilla.com/wpush/v2/synthetic",
            "https://web.push.apple.com/synthetic": "https://web.push.apple.com/synthetic",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(web_push._endpoint(raw), expected)

    def test_blocks_untrusted_authorities_and_noncanonical_urls(self):
        rejected = (
            "http://fcm.googleapis.com/wp/synthetic",
            "https://127.0.0.1/wp/synthetic",
            "https://[::1]/wp/synthetic",
            "https://fcm.googleapis.com.evil.example/wp/synthetic",
            "https://fcm.googleapis.com@host.example/wp/synthetic",
            "https://user@web.push.apple.com/synthetic",
            "https://host.example\\@web.push.apple.com/synthetic",
            "https://web.push.apple.com.evil.example/synthetic",
            "https://push.apple.com/synthetic",
            "https://.push.apple.com/synthetic",
            "https://bad-.push.apple.com/synthetic",
            "https://fcm.googleapis.com:444/wp/synthetic",
            "https://fcm.googleapis.com:0443/wp/synthetic",
            "https://fcm.googleapis.com:/wp/synthetic",
            "https://fcm.googleapis.com./wp/synthetic",
            "https://fcm.googleapis.com/wp/",
            "https://fcm.googleapis.com/api/token",
            "https://fcm.googleapis.com/wp/synthetic#",
            "https://fcm.googleapis.com/wp/synthetic\n",
        )
        for url in rejected:
            with self.subTest(url=url), self.assertRaises(ValueError):
                web_push._endpoint(url)

    def test_private_or_translation_dns_answers_never_open_a_socket(self):
        for family, address in (
            (socket.AF_INET, ("127.0.0.1", 443)),
            (socket.AF_INET, ("100.64.0.1", 443)),
            (socket.AF_INET, ("169.254.169.254", 443)),
            (socket.AF_INET6, ("::ffff:127.0.0.1", 443, 0, 0)),
            (socket.AF_INET6, ("fc00::1", 443, 0, 0)),
            (socket.AF_INET6, ("64:ff9b::a9fe:a9fe", 443, 0, 0)),
        ):
            lookup_answer = [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", 443)),
                (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address),
            ]
            with self.subTest(address=address), patch.object(web_push, "_lookup", return_value=lookup_answer), \
                    patch.object(web_push.socket, "socket") as opened:
                with self.assertRaises(ValueError):
                    web_push._PushConnection("fcm.googleapis.com").connect()
                opened.assert_not_called()

    def test_connection_pins_checked_address_and_authenticates_the_hostname(self):
        address = ("1.1.1.1", 443)
        answers = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]
        raw_socket = Mock()
        context = Mock()
        with patch.object(web_push, "_lookup", return_value=answers) as lookup, \
                patch.object(web_push.ssl, "create_default_context", return_value=context), \
                patch.object(web_push.socket, "socket", return_value=raw_socket):
            connection = web_push._PushConnection("fcm.googleapis.com")
            connection.connect()
        lookup.assert_called_once_with("fcm.googleapis.com", web_push.CONNECT_TIMEOUT)
        raw_socket.connect.assert_called_once_with(address)
        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="fcm.googleapis.com")

    def test_http_transport_returns_redirect_response_without_following_it(self):
        with patch.object(web_push, "_PushConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = None
            result = web_push._post("https://fcm.googleapis.com/wp/synthetic", {"TTL": "5"}, b"ciphertext")
        self.assertEqual(result, (302, None, None))
        connection.assert_called_once_with("fcm.googleapis.com")
        connection.return_value.request.assert_called_once_with(
            "POST", "/wp/synthetic", body=b"ciphertext", headers={"TTL": "5"},
        )
        response.read.assert_not_called()

    def test_only_allowlisted_provider_reasons_leave_the_transport(self):
        cases = ((b'{"reason":"BadJwtToken"}', "BadJwtToken"),
                 (b'{"reason":"arbitrary response detail"}', None), (b'invalid JSON', None))
        for body, expected in cases:
            with self.subTest(body=body), patch.object(web_push, "_PushConnection") as connection:
                response = connection.return_value.getresponse.return_value
                response.status = 403
                response.getheader.return_value = None
                response.read.return_value = body
                result = web_push._post("https://web.push.apple.com/synthetic", {"TTL": "5"}, b"ciphertext")
                self.assertEqual(result, (403, None, expected))
                response.read.assert_called_once_with(513)


@unittest.skipUnless(web_push.available(), "optional Web Push crypto dependencies")
class PushDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / "data"
        self.origin = "https://skywatch.example.test:8444"
        self.push = web_push.PushDelivery(self.data, self.origin)
        _, serialization, ec, _ = web_push._crypto()
        self.browser_key = ec.derive_private_key(42, ec.SECP256R1())
        browser_public = self.browser_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        )
        self.auth = b"synthetic-auth!!"
        self.subscription = {
            "endpoint": "https://fcm.googleapis.com/wp/synthetic",
            "expirationTime": None,
            "keys": {"p256dh": web_push._encode(browser_public), "auth": web_push._encode(self.auth)},
        }

    def test_status_and_send_never_create_keys(self):
        self.assertTrue(self.push.available())
        self.assertIsNone(self.push.public_key())
        with patch.object(web_push, "_post") as post:
            self.assertEqual(self.push.send(self.subscription).status, "unavailable")
            post.assert_not_called()
        self.assertFalse(self.data.exists())

    def test_explicit_setup_persists_one_public_identity_under_concurrency(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            keys = list(pool.map(lambda _: self.push.public_key(create=True), range(2)))
        self.assertEqual(keys[0], keys[1])
        raw = web_push._decode(keys[0], 65)
        self.assertEqual(raw[0], 4)
        self.assertEqual(web_push.PushDelivery(self.data, self.origin).public_key(), keys[0])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.data / web_push.KEY_FILENAME).stat().st_mode), 0o600)

    def test_unavailable_origin_and_optional_dependencies_leave_no_key(self):
        self.assertFalse(web_push.PushDelivery(self.data, "http://localhost:8000").available())
        with patch.object(web_push, "_crypto", side_effect=web_push.PushUnavailable):
            self.assertFalse(web_push.available())
            self.assertIsNone(self.push.public_key())
            with self.assertRaises(web_push.PushUnavailable):
                self.push.public_key(create=True)
        self.assertFalse(self.data.exists())

    def test_normalizes_optional_browser_values_and_validates_actual_curve_point(self):
        canon = web_push.validate_subscription(self.subscription)
        self.assertEqual(set(canon), {"endpoint", "keys"})
        self.assertEqual(canon["keys"], self.subscription["keys"])
        invalid = self.subscription | {"keys": self.subscription["keys"] | {"p256dh": web_push._encode(b"\x04" + b"\x00" * 64)}}
        with self.assertRaisesRegex(ValueError, "browser push keys"):
            web_push.validate_subscription(invalid)

    def test_real_encryption_and_vapid_signing_with_synthetic_subscriber(self):
        vapid_key = self.push.public_key(create=True)
        http_ece, _, _, Vapid = web_push._crypto()
        topic = web_push._encode(b"weather-change")
        with patch.object(web_push, "_post", return_value=(201, None, None)) as post:
            result = self.push.send(self.subscription, ttl=90, topic=topic)
        self.assertEqual(result.status, "sent")
        endpoint, headers, body = post.call_args.args
        self.assertEqual(endpoint, self.subscription["endpoint"])
        self.assertEqual(headers["Content-Encoding"], "aes128gcm")
        self.assertEqual(headers["TTL"], "90")
        self.assertEqual(headers["Topic"], topic)
        self.assertNotIn(b"Sky Watch", body)
        plaintext = http_ece.decrypt(body, private_key=self.browser_key, auth_secret=self.auth, version="aes128gcm")
        self.assertEqual(json.loads(plaintext), {"title": "Sky Watch", "body": "Open Sky Watch to review the latest weather.", "url": "/#tonight"})
        auth_header = headers["Authorization"]
        self.assertEqual(auth_header.split(",k=")[1], vapid_key)
        self.assertTrue(Vapid.verify(auth_header))
        encoded_claims = auth_header.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(encoded_claims + "=" * (-len(encoded_claims) % 4)))
        self.assertEqual(claims["aud"], "https://fcm.googleapis.com")
        self.assertEqual(claims["sub"], web_push.CONTACT)
        self.assertNotIn(self.origin, str(claims))

    def test_topic_must_be_unpadded_base64url_for_apple(self):
        with patch.object(web_push, "_post") as post:
            for topic in ("skywatch-test", "weather-change", "YQ==", "YQ Q"):
                with self.subTest(topic=topic), self.assertRaisesRegex(ValueError, "Invalid Web Push topic"):
                    self.push.send(self.subscription, topic=topic)
            post.assert_not_called()
        web_push._validate_topic("adfc3d0039c5e5500641767709add83a")

    def test_provider_expiry_retry_and_rejection_are_distinct(self):
        self.push.public_key(create=True)
        for code, retry_header, status, seconds in (
            (404, None, "expired", None), (410, None, "expired", None),
            (429, "15", "retry", 15), (503, "9999", "retry", 3600), (500, None, "retry", None),
            (302, None, "rejected", None), (403, "not a date", "rejected", None),
        ):
            with self.subTest(code=code), patch.object(web_push, "_post", return_value=(code, retry_header, None)):
                result = self.push.send(self.subscription)
                self.assertEqual((result.status, result.retry_after_seconds), (status, seconds))
                self.assertEqual(result.http_status, code)
        with patch.object(web_push, "_post", side_effect=TimeoutError("synthetic timeout")):
            self.assertEqual(self.push.send(self.subscription).status, "retry")


if __name__ == "__main__":
    unittest.main()
