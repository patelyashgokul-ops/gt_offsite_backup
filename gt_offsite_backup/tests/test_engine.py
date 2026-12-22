import hashlib
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from odoo.tests.common import TransactionCase

from ..services import engine


class TestEngine(TransactionCase):
    def test_references(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        sha = "a" * 40
        name = "aa/" + sha
        for path, low, high, code in [
            ("../" + name, sha, sha, "UNSAFE_FILE_PATH"),
            ("/" + name, sha, sha, "UNSAFE_FILE_PATH"),
            (name, None, None, "ATTACHMENT_UNVERIFIABLE"),
            (name, sha, "b" * 40, "ATTACHMENT_CHECKSUM_MISMATCH"),
        ]:
            cursor.__iter__.return_value = [(path, low, high, 2, 2, True)]
            with self.assertRaisesRegex(engine.Failure, code):
                engine.references(conn, dict(attachment_reference_count=0,
                                             unique_filestore_file_count=0))

    def test_empty_and_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sql = root / "dump.sql"
            sql.write_bytes(b"fixture")
            path = root / "backup.zip"
            manifest = b'{"odoo_dump":"1"}'
            signature = engine.pack(path, sql, manifest, {}, root / "absent")
            self.assertEqual(engine.verify(path, manifest, {}, signature, 7),
                             hashlib.sha256(path.read_bytes()).hexdigest())
            with self.assertRaisesRegex(engine.Failure, "ARCHIVE_VERIFICATION_FAILED"):
                engine.verify(path, manifest, {"filestore/aa/" + "a"*40: "a"*40}, signature, 7)
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("../escaped", b"unsafe")
            with self.assertRaises(engine.Failure):
                engine.verify(path, manifest, {}, signature, 7)
