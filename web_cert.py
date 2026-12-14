"""A private certificate authority and the webmailer's certificate, without further packages.

The authority's key is thrown away after signing, so nothing else can ever be issued by it.
"""
import base64
import hashlib
import ipaddress
import json
import math
import secrets
import socket
import ssl
import tempfile
import time
from pathlib import Path

VALID = 824 * 86400  # Apple rejects server certificates that are valid for more than 825 days.


def tlv(tag, *parts):
    body = b"".join(parts)
    if len(body) < 128:
        return bytes((tag, len(body))) + body
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes((tag, 0x80 | len(size))) + size + body


def integer(value):
    return tlv(2, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def oid(text):
    first, second, *rest = map(int, text.split("."))
    data = bytearray([40 * first + second])
    for number in rest:
        chunk = [number & 127]
        while number := number >> 7:
            chunk.append(128 | (number & 127))
        data += bytes(reversed(chunk))
    return tlv(6, bytes(data))


def seq(*parts):
    return tlv(0x30, *parts)


def bits(data, unused=0):
    return tlv(3, bytes((unused,)), data)


SHA256_RSA = seq(oid("1.2.840.113549.1.1.11"), tlv(5))


def is_prime(n, rounds=40):
    if any(n % p == 0 for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)):
        return False
    d, r = n - 1, 0
    while not d & 1:
        d, r = d >> 1, r + 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def prime(size, e):
    while True:
        # The two top bits make the product of two such primes exactly twice as long.
        n = secrets.randbits(size) | (3 << size - 2) | 1
        if math.gcd(n - 1, e) == 1 and is_prime(n):
            return n


def rsa_key(size=2048):
    e = 65537
    p = prime(size // 2, e)
    q = prime(size // 2, e)
    while q == p:
        q = prime(size // 2, e)
    d = pow(e, -1, math.lcm(p - 1, q - 1))
    return dict(n=p * q, e=e, d=d, p=p, q=q)


def private_der(k):
    return seq(integer(0), integer(k["n"]), integer(k["e"]), integer(k["d"]), integer(k["p"]), integer(k["q"]),
               integer(k["d"] % (k["p"] - 1)), integer(k["d"] % (k["q"] - 1)), integer(pow(k["q"], -1, k["p"])))


def public_bits(k):
    return seq(integer(k["n"]), integer(k["e"]))


def sign(data, k):
    size = (k["n"].bit_length() + 7) // 8
    info = seq(seq(oid("2.16.840.1.101.3.4.2.1"), tlv(5)), tlv(4, hashlib.sha256(data).digest()))
    encoded = b"\x00\x01" + b"\xff" * (size - len(info) - 3) + b"\x00" + info
    return pow(int.from_bytes(encoded, "big"), k["d"], k["n"]).to_bytes(size, "big")


def name(text):
    return seq(tlv(0x31, seq(oid("2.5.4.3"), tlv(12, text.encode("utf-8")))))


def when(seconds):
    return tlv(0x17, time.strftime("%y%m%d%H%M%SZ", time.gmtime(seconds)).encode())  # UTCTime: before 2050


def extension(identifier, value, critical=False):
    return seq(oid(identifier), *([tlv(1, b"\xff")] if critical else []), tlv(4, value))


def key_id(key):
    return hashlib.sha1(public_bits(key)).digest()


def certificate(subject, key, issuer, issuer_key, start, end, extensions):
    extensions = [*extensions, extension("2.5.29.14", tlv(4, key_id(key))),
                  extension("2.5.29.35", seq(tlv(0x80, key_id(issuer_key))))]
    body = seq(tlv(0xa0, integer(2)), integer(secrets.randbits(127) + 1), SHA256_RSA, name(issuer),
               seq(when(start), when(end)), name(subject),
               seq(seq(oid("1.2.840.113549.1.1.1"), tlv(5)), bits(public_bits(key))), tlv(0xa3, seq(*extensions)))
    return seq(body, SHA256_RSA, bits(sign(body, issuer_key)))


def pem(label, der):
    text = base64.b64encode(der).decode("ascii")
    lines = "".join(text[i:i + 64] + "\n" for i in range(0, len(text), 64))
    return f"-----BEGIN {label}-----\n{lines}-----END {label}-----\n"


def create(host):
    """Certificates for the address the webmailer listens on, and for this PC itself."""
    computer = socket.gethostname().encode("ascii", "ignore").decode() or "localhost"
    alternatives = [tlv(0x87, ipaddress.ip_address(a).packed) for a in dict.fromkeys([host, "127.0.0.1"])]
    alternatives += [tlv(0x82, n.encode("ascii")) for n in dict.fromkeys(["localhost", computer])]
    start = time.time() - 86400
    end = start + VALID
    authority = f"SuperNMail CA {secrets.token_hex(4)}"
    ca_key, key = rsa_key(), rsa_key()
    ca = certificate(authority, ca_key, authority, ca_key, start, end, [
        extension("2.5.29.19", seq(tlv(1, b"\xff"), integer(0)), True),
        extension("2.5.29.15", bits(b"\x06", 1), True)])
    leaf = certificate(f"SuperNMail {host}", key, authority, ca_key, start, end, [
        extension("2.5.29.19", seq(), True),
        extension("2.5.29.15", bits(b"\xa0", 5), True),
        extension("2.5.29.37", seq(oid("1.3.6.1.5.5.7.3.1"))),
        extension("2.5.29.17", seq(*alternatives))])
    return dict(host=host, expires=end, key=pem("RSA PRIVATE KEY", private_der(key)),
                certificate=pem("CERTIFICATE", leaf), authority=pem("CERTIFICATE", ca))


def context(data):
    result = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    result.minimum_version = ssl.TLSVersion.TLSv1_2
    # ssl only loads files: the key is on disk unprotected for this moment only.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "server.pem"
        path.write_text(data["key"] + data["certificate"] + data["authority"], encoding="ascii")
        result.load_cert_chain(path)
    return result


def load_or_create(path, host, seal, unseal):
    """Kept until it expires or the address changes, so devices have to accept it only once."""
    try:
        data = json.loads(unseal(path.read_bytes()))
        if data["host"] == host and data["expires"] > time.time() + 7 * 86400:
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    data = create(host)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(seal(json.dumps(data).encode()))
    temporary.replace(path)
    return data
