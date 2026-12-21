"""Protect published recordings and report disappearances even across downtime.

Sets the immutable flag on every finished clip (append-only on directories and the live files), watches the tree with
inotify and alerts once per file that goes missing or is moved, also for losses while it was not running. Needs
CAP_LINUX_IMMUTABLE (run as root or with that capability). TAPO_BACKUP_ROOT holds tapo/ and tapo-live/ (default
~/backup). usage: tapo-guard.py [TAPO_WATCH_SCRIPT]
"""
import array
import ctypes
import fcntl
import os
from pathlib import Path
import re
import runpy
import select
import sqlite3
import stat
import struct
import sys

IMMUTABLE, APPEND = 16, 32
FROM, TO, CREATE, DELETE, SELF, OVERFLOW = 64, 128, 256, 512, 1024 | 2048, 16384
EVENT = struct.Struct("iIII")
libc = ctypes.CDLL(None, use_errno=True)
ROOTS = ("tapo", "tapo-live")


def seal(fd, flag):
    # Linux FS_IOC_GETFLAGS / SETFLAGS (64-bit). Preserve other flags.
    flags = array.array("L", [0])
    fcntl.ioctl(fd, 0x80086601, flags)
    if not flags[0] & flag:
        flags[0] |= flag
        fcntl.ioctl(fd, 0x40086602, flags)
        fcntl.ioctl(fd, 0x80086601, flags)
        if not flags[0] & flag:
            raise OSError("filesystem did not retain archive protection")


class Guard:
    def __init__(self, base, state, notify, protect=seal):
        self.base, self.notify, self.protect = base, notify, protect
        self.db = sqlite3.connect(state / "archive.sqlite")
        self.db.execute("CREATE TABLE IF NOT EXISTS paths (name TEXT PRIMARY KEY, status TEXT)")
        self.fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.watches = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.fd)
        self.db.close()

    def mark(self, path, status):
        self.db.execute("INSERT OR REPLACE INTO paths VALUES (?, ?)", (str(path), status))

    def visit(self, path):
        # Resolve one component at a time without following user symlinks.
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in path.parts:
                child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            directory = stat.S_ISDIR(info.st_mode)
            if not (directory or stat.S_ISREG(info.st_mode)):
                raise ValueError("unexpected archive object")
            if info.st_uid != self.base.stat().st_uid:
                raise ValueError("unexpected archive owner")
            streaming = path.parts[0] == "tapo-live" or path.name in (".pull-ok", ".pull-state")
            self.protect(fd, APPEND if directory or streaming else IMMUTABLE)
            self.mark(path, "present")
            if directory:
                wd = libc.inotify_add_watch(self.fd, f"/proc/self/fd/{fd}".encode(),
                                            FROM | DELETE | SELF | CREATE | TO)
                if wd < 0:
                    raise OSError(ctypes.get_errno(), "inotify_add_watch")
                self.watches[wd] = path
                for name in os.listdir(fd):
                    self.visit(path / name)
        except FileNotFoundError:
            self.mark(path, "pending")
        finally:
            os.close(fd)

    def report(self):
        self.db.commit()
        pending = list(self.db.execute("SELECT name FROM paths WHERE status='pending' LIMIT 20"))
        if not pending:
            return
        names = [name if re.fullmatch(r"[\w./-]{1,160}", name) else "(unexpected path)" for name, in pending]
        if self.notify("Tapo archive loss", "Missing or moved\n" + "\n".join(names),
                       priority="5", once=True):
            self.db.executemany("UPDATE paths SET status='sent' WHERE name=?", pending)
            self.db.commit()

    def scan(self):
        self.db.execute("UPDATE paths SET status='pending' WHERE status='present'")
        for root in ROOTS:
            self.visit(Path(root))
        self.report()
        print("Guarded directories", len(self.watches), "entries",
              self.db.execute("SELECT count(*) FROM paths WHERE status='present'").fetchone()[0], flush=True)

    def step(self, timeout=15):
        reported = False
        if select.select([self.fd], [], [], timeout)[0]:
            data = os.read(self.fd, 65536)
            offset = 0
            while offset < len(data):
                wd, mask, _, size = EVENT.unpack_from(data, offset)
                offset += EVENT.size
                name = os.fsdecode(data[offset:offset+size].rstrip(b"\0"))
                offset += size
                if mask & OVERFLOW:
                    raise BufferError("archive watch overflow, rescan required")
                if wd not in self.watches:
                    continue
                path = self.watches[wd] / name
                if mask & (FROM | DELETE | SELF):
                    self.mark(path, "pending")
                    self.report()
                    reported = True
                    if mask & SELF:
                        raise OSError("archive directory disappeared")
                elif mask & (CREATE | TO):
                    self.visit(path)
        if not reported:
            self.report()
        else:
            self.db.commit()


if __name__ == "__main__":
    send = runpy.run_path(sys.argv[1] if sys.argv[1:] else str(Path(__file__).with_name("tapo-watch.py")))["send"]
    try:
        with Guard(Path(os.environ.get("TAPO_BACKUP_ROOT", Path.home() / "backup")), Path(os.environ["STATE_DIRECTORY"]), send) as guard:
            guard.scan()
            while True:
                guard.step()
    except Exception as error:
        send("Tapo archive guard stopped", type(error).__name__ + ". Check tapo-guard.", once=True)
        raise
