"""The per-install extension build (ADR-0056 row 2, T98): the CRX3 bytes against the
format, read back from our own output and verified with the public key; the manifest's
hosts; the key generated once and sealed; a new version only for new inputs."""

import hashlib
import io
import json
import struct
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.ai.browser_extension import (
    EXTENSION_DIR,
    ExtensionBuilder,
    build_manifest,
    crx3,
    extension_id,
    update_xml,
)
from app.ai.catalog import ServiceDef, browser_hosts, shipped
from app.meta.audit import AuditLog
from app.meta.db import MetaDB
from app.meta.secrets import SecretBox

SERVER = "https://siem.example.com:8443"
V = json.loads((EXTENSION_DIR / "manifest.json").read_text())["version"]  # "x.y.z"
MM = ".".join(V.split(".")[:2])  # a build's version: major.minor.<day>.<2-second slot>
T0 = datetime(2026, 11, 23, 8, 30, tzinfo=UTC)  # day 326, slot 15300


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        b = buf[i]
        n |= (b & 0x7F) << shift
        i, shift = i + 1, shift + 7
        if not b & 0x80:
            return n, i


def _fields(buf: bytes) -> list[tuple[int, bytes]]:
    """A protobuf message of length-delimited fields only, as (number, bytes)."""
    out, i = [], 0
    while i < len(buf):
        tag, i = _varint(buf, i)
        assert tag & 7 == 2, "only length-delimited fields"
        size, i = _varint(buf, i)
        out.append((tag >> 3, buf[i : i + size]))
        i += size
    return out


def read_crx(data: bytes) -> dict[str, Any]:
    assert data[:4] == b"Cr24"
    version, size = struct.unpack("<II", data[4:12])
    header, archive = data[12 : 12 + size], data[12 + size :]
    fields = _fields(header)
    proofs = [dict(_fields(v)) for n, v in fields if n == 2]
    signed = [v for n, v in fields if n == 10000]
    assert [n for n, _ in fields] == [2, 10000] and len(signed) == 1
    return {"version": version, "proofs": proofs, "signed": signed[0], "archive": archive}


def test_crx3_reads_back_and_verifies() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    archive = b"PK\x05\x06" + bytes(18)  # an empty zip
    crx = read_crx(crx3(archive, key))
    assert crx["version"] == 3 and crx["archive"] == archive
    (proof,) = crx["proofs"]
    public = proof[1]
    assert public == key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    crx_id = dict(_fields(crx["signed"]))[1]
    assert crx_id == hashlib.sha256(public).digest()[:16]
    message = b"CRX3 SignedData\x00" + struct.pack("<I", len(crx["signed"])) + crx["signed"]
    loaded = serialization.load_der_public_key(public)
    assert isinstance(loaded, rsa.RSAPublicKey)
    loaded.verify(proof[2], message + archive, padding.PKCS1v15(), hashes.SHA256())
    with pytest.raises(InvalidSignature):
        loaded.verify(proof[2], message + archive + b"x", padding.PKCS1v15(), hashes.SHA256())
    ext = extension_id(public)
    assert len(ext) == 32 and set(ext) <= set("abcdefghijklmnop")
    assert ext == "".join("abcdefghijklmnop"[b >> 4] + "abcdefghijklmnop"[b & 15] for b in crx_id)


def test_manifest_names_this_server_and_the_catalogs_hosts_only() -> None:
    base = json.loads((EXTENSION_DIR / "manifest.json").read_text())
    m = build_manifest(base, shipped(), SERVER, f"{V}.4")
    sites = [f"https://*.{d}/*" for d in browser_hosts(shipped())]
    assert m["host_permissions"] == ["https://siem.example.com/*", *sites]
    assert m["content_scripts"][0]["matches"] == sites
    assert m["update_url"] == SERVER + "/browser/extension/update.xml"
    assert m["version"] == f"{V}.4" and m["permissions"] == base["permissions"]


def test_update_xml_is_gupdate() -> None:
    crx = f"{SERVER}/browser/extension/{V}.7.crx"
    body = update_xml("a" * 32, crx, f"{V}.7", "ab" * 32).decode()
    assert '<gupdate xmlns="http://www.google.com/update2/response" protocol="2.0">' in body
    assert f'<app appid="{"a" * 32}">' in body
    assert f'<updatecheck codebase="{crx}" version="{V}.7" hash_sha256="{"ab" * 32}"/>' in body


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


class _Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


class _Catalog:
    def __init__(self) -> None:
        self.items = [ServiceDef(id="chat", name="Chat", kind="chat", domains=("chat.example",))]

    def __call__(self) -> list[ServiceDef]:
        return self.items


def test_key_made_once_sealed_and_versions_follow_the_catalog(tmp_path: Path) -> None:
    meta = MetaDB(tmp_path / "meta.sqlite")
    audit, catalog, clock = AuditLog(meta), _Catalog(), _Clock()
    make = lambda: ExtensionBuilder(  # noqa: E731
        meta, SecretBox(tmp_path), audit, catalog, SERVER, now=clock
    )
    first = make()
    assert first.extension_id() is None and first.current(False, None, None) is None
    b1 = first.current(True, "u1", "192.0.2.1")
    assert b1 is not None and b1.version == f"{MM}.326.15300"
    assert first.extension_id() == b1.extension_id
    with meta.connect() as con:
        sealed = con.execute("SELECT browser_signing_key FROM install_settings").fetchone()[0]
    assert "PRIVATE KEY" not in sealed and "PRIVATE KEY" in SecretBox(tmp_path).decrypt(sealed)
    # The same inputs: the same version and bytes, from a new process too.
    again = make()
    assert again.extension_id() is None  # from memory only: loaded at start
    again.prime()
    assert again.extension_id() == b1.extension_id
    clock.t += timedelta(hours=1)  # later, same inputs: the same version
    b2 = again.current(False, None, None)
    assert b2 is not None and (b2.version, b2.crx) == (b1.version, b1.crx)
    # A catalog change: the next version, its manifest with the new host.
    catalog.items = [*catalog.items, ServiceDef(id="img", name="I", kind="image",
                                                domains=("img.example",))]  # fmt: skip
    b3 = again.current(False, None, None)
    assert b3 is not None and b3.version == f"{MM}.326.17100" and b3.extension_id == b1.extension_id
    files = zipfile.ZipFile(io.BytesIO(read_crx(b3.crx)["archive"]))
    assert sorted(files.namelist()) == ["content.js", "manifest.json", "schema.json", "worker.js"]
    manifest = json.loads(files.read("manifest.json"))
    assert manifest["version"] == b3.version
    assert manifest["content_scripts"][0]["matches"] == [
        "https://*.chat.example/*",
        "https://*.img.example/*",
    ]
    assert b3.sha256 == hashlib.sha256(b3.crx).hexdigest()
    with meta.connect() as con:
        rows = con.execute("SELECT user_id, action, detail FROM audit_log ORDER BY audit_id")
        actions = [(r[0], r[1], json.loads(r[2]).get("trigger")) for r in rows]
    assert actions == [
        ("u1", "browser_extension.key_create", None),
        ("u1", "browser_extension.sign", "admin"),
        # An update check signs as the server itself, with no user (as backup.run does).
        (None, "browser_extension.sign", "update_check"),  # the same version, a new process
        (None, "browser_extension.sign", "update_check"),
    ]


def test_versions_only_go_up_after_a_restore_or_a_clock_set_back(tmp_path: Path) -> None:
    """A restore puts back an older stored stamp: the next change still gets a version above
    every earlier one; a clock set back cannot go below the stored stamp."""
    meta = MetaDB(tmp_path / "meta.sqlite")
    catalog, clock = _Catalog(), _Clock()
    builder = ExtensionBuilder(
        meta, SecretBox(tmp_path), AuditLog(meta), catalog, SERVER, now=clock
    )

    def change(domain: str) -> str:
        catalog.items = [*catalog.items, ServiceDef(id=domain.split(".")[0], name="S",
                                                    kind="chat", domains=(domain,))]  # fmt: skip
        build = builder.current(True, "u1", None)
        assert build is not None
        return build.version

    first = builder.current(True, "u1", None)
    assert first is not None
    with meta.connect() as con:  # the settings a backup holds
        saved = con.execute(
            "SELECT browser_build_hash, browser_build_number FROM install_settings"
        ).fetchone()
    clock.t += timedelta(days=3)
    later = change("bee.example")
    with meta.connect() as con:  # the backup restored
        con.execute(
            "UPDATE install_settings SET browser_build_hash = ?, browser_build_number = ?",
            tuple(saved),
        )
    clock.t += timedelta(seconds=4)
    after = change("cee.example")
    assert _parts(first.version) < _parts(later) < _parts(after)
    clock.t -= timedelta(days=30)  # a clock set back: the stored stamp is the floor
    back = change("dee.example")
    assert _parts(after) < _parts(back)
    assert all(p <= 65535 for v in (first.version, later, after, back) for p in _parts(v))
