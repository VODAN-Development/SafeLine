"""Encrypted-at-rest storage for the reports CSV (R3.3).

The whole CSV is stored as one Fernet token (AES-128-CBC + HMAC-SHA256).
Plaintext only ever exists in memory; it is never written to disk.

Generate a key once and put it in .env as CSV_ENCRYPTION_KEY:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Losing the key means losing the data. Keep a copy somewhere safe.

Writers are serialised by report_csv.save_report (a lock file that works on
Windows and Linux). Each write replaces the file atomically, so a reader
always sees either the old or the new complete file.
"""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken


class EncryptedCSV:
    def __init__(self, path, key):
        if not key:
            raise RuntimeError(
                "CSV_ENCRYPTION_KEY is not set. Generate one with:\n"
                '  python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )
        try:
            self._fernet = Fernet(key.encode() if isinstance(key, str) else key)
        except (ValueError, TypeError) as e:
            raise RuntimeError(f"CSV_ENCRYPTION_KEY is not a valid Fernet key: {e}") from None
        self.path = Path(path)

    def read_text(self):
        """Decrypted CSV content as a string ("" if there is no file yet)."""
        if not self.path.exists() or not self.path.stat().st_size:
            return ""
        token = self.path.read_bytes()
        try:
            # utf-8-sig drops a byte-order mark carried over from a migrated plaintext file.
            return self._fernet.decrypt(token).decode("utf-8-sig")
        except InvalidToken:
            raise RuntimeError(
                f"Cannot decrypt {self.path}: wrong CSV_ENCRYPTION_KEY or the file is corrupted."
            ) from None

    def write_text(self, text):
        """Encrypt text and atomically replace the file with it."""
        token = self._fernet.encrypt(text.encode("utf-8"))
        temporary = None
        try:
            # Same directory as the target, so the final replace is atomic.
            with NamedTemporaryFile(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp",
                                    delete=False) as output:
                temporary = Path(output.name)
                output.write(token)
                output.flush()
                os.fsync(output.fileno())
            temporary.chmod(0o600)
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def migrate_plaintext(self, plaintext_path):
        """Encrypt an existing plaintext CSV into this store, then delete the plaintext file.

        Only runs when the encrypted file does not exist yet. The plaintext file is
        deleted only after the encrypted copy has been read back and verified.
        """
        plaintext_path = Path(plaintext_path)
        if not plaintext_path.exists() or self.path.exists():
            return False
        # newline="" keeps line breaks inside quoted CSV cells exactly as stored.
        with plaintext_path.open(encoding="utf-8-sig", newline="") as source:
            text = source.read()
        self.write_text(text)
        if self.read_text() != text:
            raise RuntimeError("Migration check failed; plaintext file left in place.")
        plaintext_path.unlink()
        return True


if __name__ == "__main__":
    # Export the decrypted CSV, e.g.:  python encrypted_csv.py > export.csv
    # (the export is plaintext again: handle it carefully and delete it when done)
    import sys
    from hds_mapping import project_settings

    path = sys.argv[1] if len(sys.argv) > 1 else "reports.csv.enc"
    store = EncryptedCSV(path, project_settings().get("CSV_ENCRYPTION_KEY"))
    sys.stdout.write(store.read_text())
