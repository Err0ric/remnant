"""The browser extension, built and signed per install (ADR-0056 row 2, D286).

From `extension/`, each build writes the manifest's hosts (this server's origin and the
catalog's AI website hosts, `browser_hosts`) and its update URL, zips it, and signs it as a
CRX3 with an RSA 2048 key generated on the first admin read and kept sealed with the
install key (`data/.key`) in `install_settings`: never logged and never served. The id is
derived from the public key. A change to anything built in (catalog hosts, server address,
extension files) gives a new version from the build's UTC time (`EPOCH`); each signing is
audited. Browsers fetch `update.xml` and the CRX without a session, by policy.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import threading
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import quoteattr

import structlog
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.ai.catalog import Service, ServiceDef, browser_hosts
from app.meta.audit import AuditLog
from app.meta.db import MetaDB
from app.meta.secrets import SecretBox

EXTENSION_DIR = Path(__file__).resolve().parents[3] / "extension"
FILES = ("manifest.json", "worker.js", "content.js", "schema.json")  # not tests or README
UPDATE_PATH = "/browser/extension/update.xml"
CRX_PATH = "/browser/extension/{version}.crx"
log = structlog.get_logger(__name__)
_SIGNED_PREFIX = b"CRX3 SignedData\x00"
# The version's last two parts are the build's UTC day since EPOCH and 2-second slot of
# that day (each under 65535), so a version only goes up, even after a restore puts back an
# older stored stamp; the stored stamp is kept only as a floor (a clock set back).
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
SLOTS = 43_200  # 2-second slots in a day
_ZIP_TIME = (2020, 1, 1, 0, 0, 0)  # fixed, so the same inputs give the same bytes


def extension_id(public_der: bytes) -> str:
    """Chrome's id: the first 16 bytes of the key's SHA-256, each hex digit mapped to a-p."""
    return "".join(chr(97 + int(c, 16)) for c in hashlib.sha256(public_der).hexdigest()[:32])


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(number: int, payload: bytes) -> bytes:
    """One length-delimited protobuf field (wire type 2)."""
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def crx3(archive: bytes, key: rsa.RSAPrivateKey) -> bytes:
    """A CRX3 file: `Cr24`, version 3, header length, CrxFileHeader, then the zip.

    CrxFileHeader holds one sha256_with_rsa (2) AsymmetricKeyProof {public_key 1,
    signature 2} and signed_header_data (10000), a SignedData {crx_id 1}. The signature
    (PKCS#1 v1.5, SHA-256) covers the prefix, the SignedData length and bytes, and the zip.
    """
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signed_data = _field(1, hashlib.sha256(public).digest()[:16])
    message = _SIGNED_PREFIX + struct.pack("<I", len(signed_data)) + signed_data + archive
    signature = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    header = _field(2, _field(1, public) + _field(2, signature)) + _field(10000, signed_data)
    return b"Cr24" + struct.pack("<II", 3, len(header)) + header + archive


def build_manifest(
    base: dict[str, Any], services: Iterable[Service | ServiceDef], server: str, version: str
) -> dict[str, Any]:
    """The shipped manifest with this build's version, update URL, and hosts: the content
    script on the catalog's AI website hosts only; host permissions also for this server."""
    sites = [f"https://*.{d}/*" for d in browser_hosts(services)]
    parts = urlsplit(server)
    manifest = {**base, "version": version, "update_url": server + UPDATE_PATH}
    manifest["host_permissions"] = [f"{parts.scheme}://{parts.hostname}/*", *sites]
    manifest["content_scripts"] = [{**base["content_scripts"][0], "matches": sites}]
    return manifest


def zip_files(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, _ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, files[name])
    return buf.getvalue()


def update_xml(ext_id: str, codebase: str, version: str, sha256: str) -> bytes:
    """The update manifest (gupdate) a managed browser reads to find the current CRX."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gupdate xmlns="http://www.google.com/update2/response" protocol="2.0">\n'
        f"  <app appid={quoteattr(ext_id)}>\n"
        f"    <updatecheck codebase={quoteattr(codebase)} version={quoteattr(version)}"
        f" hash_sha256={quoteattr(sha256)}/>\n"
        "  </app>\n</gupdate>\n"
    ).encode()


@dataclass(frozen=True, slots=True)
class Build:
    extension_id: str
    version: str
    crx: bytes
    sha256: str
    update_url: str
    codebase: str


class ExtensionBuilder:
    """The current signed build; the key and the last build are kept in memory."""

    def __init__(
        self,
        meta: MetaDB,
        box: SecretBox,
        audit: AuditLog,
        services: Callable[[], Iterable[Service]],
        server: str,
        source: Path = EXTENSION_DIR,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._now = now
        self._meta, self._box, self._audit = meta, box, audit
        self._services, self._server, self._source = services, server.rstrip("/"), source
        self._lock = threading.Lock()
        self._key: rsa.RSAPrivateKey | None = None
        self._id: str | None = None
        self._last: Build | None = None
        self._files: dict[str, bytes] = {}

    def prime(self) -> None:
        """At start: the id from a stored, readable key, so that `extension_id` (the
        receiver's Origin check) never reads the database."""
        with self._lock:
            self._load(None, None)

    def extension_id(self) -> str | None:
        """This install's extension id, from memory: None until a readable key is loaded or
        made. The receiver allows its Origin; `browser.extension_ids` work regardless."""
        return self._id

    def current(self, create: bool, user_id: str | None, ip: str | None) -> Build | None:
        """The build for the current catalog. With `create`, generates the key first if
        there is none; without, None until an admin has done so."""
        with self._lock:
            key = self._load(user_id if create else None, ip)
            if key is None or self._id is None:
                return None
            self._files = self._files or {n: (self._source / n).read_bytes() for n in FILES}
            raw = dict(self._files)  # read once: they change only with an update and restart
            base = json.loads(raw["manifest.json"])
            hosts = build_manifest(base, self._services(), self._server, "0")
            digest = hashlib.sha256(
                json.dumps(hosts, sort_keys=True).encode()
                + b"".join(raw[n] for n in FILES if n != "manifest.json")
            ).hexdigest()
            day, slot = divmod(self._stamp(digest), SLOTS)
            major, minor = base["version"].split(".")[:2]
            version = f"{major}.{minor}.{day}.{slot}"
            if self._last and self._last.version == version:
                return self._last
            manifest = {**hosts, "version": version}
            raw["manifest.json"] = json.dumps(manifest, indent=2).encode()
            crx = crx3(zip_files(raw), key)
            sha = hashlib.sha256(crx).hexdigest()
            codebase = self._server + CRX_PATH.format(version=version)
            self._last = Build(self._id, version, crx, sha, self._server + UPDATE_PATH, codebase)
            sites = len(manifest["content_scripts"][0]["matches"])
            # A browser's update check signs as the server itself, with no user (as a
            # scheduled backup or a detection does): what changed was a catalog edit or an
            # update, each attributed where it was made.
            detail = {"extension_id": self._id, "version": version, "sha256": sha, "hosts": sites,
                      "trigger": "admin" if user_id else "update_check"}  # fmt: skip
            self._audit.write("browser_extension.sign", "success", user_id, ip, detail)
            return self._last

    def _load(self, create_for: str | None, ip: str | None) -> rsa.RSAPrivateKey | None:
        if self._key is not None:
            return self._key
        with self._meta.connect() as con:
            row = con.execute("SELECT browser_signing_key FROM install_settings WHERE id = 1")
            sealed = (row.fetchone() or [None])[0]
        if sealed is not None and (stored := self._open(sealed)) is not None:
            self._set(stored)
            return stored
        if sealed is not None:  # never logged: the key; logged: that it cannot be read
            log.warning("browser_extension.key_unreadable")
        if create_for is None:
            return None
        new = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = new.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        mine = self._box.encrypt(pem.decode())
        with self._meta.connect() as con:  # the first writer wins; others read its key
            con.execute("INSERT OR IGNORE INTO install_settings (id) VALUES (1)")
            con.execute(
                "UPDATE install_settings SET browser_signing_key = ?"
                " WHERE id = 1 AND browser_signing_key IS ?",
                (mine, sealed),
            )
            won = con.execute(
                "SELECT browser_signing_key FROM install_settings WHERE id = 1"
            ).fetchone()[0]
        key = self._open(won)
        if key is None:
            raise ValueError("The browser extension key just stored cannot be read")
        self._set(key)
        if won == mine:
            action, detail = "browser_extension.key_create", {"extension_id": self._id}
            if sealed is not None:  # a restore without the install key it was sealed with
                action, detail["reason"] = "browser_extension.key_replace", "unreadable"
            self._audit.write(action, "success", create_for, ip, detail)
        return self._key

    def _open(self, sealed: str) -> rsa.RSAPrivateKey | None:
        """The stored key, or None when this install key cannot open it (a restore without
        `.key`) or it is not an RSA key."""
        try:
            key = serialization.load_pem_private_key(self._box.decrypt(sealed).encode(), None)
        except (ValueError, TypeError):
            return None
        return key if isinstance(key, rsa.RSAPrivateKey) else None

    def _set(self, key: rsa.RSAPrivateKey) -> None:
        public = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        self._key, self._id, self._last = key, extension_id(public), None

    def _stamp(self, digest: str) -> int:
        """The build's stamp (day * SLOTS + slot): the stored one for the same inputs, else
        now, or one past the stored stamp if that is later (never trusted to be current)."""
        with self._meta.connect() as con:
            row = con.execute(
                "SELECT browser_build_hash, browser_build_number FROM install_settings"
            ).fetchone()
            if row[0] == digest:  # the usual case: no write
                return int(row[1])
            seconds = (self._now() - EPOCH).total_seconds()
            stamp = max(int(seconds) // 2, int(row[1]) + 1, 0)
            con.execute(
                "UPDATE install_settings SET browser_build_number = ?, browser_build_hash = ?"
                " WHERE id = 1",
                (stamp, digest),
            )
            return stamp
