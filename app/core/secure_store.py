"""Encryption at rest for login sessions and generated passwords.

Saved job-board sessions (`storage_state.json`) hold cookies that log in as
you, and Workday `accounts.json` holds generated passwords. Both are written
through this module so they are never stored as plain text:

* Windows: DPAPI (`CryptProtectData`), the same mechanism Chrome and Edge use
  for their saved passwords. Only your Windows user account on this computer
  can decrypt the file; a copied file is useless elsewhere.
* Other systems: Fernet (AES-128-CBC + HMAC-SHA256) with a key from the
  `AUTOHIRE_SECRET_KEY` environment variable, or a key file created once at
  `~/.autohire/secret.key` with owner-only permissions.

Files keep their names. Older plain-text files are still readable, and
`read_json(..., migrate=True)` rewrites them encrypted.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

MAGIC = b"AUTOHIRE-ENC1:"
_DPAPI = b"D"
_FERNET = b"F"
_ENTROPY = b"AutoHireAI/secure-store/v1"


class SecretStoreError(RuntimeError):
    """A protected file exists but cannot be decrypted (other user, other computer, bad key)."""


# --------------------------------------------------------------------------- DPAPI


def _dpapi(data: bytes, *, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> tuple[Blob, Any]:
        buffer = ctypes.create_string_buffer(raw, len(raw))
        return Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    source, _keep1 = blob(data)
    entropy, _keep2 = blob(_ENTROPY)
    out = Blob()
    ui_forbidden = 0x1
    if encrypt:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source),
            "AutoHireAI",
            ctypes.byref(entropy),
            None,
            None,
            ui_forbidden,
            ctypes.byref(out),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source),
            None,
            ctypes.byref(entropy),
            None,
            None,
            ui_forbidden,
            ctypes.byref(out),
        )
    if not ok:
        raise SecretStoreError(
            "Windows could not decrypt this file. It was saved by another Windows user "
            "or on another computer: connect the board again."
            if not encrypt
            else "Windows could not encrypt the session file."
        )
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


# --------------------------------------------------------------------------- Fernet


def _key_file() -> Path:
    return Path(os.environ.get("AUTOHIRE_KEY_FILE") or Path.home() / ".autohire" / "secret.key")


def _fernet() -> Any:
    from cryptography.fernet import Fernet

    env = os.environ.get("AUTOHIRE_SECRET_KEY", "").strip()
    if env:
        return Fernet(env.encode())
    path = _key_file()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            path.parent.chmod(0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(Fernet.generate_key())
    return Fernet(path.read_bytes().strip())


def _use_dpapi() -> bool:
    return sys.platform == "win32" and not os.environ.get("AUTOHIRE_SECRET_KEY")


# --------------------------------------------------------------------------- API


def protect(data: bytes) -> bytes:
    if _use_dpapi():
        return MAGIC + _DPAPI + base64.b64encode(_dpapi(data, encrypt=True))
    return MAGIC + _FERNET + _fernet().encrypt(data)


def unprotect(blob: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        return blob  # legacy plain text
    scheme, payload = blob[len(MAGIC) : len(MAGIC) + 1], blob[len(MAGIC) + 1 :]
    if scheme == _DPAPI:
        if sys.platform != "win32":
            raise SecretStoreError("This file was encrypted on Windows: connect the board again.")
        return _dpapi(base64.b64decode(payload), encrypt=False)
    if scheme == _FERNET:
        from cryptography.fernet import InvalidToken

        try:
            return _fernet().decrypt(payload.strip())
        except InvalidToken as exc:
            raise SecretStoreError("Wrong encryption key: connect the board again.") from exc
    raise SecretStoreError("Unknown encryption format.")


def is_protected(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def write_bytes(path: Path, data: bytes) -> None:
    """Encrypt and write atomically, owner-only where the OS supports it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(protect(data))
    os.replace(tmp, path)


def read_bytes(path: Path, *, migrate: bool = False) -> bytes:
    raw = path.read_bytes()
    data = unprotect(raw)
    if migrate and not raw.startswith(MAGIC):
        write_bytes(path, data)
    return data


def write_json(path: Path, value: Any) -> None:
    write_bytes(path, json.dumps(value, indent=2).encode("utf-8"))


def read_json(path: Path, *, migrate: bool = False) -> Any:
    return json.loads(read_bytes(path, migrate=migrate).decode("utf-8"))


def encrypt_existing(
    root: Path, names: tuple[str, ...] = ("storage_state.json", "accounts.json")
) -> int:
    """Encrypt any plain-text session or account files under `root`. Returns how many."""
    count = 0
    if not root.exists():
        return 0
    for name in names:
        for path in root.rglob(name):
            if path.is_file() and not is_protected(path):
                with contextlib.suppress(OSError, ValueError):
                    read_bytes(path, migrate=True)
                    count += 1
    return count
