"""Serialize complete official component transactions across Portal and CLI."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import time

DIRECTORY = 'run/bmi30-component-transaction'
WAIT_SECONDS = 45
BUSY = 'BMI30 network component is busy; retry after the current update'


def trusted(path, *, directory=False):
    info = path.lstat()
    if path.is_symlink() or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError('Unsafe component transaction lock')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)):
        raise ValueError('Untrusted component transaction lock')
    if not directory and info.st_nlink != 1:
        raise ValueError('Aliased component transaction lock')
    return info


def flock(fd, *, shared=False, release=False):
    if os.name == 'posix':
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN if release else (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    else:
        # Native Windows support is limited to the offline fixture runner.
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if release else (msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK), 1)


@contextmanager
def transaction(root, legacy, *, readonly=False):
    directory = legacy.safe_path(root, DIRECTORY)
    path = legacy.safe_path(root, DIRECTORY + '/lock')
    if readonly and not directory.exists():
        yield
        return
    if not readonly:
        run = legacy.safe_path(root, 'run')
        run.mkdir(mode=0o755, exist_ok=True)
        info = run.lstat()
        if run.is_symlink() or not stat.S_ISDIR(info.st_mode) or (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o022)):
            raise ValueError('Untrusted component transaction parent')
        directory.mkdir(mode=0o700 if os.name == 'posix' else 0o755, exist_ok=True)
    trusted(directory, directory=True)
    flags = (os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT) | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if not readonly:
            raise
        yield
        return
    locked = False
    try:
        disk = trusted(path)
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (disk.st_dev, disk.st_ino):
            raise ValueError('Component transaction lock changed')
        deadline = time.monotonic() + (0 if readonly else WAIT_SECONDS)
        while True:
            try:
                flock(fd, shared=readonly)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(BUSY) from None
                time.sleep(.05)
            except OSError as error:
                if os.name == 'posix' or error.errno not in (13, 36):
                    raise
                if time.monotonic() >= deadline:
                    raise RuntimeError(BUSY) from None
                time.sleep(.05)
        disk = trusted(path)
        if (opened.st_dev, opened.st_ino) != (disk.st_dev, disk.st_ino):
            raise ValueError('Component transaction lock changed while waiting')
        yield
    finally:
        if locked:
            flock(fd, release=True)
        os.close(fd)


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    with transaction(root, legacy, readonly=action in ('check', 'verify')):
        return previous(action, root)
