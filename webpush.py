"""
Web Push, straight to the ForexPulse app on the phone - no third-party app in between.

Two standards, implemented here on `cryptography` alone rather than pulling in pywebpush and its
two companions:
  - RFC 8291 encrypts the message so that only the phone that subscribed can read it. The push
    service in the middle (Apple's, for an iPhone) carries bytes it cannot open.
  - RFC 8292 (VAPID) signs each request, so the push service knows it came from whoever holds the
    private key behind the public key the app subscribed with, and from nobody else.

The encryption is checked against the RFC's own published test vector, byte for byte, so this is
not a home-made dialect that only agrees with itself.
"""
import base64
import json
import os
import struct
import time
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RECORD_SIZE = 4096          # one record holds the whole message: ours are a few hundred bytes
TOKEN_LIFETIME = 3600       # an hour; Apple refuses tokens that live too long, and each send makes a new one
TIMEOUT = 15


class Gone(Exception):
    """The push service no longer knows this subscription: the phone has to enable notifications again."""


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(public_key):
    """A public key as the 65 raw bytes browsers and the RFCs pass around."""
    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _hkdf(salt, ikm, info, length):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def private_key(text):
    """The VAPID private key, from its 32 raw bytes in base64url (how the GitHub secret holds it)."""
    return ec.derive_private_key(int.from_bytes(unb64(text), "big"), ec.SECP256R1())


def new_keys():
    """A fresh VAPID pair: (private for the GitHub secret, public for the app). Both base64url."""
    key = ec.generate_private_key(ec.SECP256R1())
    return b64(key.private_numbers().private_value.to_bytes(32, "big")), b64(_point(key.public_key()))


# ---------------------------------------------------------------- RFC 8291: the message
def encrypt(plaintext, subscriber_public, auth_secret, salt=None, sender=None):
    """
    The body of one push request, encrypted for one subscriber.

    `salt` and `sender` (the one-off key pair) are only ever passed by the test that replays the
    RFC's vector; in use both are fresh random values for every single message.
    """
    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), subscriber_public)
    as_public = _point(sender.public_key())

    shared = sender.exchange(ec.ECDH(), ua_public)
    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + subscriber_public + as_public, 32)
    key = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)

    # one record, so it is also the last: the 0x02 delimiter marks that, with no padding after it
    sealed = AESGCM(key).encrypt(nonce, plaintext + b"\x02", None)
    return salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public + sealed


# ---------------------------------------------------------------- RFC 8292: the signature
def vapid_header(endpoint, key, contact, now=None):
    """The Authorization header that proves this request comes from the holder of `key`."""
    url = urlparse(endpoint)
    claims = {"aud": f"{url.scheme}://{url.netloc}", "exp": int(now or time.time()) + TOKEN_LIFETIME,
              "sub": contact}
    signing = (b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "." +
               b64(json.dumps(claims, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
    token = signing + "." + b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={b64(_point(key.public_key()))}"


# ---------------------------------------------------------------- one delivery
def deliver(subscription, payload, key, contact, urgency="normal", ttl=3600):
    """
    Send one message to one subscription. True on success.

    Raises Gone when the push service says the subscription no longer exists (404 or 410), so the
    caller can say plainly that notifications need enabling again instead of failing quietly
    every time from then on. Any other failure is an ordinary exception.
    """
    endpoint = subscription["endpoint"]
    keys = subscription["keys"]
    body = encrypt(json.dumps(payload, ensure_ascii=False).encode(), unb64(keys["p256dh"]), unb64(keys["auth"]))
    response = requests.post(endpoint, data=body, timeout=TIMEOUT, headers={
        "Authorization": vapid_header(endpoint, key, contact),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(ttl),
        "Urgency": urgency,
    })
    if response.status_code in (404, 410):
        raise Gone(f"{response.status_code} from {urlparse(endpoint).netloc}")
    response.raise_for_status()
    return True


def subscriptions(text):
    """The subscriptions in the GitHub secret: one object, or a list when more than one device is on."""
    if not (text or "").strip():
        return []
    found = json.loads(text)
    found = found if isinstance(found, list) else [found]
    return [s for s in found if isinstance(s, dict) and s.get("endpoint") and (s.get("keys") or {}).get("auth")]
