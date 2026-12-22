"""Open only regular, single-link files beneath the configured filestore."""
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


class Failure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _windows(stack, path):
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
        handle = create(str(part), 0x80000000 if part == path else 128,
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
