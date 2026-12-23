"""Server-bound Ed25519 SFTP. No shell, agent or credential discovery."""
import errno
import hashlib
import io
import json
import os
import posixpath
import re
import socket
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import paramiko
from odoo import tools

from .files import Failure, source

BLOCK = 32768
SAFE = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}"


def require(condition, code="REMOTE_PATH_UNSAFE"):
    if not condition:
        raise Failure(code)


def private(path):
    if os.name != "nt":
        meta = path.stat()
        return meta.st_uid == os.geteuid() and not meta.st_mode & 0o077
    import win32api
    import win32security as sec
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    user = sec.GetTokenInformation(token, sec.TokenUser)[0]
    sd = sec.GetFileSecurity(str(path), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
    acl = sd.GetSecurityDescriptorDacl()
    trusted = [user, sec.CreateWellKnownSid(sec.WinLocalSystemSid),
               sec.CreateWellKnownSid(sec.WinBuiltinAdministratorsSid)]
    return sd.GetSecurityDescriptorOwner() in trusted and acl is not None and all(
        acl.GetAce(i)[0][0] == sec.ACCESS_ALLOWED_ACE_TYPE and acl.GetAce(i)[2] in trusted
        for i in range(acl.GetAceCount()))


def server_file(name, secret=False):
    path = Path(name)
    root = os.getenv("GT_BACKUP_ROOT")
    require(not root or not path.is_relative_to(Path(root).resolve()))
    require(path.is_absolute() and not path.is_relative_to(Path(tools.config["data_dir"]).resolve())
            and "static" not in [p.lower() for p in path.parts]
            and path.resolve(strict=True) == path)
    with source(path) as stream:
        require(not secret or private(path), "SSH_KEY_UNAVAILABLE")
        data = stream.read(65537)
        require(len(data) <= 65536)
        return data.decode("utf8")


def profile(db, ref, revision=None):
    try:
        raw = server_file(os.environ["GT_SFTP_PROFILE"])
        p = SimpleNamespace(**json.loads(raw))
        require(re.fullmatch(SAFE, ref or "") and ref == p.id, "DESTINATION_NOT_APPROVED")
        require(re.fullmatch(SAFE, p.deployment) and p.deployment == os.getenv("GT_DEPLOYMENT")
                and p.database == db == os.getenv("GT_BACKUP_DATABASE"), "DEPLOYMENT_NOT_AUTHORIZED")
        require(p.base.startswith("/") and all(re.fullmatch(SAFE, s) for s in p.base.split("/")[1:]))
        require(re.fullmatch(SAFE, p.username) and re.fullmatch(SAFE, p.host)
                and 1 <= p.port <= 65535 and all(type(t) is int and 1 <= t <= 86400
                for t in (p.connect, p.auth, p.transfer, p.deadline))
                and re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", p.client_fingerprint),
                "DESTINATION_NOT_APPROVED")
        p.directory = posixpath.join(p.base, hashlib.sha256(
            (p.deployment + "\0" + db).encode()).hexdigest())
        known = server_file(p.known_hosts)
        p.revision = hashlib.sha256((raw + "\0" + known).encode()).hexdigest()
        require(not revision or revision == p.revision, "DESTINATION_REVISION_CHANGED")
        p.trusted = paramiko.HostKeys()
        for line in known.splitlines():
            if line.strip() and not line.startswith("#"):
                entry = paramiko.hostkeys.HostKeyEntry.from_line(line)
                for host in entry.hostnames:
                    p.trusted.add(host, entry.key.get_name(), entry.key)
        return p
    except Failure:
        raise
    except Exception:
        raise Failure("DESTINATION_NOT_APPROVED") from None


def classify(exc, default):
    if isinstance(exc, Failure):
        return exc.code
    if isinstance(exc, TimeoutError):
        return "REMOTE_TRANSFER_TIMEOUT"
    if isinstance(exc, OSError):
        return {errno.EACCES: "REMOTE_PERMISSION_DENIED", errno.EPERM: "REMOTE_PERMISSION_DENIED",
                errno.ENOSPC: "REMOTE_DISK_FULL"}.get(exc.errno, default)
    return default


def directory(fs, path):
    current = "/"
    for component in path.split("/")[1:]:
        require(re.fullmatch(SAFE, component))
        current = posixpath.join(current, component)
        require(stat.S_ISDIR(fs.lstat(current).st_mode))
    require(fs.normalize(path) == path)


@contextmanager
def session(p, end):
    try:
        key = paramiko.Ed25519Key.from_private_key(io.StringIO(server_file(p.key, True)))
        require(key.fingerprint == p.client_fingerprint, "SSH_KEY_UNAVAILABLE")
    except Exception:
        raise Failure("SSH_KEY_UNAVAILABLE") from None
    # DNS is outside socket timeouts. Bound the wait even if the resolver stalls.
    require(time.monotonic() < end, "REMOTE_TRANSFER_TIMEOUT")
    addresses = []
    def resolve():
        try:
            addresses.extend(socket.getaddrinfo(p.host, p.port, type=socket.SOCK_STREAM))
        except OSError:
            pass

    lookup = threading.Thread(target=resolve, daemon=True)
    lookup.start()
    lookup.join(min(p.connect, max(0, end - time.monotonic())))
    require(not lookup.is_alive(), "REMOTE_TRANSFER_TIMEOUT")
    require(addresses, "SSH_CONNECTION_FAILED")
    family, kind, proto, _, address = addresses[0]
    sock = socket.socket(family, kind, proto)
    transport = None
    stage = "SSH_CONNECTION_FAILED"

    def abort():
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    timer = threading.Timer(max(0, end - time.monotonic()), abort)
    timer.daemon = True
    timer.start()
    try:
        sock.settimeout(p.connect)
        sock.connect(address)
        transport = paramiko.Transport(sock)
        transport.banner_timeout = transport.handshake_timeout = p.connect
        transport.auth_timeout = p.auth
        transport.channel_timeout = p.transfer
        transport.get_security_options().key_types = ("ssh-ed25519",)
        transport.start_client(timeout=p.connect)
        host = p.host if p.port == 22 else f"[{p.host}]:{p.port}"
        actual = transport.get_remote_server_key()
        require(p.trusted.lookup(host), "SSH_HOST_KEY_UNKNOWN")
        require(p.trusted.check(host, actual) and getattr(p, "fingerprint", actual.fingerprint)
                == actual.fingerprint, "SSH_HOST_KEY_CHANGED")
        stage = "SSH_AUTHENTICATION_FAILED"
        transport.auth_publickey(p.username, key)
        require(transport.is_authenticated(), stage)
        stage = "SFTP_SESSION_FAILED"
        channel = transport.open_session(timeout=p.transfer)
        channel.settimeout(p.transfer)
        channel.invoke_subsystem("sftp")
        with paramiko.SFTPClient(channel) as fs:
            stage = "REMOTE_DIRECTORY_UNAVAILABLE"
            directory(fs, p.directory)
            stage = None
            yield fs
            require(time.monotonic() < end, "REMOTE_TRANSFER_TIMEOUT")
    except Exception as exc:
        if time.monotonic() >= end:
            raise Failure("REMOTE_TRANSFER_TIMEOUT") from None
        if stage:
            raise Failure(classify(exc, stage)) from None
        raise
    finally:
        timer.cancel()
        if transport:
            transport.close()
        sock.close()


def metadata(fs, path):
    try:
        meta = fs.lstat(path)
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(meta.st_mode) and fs.normalize(path) == path)
    return meta


def remove(fs, path):
    if metadata(fs, path):
        fs.remove(path)
    require(metadata(fs, path) is None, "REMOTE_CLEANUP_FAILED")


def stream(src, size, dst=None):
    digest = hashlib.sha256()
    total = 0
    while total <= size and (chunk := src.read(min(BLOCK, size + 1 - total))):
        total += len(chunk)
        if dst is not None:
            dst.write(chunk)
        digest.update(chunk)
    return total, digest.hexdigest()


def verify(fs, path, expected, evidence):
    meta = metadata(fs, path)
    require(meta is not None, "REMOTE_VERIFICATION_FAILED")
    evidence.update(remote_size_bytes=meta.st_size)
    require(meta.st_size == expected[0], "REMOTE_SIZE_MISMATCH")
    with fs.open(path, "rb", 0) as src:
        count, sha = stream(src, expected[0])
    evidence.update(read_bytes=count, remote_sha256=sha)
    require(count == expected[0], "REMOTE_SIZE_MISMATCH")
    require(sha == expected[1], "REMOTE_CHECKSUM_MISMATCH")


def probe(fs, base):
    # Exercise both collision and normal standard rename on disposable data.
    owned = set()
    a = posixpath.join(base, uuid.uuid4().hex + ".probe")
    b = a + ".target"
    try:
        for path, data in ((a, os.urandom(32)), (b, os.urandom(64))):
            with fs.open(path, "wx", 0) as out:
                owned.add(path)
                out.write(data)
            verify(fs, path, (len(data), hashlib.sha256(data).hexdigest()), {})
            if path == a:
                expected = (len(data), hashlib.sha256(data).hexdigest())
        try:
            with fs.open(a, "wx", 0):
                raise Failure("REMOTE_EXCLUSIVE_CREATE_UNSAFE")
        except OSError:
            verify(fs, a, expected, {})
        try:
            fs.rename(a, b)
        except OSError:
            verify(fs, b, (64, hashlib.sha256(data).hexdigest()), {})
        else:
            raise Failure("REMOTE_PUBLICATION_UNSAFE")
        remove(fs, b)
        owned.discard(b)
        fs.rename(a, b)
        owned.add(b)
        require(metadata(fs, a) is None, "REMOTE_PUBLICATION_UNSAFE")
        verify(fs, b, expected, {})
    finally:
        failed = False
        for path in owned:
            try:
                remove(fs, path)
            except Exception:
                failed = True
        require(not failed, "REMOTE_CLEANUP_FAILED")


def names(p, run, attempt):
    for value in (run, attempt):
        require(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))
    final = posixpath.join(p.directory, run + ".zip")
    return final, final + "." + attempt + ".part"


def transfer(p, run, attempt, src, expected, evidence, checkpoint, uncertain=False):
    final, part = names(p, run, attempt)
    end = time.monotonic() + p.deadline
    evidence.update(remote_artifact_identifier=run + ".zip", cleanup_status="not_needed",
                    publication_status="uncertain" if uncertain else "pending")
    with session(p, end) as fs:
        if metadata(fs, final):
            checkpoint("verifying")
            try:
                verify(fs, final, expected, evidence)
            except Failure as exc:
                if exc.code in ("REMOTE_SIZE_MISMATCH", "REMOTE_CHECKSUM_MISMATCH"):
                    evidence.update(publication_status="conflict")
                    raise Failure("REMOTE_ARTIFACT_CONFLICT") from None
                raise
            evidence.update(publication_status="adopted")
            return
        evidence.update(publication_status="pending")
        probe(fs, p.directory)
        checkpoint("uploading")
        require(metadata(fs, part) is None, "REMOTE_ARTIFACT_CONFLICT")
        try:
            with fs.open(part, "wx", 0) as out:
                evidence.update(cleanup_status="owned")
                checkpoint("uploading")
                sent, sha = stream(src, expected[0], out)
                evidence.update(uploaded_size_bytes=sent, uploaded_sha256=sha)
                require((sent, sha) == expected, "LOCAL_ARTIFACT_CHANGED")
            checkpoint("verifying")
            verify(fs, part, expected, evidence)
            require(metadata(fs, final) is None, "REMOTE_ARTIFACT_CONFLICT")
            evidence.update(publication_status="uncertain")
            checkpoint("publishing")
            try:
                fs.rename(part, final)
            except Exception:
                pass  # Lost response or rejection. Reconnect before deciding.
            else:
                verify(fs, final, expected, evidence)
                require(metadata(fs, part) is None, "REMOTE_PUBLICATION_UNCERTAIN")
                evidence.update(publication_status="published", cleanup_status="renamed")
                return
        finally:
            if evidence["cleanup_status"] == "owned" and evidence["publication_status"] != "uncertain":
                try:
                    remove(fs, part)
                    evidence.update(cleanup_status="removed")
                except Exception:
                    evidence.update(cleanup_status="failed")
    reconcile(p, final, part, end, expected, evidence)


def reconcile(p, final, part, end, expected, evidence):
    with session(p, end) as fs:
        if metadata(fs, final):
            verify(fs, final, expected, evidence)
            evidence.update(publication_status="reconciled")
        else:
            evidence.update(publication_status="failed")
        try:
            remove(fs, part)
            evidence.update(cleanup_status="absent")
        except Exception:
            evidence.update(cleanup_status="failed")
        require(evidence["publication_status"] != "failed", "REMOTE_PUBLICATION_FAILED")

