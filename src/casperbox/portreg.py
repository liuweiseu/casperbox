"""Host ports reserved by the containers of every user on this machine.

Rootless podman only shows a user their own containers, and a stopped container holds no port, so
neither `podman ps` nor a bind test sees the ports of another user's stopped container, or of one
whose image is still being built. `up` therefore records the host ports of each container in a
directory shared by all users, and picks ports (ssh = 0 / vnc = 0) under a lock on it:

    <REGISTRY_DIR>/.lock                   flock'ed while ports are picked and recorded
    <REGISTRY_DIR>/<uid>-<name>.json       one file per container: its user, config and host ports

The directory is world-writable with the sticky bit (like /tmp): every user writes only their own
files and can read everyone's. It is under /var/tmp, so reservations survive a reboot (stopped
containers need their ports again). A reservation stays as long as its config pins the ports, also
after `down`; it is removed when its config file is gone, or when the config names another container.
"""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import stat
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .errors import CasperError

DEFAULT_DIR = "/var/tmp/casperbox/ports"
ENV_DIR = "CASPERBOX_PORT_REGISTRY"  # overrides DEFAULT_DIR (tests, or another shared directory)
LOCK_NAME = ".lock"


@dataclass(frozen=True)
class Reservation:
    uid: int
    user: str
    name: str  # container name
    config: str  # config file path
    ports: tuple[tuple[int, str], ...]  # (host port, protocol)
    time: float = 0.0

    @property
    def file_name(self) -> str:
        return entry_name(self.uid, self.name)

    @property
    def owner(self) -> str:
        return f"user {self.user}, container {self.name}"


def entry_name(uid: int, name: str) -> str:
    return f"{uid}-{name}.json"


def registry_dir() -> Path:
    return Path(os.environ.get(ENV_DIR) or DEFAULT_DIR)


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _ensure_dir() -> Path:
    """Create the registry directory (and its parent) as world-writable sticky directories."""
    d = registry_dir()
    for path in (d.parent, d):
        if path.is_dir():
            continue
        try:
            path.mkdir(mode=0o700)
            path.chmod(0o1777)  # mkdir's mode is masked by the umask
        except FileExistsError:
            pass  # created by another user at the same time
        except OSError as e:
            raise CasperError(f"Cannot create the shared port registry {path}: {e}\n"
                              f"Ask the administrator to run: sudo install -d -m 1777 {d.parent} {d}") from e
    if not os.access(d, os.W_OK | os.X_OK):
        raise CasperError(f"The shared port registry {d} is not writable for you.\n"
                          f"Ask the administrator to run: sudo chmod 1777 {d}")
    return d


@contextmanager
def lock() -> Iterator[Path]:
    """Hold the registry lock (exclusive, shared by all users) and yield the registry directory."""
    d = _ensure_dir()
    path = d / LOCK_NAME
    # flock works on a file opened read-only, so the lock file need not be writable for everyone.
    # Open it without O_CREAT first: with fs.protected_regular, O_CREAT on another user's file in a
    # sticky directory is refused even if the file exists.
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield d
    finally:
        os.close(fd)  # releases the lock


def read_all(d: Path | None = None) -> list[Reservation]:
    """Every reservation in the registry; unreadable or malformed files are skipped."""
    d = d or registry_dir()
    result = []
    if not d.is_dir():
        return result
    for f in sorted(d.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            ports = tuple((int(p), str(proto)) for p, proto in data["ports"])
            result.append(Reservation(int(data["uid"]), str(data.get("user", data["uid"])), str(data["name"]),
                                      str(data.get("config", "")), ports, float(data.get("time", 0))))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def taken_by_others(cfg: Config, d: Path | None = None) -> dict[tuple[int, str], str]:
    """(host port, protocol) -> owner, for the reservations of every container except this config's."""
    me = (os.getuid(), cfg.name)
    return {
        port: r.owner
        for r in read_all(d)
        if (r.uid, r.name) != me
        for port in r.ports
    }


def _write(d: Path, r: Reservation) -> None:
    data = {"uid": r.uid, "user": r.user, "name": r.name, "config": r.config,
            "ports": [list(p) for p in r.ports], "time": r.time}
    tmp = d / f".{r.file_name}.tmp"
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, d / r.file_name)


def reserve(cfg: Config, d: Path) -> None:
    """Record the host ports of this config's container (call it with the lock held)."""
    uid = os.getuid()
    ports = tuple(dict.fromkeys((p.host, p.protocol) for p in cfg.all_ports))
    _write(d, Reservation(uid, _user_name(uid), cfg.name, str(cfg.path), ports, time.time()))


def record_existing(containers: Iterable, d: Path) -> None:
    """Record this user's casperbox containers that have no reservation yet (created before the
    registry existed, or after it was cleared), so that other users see their ports."""
    uid = os.getuid()
    for c in containers:
        if not c.ports or (d / entry_name(uid, c.name)).exists():
            continue
        ports = tuple(dict.fromkeys((p.host, p.protocol) for p in c.ports))
        _write(d, Reservation(uid, _user_name(uid), c.name, c.config_path, ports, time.time()))


def prune_own(cfg: Config, existing: set[str], d: Path) -> None:
    """Remove this user's reservations that no longer pin any port: no container of that name
    exists, and its config file is gone or now names another container (this config's)."""
    uid = os.getuid()
    for r in read_all(d):
        if r.uid != uid or r.name in existing or r.name == cfg.name:
            continue
        if (r.config and not Path(r.config).exists()) or r.config == str(cfg.path):
            release(r.name, d)


def release(name: str, d: Path | None = None) -> None:
    """Remove this user's reservation for container `name`."""
    path = (d or registry_dir()) / entry_name(os.getuid(), name)
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            path.unlink()
    except FileNotFoundError:
        pass
