import errno
import hashlib
import io
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, new_test_user

from ..models.transfer import local
from ..services import sftp_transport as s


class TestOffsite(TransactionCase):
    def test_authority(self):
        admin = self.env.ref("base.user_admin")
        ordinary = new_test_user(self.env, login="ordinary_backup", groups="base.group_user")
        cfg = self.env["gt.backup.config"].with_user(admin).create({"name": "protected"})
        model = self.env["gt.backup.transfer.attempt"]
        for actor in (admin, ordinary):
            with self.assertRaises(AccessError):
                model.with_user(actor).create({"state": "offsite_verified"})
            with self.assertRaises(AccessError):
                model.with_user(actor).write({"state": "offsite_verified"})
            with self.assertRaises(AccessError):
                cfg.with_user(actor).write({"test_result": "Passed"})
        with self.assertRaises(UserError), self.cr.savepoint():
            cfg.write({"destination_type": "sftp", "destination_reference": "../key"})
        for action in (cfg.with_user(ordinary).action_test,
                       cfg.with_user(ordinary).action_request,
                       model.with_user(ordinary)._execute,
                       model.with_user(ordinary).action_queue_cleanup,
                       self.env["gt.backup.run"].with_user(ordinary).action_retry,
                       model.with_user(ordinary).search_count):
            with self.assertRaises(AccessError):
                action([]) if action.__name__ == "search_count" else action()
        with self.assertRaisesRegex(s.Failure, "LOCAL_ARTIFACT_INVALID"), local(
                SimpleNamespace(database_name=self.cr.dbname, env=self.env, state="failed")):
            pass
        unsafe = SimpleNamespace(database_name=self.cr.dbname, env=self.env, state="local_verified",
                                 local_verification_status="passed", archive_integrity_status="passed",
                                 dump_completed=True, attachments_verified=True,
                                 run_uuid=str(s.uuid.uuid4()), archive_name="../another.zip")
        with self.assertRaisesRegex(s.Failure, "LOCAL_ARTIFACT_INVALID"), local(unsafe):
            pass

    def test_explicit_key_only(self):
        with patch.object(s, "server_file", side_effect=ValueError("SECRET_CANARY")), \
                patch.object(s.paramiko, "Agent") as agent, \
                patch.object(s.paramiko.Transport, "auth_password") as password, \
                patch.object(s.socket, "getaddrinfo") as resolve:
            with self.assertRaisesRegex(s.Failure, "^SSH_KEY_UNAVAILABLE$"), s.session(
                    SimpleNamespace(key="fixture"), s.time.monotonic() + 5):
                pass
            agent.assert_not_called()
            password.assert_not_called()
            resolve.assert_not_called()

    def test_paths_and_protocol(self):
        fs = MagicMock()
        for path in ("/a/..", "/a/../b", "/a\\b", "/a\x00", "/a\n"):
            fs.lstat.return_value.st_mode = stat.S_IFDIR
            with self.assertRaisesRegex(s.Failure, "REMOTE_PATH_UNSAFE"):
                s.directory(fs, path)
        fs.lstat.return_value.st_mode = stat.S_IFLNK
        with self.assertRaisesRegex(s.Failure, "REMOTE_PATH_UNSAFE"):
            s.metadata(fs, "/a")
        for number, code in ((errno.EACCES, "REMOTE_PERMISSION_DENIED"),
                             (errno.ENOSPC, "REMOTE_DISK_FULL"),
                             (errno.EIO, "generic")):
            self.assertEqual(s.classify(OSError(number, "SECRET_CANARY"), "generic"), code)
        fs.lstat.return_value.st_mode = stat.S_IFREG
        fs.normalize.return_value = "/a"
        fs.lstat.return_value.st_size = 10
        with self.assertRaisesRegex(s.Failure, "REMOTE_SIZE_MISMATCH"):
            s.verify(fs, "/a", (11, ""), {})
        fs.open.return_value = io.BytesIO(b"truncated")
        with self.assertRaisesRegex(s.Failure, "REMOTE_SIZE_MISMATCH"):
            s.verify(fs, "/a", (10, ""), {})
        fs.open.side_effect = EOFError
        with self.assertRaises(EOFError):
            s.verify(fs, "/a", (10, ""), {})

    def test_large_stream(self):
        class Synthetic:
            remaining = 64 * 1024 * 1024

            def read(self, count):
                assert 0 < count <= s.BLOCK
                length = min(count, self.remaining)
                self.remaining -= length
                return b"x" * length

        digest = hashlib.sha256()
        size = Synthetic.remaining
        count, sha = s.stream(Synthetic(), size, SimpleNamespace(write=digest.update))
        self.assertEqual((count, sha), (size, digest.hexdigest()))

    def test_no_publication(self):
        fs = MagicMock()
        p = SimpleNamespace(directory="/a", deadline=5)
        run, attempt = str(s.uuid.uuid4()), str(s.uuid.uuid4())
        expected = (3, hashlib.sha256(b"abc").hexdigest())
        with patch.object(s, "session") as session, patch.object(s, "probe"), \
                patch.object(s, "metadata", return_value=None):
            session.return_value.__enter__.return_value = fs
            with self.assertRaisesRegex(s.Failure, "LOCAL_ARTIFACT_CHANGED"):
                s.transfer(p, run, attempt, io.BytesIO(b"def"), expected, {}, lambda _: None)
            fs.open.return_value.__enter__.return_value.write.side_effect = EOFError
            with self.assertRaises(EOFError):
                s.transfer(p, run, attempt, io.BytesIO(b"abc"), expected, {}, lambda _: None)
            fs.rename.assert_not_called()
