"""The key that seals secrets in the web app's database.

Mailbox passwords (with `manage`) and mail waiting for approval are encrypted
with it. It comes from MAILGRANT_SECRET_KEY or, without it, a random key kept
in `data_dir/secret.key`, which protects a copied database but not a copied
`data_dir`.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
from pathlib import Path

from cryptography.fernet import Fernet

log = logging.getLogger(__name__)


def fernet(data_dir: str) -> Fernet:
    raw = os.environ.get("MAILGRANT_SECRET_KEY", "").strip()
    if raw:
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()))
    path = Path(data_dir) / "secret.key"
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
            log.warning(
                "MAILGRANT_SECRET_KEY is not set; secrets in the database are encrypted "
                "with a key kept next to it (%s)",
                path,
            )
        except FileExistsError:
            pass  # another worker created it first
    return Fernet(path.read_bytes().strip())
