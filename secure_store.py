"""
secure_store.py - Encrypt small secrets (OAuth tokens) for local storage.

On Windows the Data Protection API (CryptProtectData) is used: the blob can
only be decrypted by the same Windows user on the same PC.  On other systems
(only used for development/tests) the data is merely obfuscated and the
caller is told so via the returned protection name.
"""
from __future__ import annotations

import base64
import ctypes
import sys

_ENTROPY = b"poe2-arbitrage-scanner/oauth-tokens/v1"


if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _to_blob(data: bytes) -> _BLOB:
        buf = ctypes.create_string_buffer(data, len(data))
        blob = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob._buf = buf  # keep the buffer alive as long as the blob
        return blob

    def _from_blob(blob: _BLOB) -> bytes:
        out = ctypes.string_at(blob.pbData, blob.cbData)
        ctypes.windll.kernel32.LocalFree(blob.pbData)
        return out

    def protect(data: bytes) -> tuple:
        src, ent, out = _to_blob(data), _to_blob(_ENTROPY), _BLOB()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(src), "poe2-arbitrage-scanner", ctypes.byref(ent), None, None, 0x1, ctypes.byref(out))
        if not ok:
            raise OSError("CryptProtectData failed")
        return _from_blob(out), "dpapi"

    def unprotect(blob: bytes, protection: str) -> bytes:
        if protection != "dpapi":
            return _deobfuscate(blob)
        src, ent, out = _to_blob(blob), _to_blob(_ENTROPY), _BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out))
        if not ok:
            raise OSError("CryptUnprotectData failed (token belongs to another Windows user?)")
        return _from_blob(out)
else:
    def protect(data: bytes) -> tuple:
        return _obfuscate(data), "obfuscated"

    def unprotect(blob: bytes, protection: str) -> bytes:
        return _deobfuscate(blob)


def _obfuscate(data: bytes) -> bytes:
    key = _ENTROPY
    return base64.b64encode(bytes(b ^ key[i % len(key)] for i, b in enumerate(data)))


def _deobfuscate(blob: bytes) -> bytes:
    key = _ENTROPY
    raw = base64.b64decode(blob)
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(raw))
