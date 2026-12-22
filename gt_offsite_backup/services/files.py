"""Open only regular, single-link files beneath the configured filestore."""
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


class Failure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _windows(stack, path, delete=False):
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    info = kernel.GetFileInformationByHandleEx
    info.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    close = kernel.CloseHandle
    close.argtypes = [w.HANDLE]

    # OPEN_REPARSE_POINT | BACKUP_SEMANTICS. Pin ancestors against
    # rename/delete and writes until the final handle is consumed.
    for part in [*reversed(path.parents), path]:
        if part == Path(path.anchor):
            continue
        handle = create(str(part), (0x80000000 | (0x10000 if delete else 0)) if part == path else 128,
                        1, None, 3, 0x02200000, None)
        if handle == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            attrs = (w.DWORD * 2)()
            if not info(handle, 9, attrs, 8) or attrs[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise Failure("UNSAFE_FILE_PATH")
            if part == path:
                return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            stack.callback(close, handle)
        except BaseException:
            close(handle)
            raise


def _posix(stack, path):
    parent = None
    for part in path.parts[:-1]:
        parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, parent)
    return os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)


@contextmanager
def source(path):
    with ExitStack() as stack:
        try:
            fd = (_windows if os.name == "nt" else _posix)(stack, path)
        except FileNotFoundError:
            raise Failure("ATTACHMENT_FILE_MISSING") from None
        except OSError:
            raise Failure("UNSAFE_FILE_PATH") from None
        stack.callback(os.close, fd)
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
            raise Failure("UNSAFE_FILE_PATH")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
            after = os.fstat(fd)
            if (after.st_nlink, after.st_size, after.st_mtime_ns) != (
                    1, meta.st_size, meta.st_mtime_ns):
                raise Failure("ATTACHMENT_CHECKSUM_MISMATCH")


def identity(meta):
    if not meta.st_ino:
        raise Failure("UNSAFE_FILE_PATH")
    return f"{meta.st_dev}:{meta.st_ino}"


def remove_verified(path, size, sha, digest, guard, *, expected_id=None, links=1):
    """Windows deletes by pinned handle. POSIX requires an exclusive private root."""
    with ExitStack() as stack:
        if os.name == "nt":
            fd = _windows(stack, path, delete=True)
        else:
            parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != links
                    or (expected_id and identity(before) != expected_id)
                    or before.st_size != size or digest(stream) != sha):
                raise Failure("LOCAL_ARTIFACT_CHANGED")
        guard()
        if os.name == "nt":
            import ctypes as c
            import msvcrt
            dispose = c.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
            dispose.argtypes = [c.c_void_p, c.c_int, c.c_void_p, c.c_uint]
            flag = c.c_int(1)
            if not dispose(msvcrt.get_osfhandle(fd), 4, c.byref(flag), c.sizeof(flag)):
                raise c.WinError(c.get_last_error())
        else:
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (not os.path.samestat(before, current) or current.st_nlink != links
                    or before.st_mtime_ns != current.st_mtime_ns):
                raise Failure("LOCAL_ARTIFACT_CHANGED")
            os.unlink(path.name, dir_fd=parent)
