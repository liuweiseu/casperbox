"""Shared port registry: `up` of several users (or configs) at once must not pick the same host ports."""

import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from casperbox import cli, podman, portreg
from casperbox.config import (
    DEV,
    DEV_DEFAULT_OS,
    PortMap,
    load_config,
    parse_dev_config,
    save_ports,
)
from casperbox.errors import CasperError
from casperbox.podman import ContainerInfo


def make(tmp_path: Path, name: str = "t1", ports: dict | None = None):
    data = {"os": DEV_DEFAULT_OS, "container": {"name": name}, "ports": ports or {"ssh": 0, "vnc": 0}}
    return parse_dev_config(data, tmp_path / "casperbox-base.toml")


def other_user(reg: Path, ports: list, name: str = "theirs", uid: int | None = None, config: str = "/x/c.toml"):
    """A reservation written by another user (another uid), as their `up` would leave it."""
    uid = os.getuid() + 1 if uid is None else uid
    reg.mkdir(parents=True, exist_ok=True)
    (reg / portreg.entry_name(uid, name)).write_text(json.dumps(
        {"uid": uid, "user": "bob", "name": name, "config": config, "ports": ports, "time": 0}))


@pytest.fixture
def host(monkeypatch):
    """Fake host: `busy` ports are bound by some process; `containers` are this user's containers."""
    state = {"busy": set(), "containers": []}
    monkeypatch.setattr(podman, "_port_free", lambda addr, port, proto: port not in state["busy"])
    monkeypatch.setattr(podman, "list_containers", lambda name=None: state["containers"])
    return state


def test_lock_creates_a_shared_sticky_directory(port_registry):
    with portreg.lock() as d:
        assert d == port_registry
    for path in (port_registry, port_registry.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o1777
    with portreg.lock():  # the lock file exists now
        pass


def test_reserve_and_read(tmp_path, port_registry):
    cfg = make(tmp_path)
    cfg.ssh_port, cfg.vnc_port = 2222, 5901
    with portreg.lock() as d:
        portreg.reserve(cfg, d)
    (r,) = portreg.read_all()
    assert (r.uid, r.name, r.config, r.ports) == (os.getuid(), "t1", str(cfg.path), ((2222, "tcp"), (5901, "tcp")))
    assert portreg.taken_by_others(cfg) == {}  # its own reservation does not count
    assert portreg.taken_by_others(make(tmp_path, "t2")) == {
        (2222, "tcp"): f"user {r.user}, container t1", (5901, "tcp"): f"user {r.user}, container t1"}
    (port_registry / "junk.json").write_text("{not json")
    assert len(portreg.read_all()) == 1


def test_pick_skips_ports_reserved_by_other_users(tmp_path, host, port_registry):
    # bob's container is stopped (or still being built): no process holds its ports, and
    # this user's `podman ps` does not list it
    other_user(port_registry, [[2222, "tcp"], [5950, "tcp"], [5951, "udp"]])
    cfg = make(tmp_path)
    taken = portreg.taken_by_others(cfg)
    assert podman.pick_auto_ports(cfg, None) == {"ssh": 2222, "vnc": 5950}  # without the registry
    assert podman.pick_auto_ports(cfg, None, taken) == {"ssh": 2223, "vnc": 5951}  # udp 5951 does not matter


def test_fixed_port_reserved_by_another_user_is_refused(tmp_path, host, port_registry):
    other_user(port_registry, [[2400, "tcp"]])
    cfg = make(tmp_path, ports={"ssh": 2400, "vnc": 5990})
    with pytest.raises(CasperError, match=r"2400/tcp \(ports.ssh\): reserved by user bob, container theirs"):
        podman.check_ports_free(cfg, None, portreg.taken_by_others(cfg))


def test_prune_own(tmp_path, port_registry):
    cfg = make(tmp_path, "new-name")
    cfg.path.write_text("")
    reg = port_registry
    other_user(reg, [[3000, "tcp"]], "gone", uid=os.getuid(), config=str(tmp_path / "deleted.toml"))
    other_user(reg, [[3001, "tcp"]], "old-name", uid=os.getuid(), config=str(cfg.path))  # config renamed it
    other_user(reg, [[3002, "tcp"]], "running", uid=os.getuid(), config=str(tmp_path / "deleted2.toml"))
    other_user(reg, [[3003, "tcp"]], "bobs", config=str(tmp_path / "deleted3.toml"))  # not ours to remove
    other_user(reg, [[3004, "tcp"]], "elsewhere", uid=os.getuid(), config=str(cfg.path.parent / "x.toml"))
    (cfg.path.parent / "x.toml").write_text("")  # another config of ours, image still being built
    portreg.prune_own(cfg, {"running"}, reg)
    assert sorted(r.name for r in portreg.read_all()) == ["bobs", "elsewhere", "running"]


def test_record_existing(tmp_path, port_registry):
    port_registry.mkdir(parents=True)
    c = ContainerInfo("old", "exited", "Exited", {podman.LABEL_CONFIG: "/p/c.toml"}, [PortMap(2230, 22, "tcp")])
    bare = ContainerInfo("bare", "exited", "Exited", {}, [])
    portreg.record_existing([c, bare], port_registry)
    (r,) = portreg.read_all()
    assert (r.name, r.config, r.ports) == ("old", "/p/c.toml", ((2230, "tcp"),))


def test_save_ports_replaces_a_saved_port(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[ports]\nssh = 2222   # auto\nvnc = 5901\n")
    save_ports(path, {"ssh": 2224}, {"ssh": 2222})
    assert path.read_text() == "[ports]\nssh = 2224   # auto\nvnc = 5901\n"
    with pytest.raises(CasperError, match="ports.vnc = 5999"):
        save_ports(path, {"vnc": 5902}, {"vnc": 5999})


# ---- up ----

@pytest.fixture
def up_env(tmp_path, monkeypatch, host):
    """Two configs, as two users (or one user twice) would run `up` with them."""
    def write(name: str) -> Path:
        d = tmp_path / name
        d.mkdir()
        cfg = d / "casperbox-base.toml"
        cfg.write_text(f'os = "{DEV_DEFAULT_OS}"\n[container]\nname = "{name}"\n[ports]\nssh = 0\nvnc = 0\n')
        return cfg

    runs: list[list[str]] = []
    monkeypatch.setattr(podman, "check_dependencies", lambda: None)
    monkeypatch.setattr(podman, "get_container", lambda name: None)
    monkeypatch.setattr(podman, "image_state", lambda cfg: "current")
    monkeypatch.setattr(podman, "check_image_matches", lambda cfg: None)
    monkeypatch.setattr(podman, "run", lambda cmd, **k: runs.append(cmd))
    return write("a1"), write("b1"), runs


def up(cfg: Path):
    return CliRunner().invoke(cli.dev_app, ["up", "-c", str(cfg)])


def test_second_up_during_the_first_build_picks_other_ports(up_env, monkeypatch):
    a, b, runs = up_env
    results = {}

    def build_a_then_b(cfg):  # B runs `up` while A's image is being built (A's container does not exist yet)
        if cfg.name == "a1":
            results["b"] = up(b)

    monkeypatch.setattr(podman, "check_image_matches", build_a_then_b)
    r = up(a)
    assert r.exit_code == 0, r.output
    assert results["b"].exit_code == 0, results["b"].output
    assert "ssh = 2222\nvnc = 5950\n" in a.read_text()
    assert "ssh = 2223\nvnc = 5951\n" in b.read_text()
    assert ["0.0.0.0:2223:22/tcp" in cmd for cmd in runs] == [True, False]  # B was created first
    assert sorted((r.name, r.ports) for r in portreg.read_all()) == [
        ("a1", ((2222, "tcp"), (5950, "tcp"))), ("b1", ((2223, "tcp"), (5951, "tcp")))]


def test_picked_port_taken_during_the_build_is_picked_again(up_env, host, monkeypatch):
    a, _, runs = up_env

    def build(cfg):
        host["busy"] |= {2222}  # a program outside casperbox binds 2222 meanwhile

    monkeypatch.setattr(podman, "check_image_matches", build)
    r = up(a)
    assert r.exit_code == 0, r.output
    assert "2222/tcp (ports.ssh): already in use on 0.0.0.0; picked ports.ssh = 2223 instead" in r.output
    assert "ssh = 2223\nvnc = 5950\n" in a.read_text()
    assert load_config(a, DEV).ssh_port == 2223
    assert "0.0.0.0:2223:22/tcp" in runs[-1]
    (res,) = portreg.read_all()
    assert res.ports == ((2223, "tcp"), (5950, "tcp"))


def test_fixed_port_taken_during_the_build_is_an_error(up_env, host, monkeypatch, port_registry):
    a, _, runs = up_env
    a.write_text(a.read_text().replace("ssh = 0", "ssh = 2400"))

    def build(cfg):
        other_user(port_registry, [[2400, "tcp"]])  # another user reserved it by hand meanwhile

    monkeypatch.setattr(podman, "check_image_matches", build)
    r = up(a)
    assert r.exit_code == 1
    assert "reserved by user bob, container theirs" in str(r.exception)
    assert runs == []


def test_down_keeps_the_reservation(up_env, monkeypatch):
    a, _, _ = up_env
    assert up(a).exit_code == 0
    mine = ContainerInfo("a1", "running", "Up", {podman.LABEL_CONFIG: str(a), podman.LABEL_KIND: DEV}, [])
    monkeypatch.setattr(podman, "get_container", lambda name: mine)
    monkeypatch.setattr(podman, "remove_container", lambda name: None)
    monkeypatch.setattr(podman, "remove_state_images", lambda name: None)
    r = CliRunner().invoke(cli.dev_app, ["down", "-c", str(a)])
    assert r.exit_code == 0, r.output
    assert [r.name for r in portreg.read_all()] == ["a1"]  # the config still pins 2222 / 5950
