"""ports.ssh / ports.vnc = 0: `up` picks free host ports and writes them back into the config."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from casperbox import cli, podman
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


def make(tmp_path: Path, ports: dict, extra_ports: list | None = None):
    data = {"os": DEV_DEFAULT_OS, "ports": ports}
    if extra_ports:
        data["extra_ports"] = extra_ports
    return parse_dev_config(data, tmp_path / "casperbox-base.toml")


def test_zero_is_accepted_for_ssh_and_vnc_only(tmp_path):
    cfg = make(tmp_path, {"ssh": 0, "vnc": 0})  # two zeros are not a duplicate
    assert (cfg.ssh_port, cfg.vnc_port) == (0, 0)
    with pytest.raises(CasperError, match=r"extra_ports\[0\].host is out of range"):
        make(tmp_path, {"ssh": 0}, [{"host": 0, "container": 80}])
    with pytest.raises(CasperError, match=r"ports.ssh is out of range \(0 or 1-65535\)"):
        make(tmp_path, {"ssh": -1})


@pytest.fixture
def host(monkeypatch):
    """Fake host: `busy` ports are taken by other processes, `containers` are other containers."""
    state = {"busy": set(), "containers": []}
    monkeypatch.setattr(podman, "_port_free", lambda addr, port, proto: port not in state["busy"])
    monkeypatch.setattr(podman, "list_containers", lambda name=None: state["containers"])
    return state


def test_pick_first_free_ports(tmp_path, host):
    cfg = make(tmp_path, {"ssh": 0, "vnc": 0})
    assert podman.pick_auto_ports(cfg, None) == {"ssh": 2222, "vnc": 5950}

    host["busy"] = {2222, 5950}
    host["containers"] = [ContainerInfo("stopped", "exited", "Exited", {}, [PortMap(2223, 22, "tcp")])]
    cfg = make(tmp_path, {"ssh": 0, "vnc": 0}, [{"host": 2224, "container": 80}])
    assert podman.pick_auto_ports(cfg, None) == {"ssh": 2225, "vnc": 5951}


def test_only_zero_ports_are_picked(tmp_path, host):
    assert podman.pick_auto_ports(make(tmp_path, {"ssh": 2400, "vnc": 5990}), None) == {}
    cfg = make(tmp_path, {"ssh": 0, "vnc": 2222})  # a fixed port is not picked for the other one
    assert podman.pick_auto_ports(cfg, None) == {"ssh": 2223}


def test_existing_container_keeps_its_ports(tmp_path, host):
    own = ContainerInfo("mine", "running", "Up", {}, [PortMap(2230, 22, "tcp"), PortMap(5910, 5901, "tcp")])
    host["busy"] = {2230, 5910}  # held by the container itself
    cfg = make(tmp_path, {"ssh": 0, "vnc": 0})
    assert podman.pick_auto_ports(cfg, own) == {"ssh": 2230, "vnc": 5910}


def test_save_ports_keeps_the_rest_of_the_file(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        '[container]\nname = "x"\nssh = 0   # not in [ports]\n\n'
        '[ports]\nbind_address = "0.0.0.0"\nssh = 0                 # -> container 22\nvnc = 0\n\n'
        '[vnc]\ngeometry = "1920x1080"\n'
    )
    save_ports(path, {"ssh": 2223, "vnc": 5902})
    assert path.read_text() == (
        '[container]\nname = "x"\nssh = 0   # not in [ports]\n\n'
        '[ports]\nbind_address = "0.0.0.0"\nssh = 2223                 # -> container 22\nvnc = 5902\n\n'
        '[vnc]\ngeometry = "1920x1080"\n'
    )
    with pytest.raises(CasperError, match="ports.vnc = 0"):
        save_ports(path, {"vnc": 5903})


# ---- up ----

@pytest.fixture
def up_env(tmp_path, monkeypatch, host):
    cfg = tmp_path / "casperbox-base.toml"
    cfg.write_text(f'os = "{DEV_DEFAULT_OS}"\n[container]\nname = "t1"\n[ports]\nssh = 0   # auto\nvnc = 0\n')
    runs: list[list[str]] = []
    monkeypatch.setattr(podman, "check_dependencies", lambda: None)
    monkeypatch.setattr(podman, "get_container", lambda name: None)
    monkeypatch.setattr(podman, "image_state", lambda cfg: "current")
    monkeypatch.setattr(podman, "check_image_matches", lambda cfg: None)
    monkeypatch.setattr(podman, "run", lambda cmd, **k: runs.append(cmd))
    monkeypatch.chdir(tmp_path)
    host["busy"] = {2222}
    return cfg, runs


def test_up_picks_and_saves_ports(up_env):
    cfg, runs = up_env
    r = CliRunner().invoke(cli.dev_app, ["up"])
    assert r.exit_code == 0, r.output
    assert "Picked free host port(s) ssh 2223, vnc 5950; saved in casperbox-base.toml" in r.output
    assert "ssh = 2223   # auto\nvnc = 5950\n" in cfg.read_text()
    assert load_config(cfg, DEV).ssh_port == 2223
    run = runs[-1]
    assert "0.0.0.0:2223:22/tcp" in run and "0.0.0.0:5950:5901/tcp" in run
    assert "ssh -p 2223" in r.output and ":5950" in r.output


def test_config_shows_auto_ports(up_env):
    r = CliRunner().invoke(cli.dev_app, ["config"])
    assert r.exit_code == 0, r.output
    assert "ssh auto (first free from 2222, picked by up), vnc auto (first free from 5950, picked by up)" in r.output


# ---- ports.ssh / ports.vnc are required by up ----

def test_up_refuses_a_config_without_ports(up_env, monkeypatch):
    cfg, runs = up_env
    cfg.write_text(f'os = "{DEV_DEFAULT_OS}"\n[container]\nname = "t1"\n[ports]\nvnc = 5960\n')
    r = CliRunner().invoke(cli.dev_app, ["up"])
    assert r.exit_code == 1 and runs == []
    msg = str(r.exception)
    assert "ports.ssh must be set in casperbox-base.toml; the container is not started" in msg
    assert "[ports]\nssh = 0" in msg and "first free port from 2222" in msg and "vnc =" not in msg

    # an existing container (from before ports were required): suggest the ports it uses now
    cfg.write_text(f'os = "{DEV_DEFAULT_OS}"\n[container]\nname = "t1"\n')
    own = ContainerInfo("t1", "running", "Up", {podman.LABEL_CONFIG: str(cfg.resolve()), podman.LABEL_KIND: DEV},
                        [PortMap(2322, 22, "tcp"), PortMap(5902, 5901, "tcp")])
    monkeypatch.setattr(podman, "get_container", lambda name: own if name == "t1" else None)
    r = CliRunner().invoke(cli.dev_app, ["up", "--yes"])
    assert r.exit_code == 1 and runs == []
    msg = str(r.exception)
    assert "ports.ssh and ports.vnc must be set" in msg
    assert "ssh = 2322" in msg and "vnc = 5902" in msg and "the port container t1 uses now" in msg

    r = CliRunner().invoke(cli.dev_app, ["config"])  # other commands still load the config
    assert r.exit_code == 0, r.output
    assert "ssh missing (required by up), vnc missing (required by up)" in r.output
