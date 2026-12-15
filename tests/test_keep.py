"""`up` of an existing container: nothing changed -> start it; only ports / mounts changed -> keep its
contents (`--keep`) or recreate it from the image (`--fresh`); anything else -> fresh or abort.

podman is replaced by FakePodman, which keeps containers and images in memory."""

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from casperbox import cli, podman
from casperbox.config import DEV_DEFAULT_OS
from casperbox.errors import CasperError

MAC = "02:11:22:33:44:55"


class FakePodman:
    def __init__(self):
        self.containers: dict[str, dict] = {}  # name -> state, labels, image, ports, args
        self.images: dict[str, int] = {}  # tag -> layers
        self.content: set[str] = set()  # container paths that have files (for path_has_content)
        self.fail: dict[tuple[str, ...], str] = {}  # command prefix (after "podman") -> error
        self.log: list[str] = []
        self.run_cmds: list[list[str]] = []

    def __call__(self, cmd, capture_output=False, text=False, check=False, env=None, **kw):
        args = cmd[1:]
        for prefix, err in self.fail.items():
            if tuple(args[:len(prefix)]) == prefix:
                return self._done(cmd, 125, "", err, text)
        out = self._do(args)
        if out is None:
            return self._done(cmd, 1, "", "no such object", text)
        return self._done(cmd, 0, out, "", text)

    @staticmethod
    def _done(cmd, rc, out, err, text):
        if not text:
            out, err = out.encode(), err.encode()
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def _do(self, a: list[str]) -> str | None:
        verb = a[0]
        c = self.containers
        if verb == "ps":
            flt = a[a.index("--filter") + 1]
            names = [flt[len("name=^"):-1]] if flt.startswith("name=") else list(c)
            return json.dumps([{
                "Names": [n], "State": c[n]["state"], "Status": c[n]["state"], "Labels": c[n]["labels"],
                "Ports": [{"host_port": h, "container_port": p, "protocol": pr} for h, p, pr in c[n]["ports"]],
            } for n in names if n in c])
        if verb == "image" and a[1] == "exists":
            return "" if a[2] in self.images else None
        if verb == "image" and a[1] == "inspect":
            return str(self.images[a[-1]]) if a[-1] in self.images else None
        if verb == "container" and a[1] == "inspect":
            return c[a[-1]]["image"] if a[-1] in c else None
        if verb == "exec":
            if a[2:] == ["cat", "/sys/class/net/eth0/address"]:
                return MAC if c[a[1]]["state"] == "running" else None
            return "" if a[-1] in self.content else None
        self.log.append(" ".join(a))
        if verb in ("stop", "start", "unpause"):
            c[a[-1]]["state"] = "exited" if verb == "stop" else "running"
        elif verb == "tag":
            self.images[a[2]] = self.images[a[1]]
        elif verb in ("untag", "rmi"):
            if a[-1] not in self.images:
                return None
            del self.images[a[-1]]
        elif verb == "commit":
            self.images[a[-1]] = self.images.get(c[a[-2]]["image"], 1) + 1
        elif verb == "rename":
            c[a[2]] = c.pop(a[1])
        elif verb == "rm":
            if a[-1] not in c:
                return None
            del c[a[-1]]
        elif verb == "run":
            self.run_cmds.append(a)
            labels = dict(a[i + 1].split("=", 1) for i, x in enumerate(a) if x == "--label")
            ports = []
            for i, x in enumerate(a):
                if x == "-p":
                    _, host, rest = a[i + 1].rsplit(":", 2)
                    ctr, proto = rest.split("/")
                    ports.append((int(host), int(ctr), proto))
            c[a[a.index("--name") + 1]] = {"state": "running", "labels": labels, "image": a[-1], "ports": ports}
        return ""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    fp = FakePodman()
    fp.images["casperbox-base:t1"] = 10
    monkeypatch.setattr(podman.subprocess, "run", fp)
    monkeypatch.setattr(podman, "check_dependencies", lambda: None)
    monkeypatch.setattr(podman, "image_state", lambda cfg: "current")
    monkeypatch.setattr(podman, "check_image_matches", lambda cfg: None)
    monkeypatch.setattr(podman, "_port_free", lambda addr, port, proto: True)
    monkeypatch.chdir(tmp_path)
    fp.cfg = tmp_path / "casperbox-base.toml"
    fp.data = tmp_path / "data"
    fp.data.mkdir()
    write(fp)
    return fp


def write(fp: FakePodman, vnc: int = 5960, tz: str = "UTC", mount: bool = False, password: str = "casper"):
    text = (f'os = "{DEV_DEFAULT_OS}"\n[container]\nname = "t1"\ntz = "{tz}"\npassword = "{password}"\n'
            f'[ports]\nssh = 2322\nvnc = {vnc}\n')
    if mount:
        text += f'[[mounts]]\nhost = "{fp.data}"\ncontainer = "~/data"\n'
    fp.cfg.write_text(text)


def up(monkeypatch, *args, tty: bool = True, answer: str = ""):
    monkeypatch.setattr(cli, "stdin_is_tty", lambda: tty)
    return CliRunner().invoke(cli.dev_app, ["up", *args], input=answer)


@pytest.fixture
def created(fake, monkeypatch):
    """A running container t1, created by `up` (so it records its settings)."""
    r = up(monkeypatch)
    assert r.exit_code == 0, r.output
    fake.log.clear()
    fake.run_cmds.clear()
    return fake


def t1(fake) -> dict:
    return fake.containers["t1"]


# ---- nothing changed ----

def test_unchanged_config_only_starts_the_container(created, monkeypatch):
    r = up(monkeypatch)
    assert r.exit_code == 0, r.output
    assert "already up and its config has not changed; nothing to do" in r.output and created.log == []

    t1(created)["state"] = "exited"
    r = up(monkeypatch, tty=False)
    assert r.exit_code == 0, r.output
    assert "is exited and its config has not changed; starting it" in r.output
    assert created.log == ["start t1"] and t1(created)["state"] == "running"


# ---- only ports / mounts changed: keep ----

def test_keep_applies_port_and_mount_changes(created, monkeypatch):
    write(created, vnc=5961, mount=True)
    r = up(monkeypatch, answer="\n")  # the default: keep
    assert r.exit_code == 0, r.output
    assert "Changes in casperbox-base.toml:" in r.output
    assert "- port 5960 -> 5901/tcp" in r.output and "+ port 5961 -> 5901/tcp" in r.output
    assert f"+ mount {created.data} -> /home/casper/data (rw)" in r.output
    assert "[k] keep" in r.output and "(k/f/a) [k]" in r.output
    assert "recreated with its contents kept (ports and mounts updated)" in r.output

    steps = [x.split()[0] for x in created.log]
    assert steps == ["stop", "commit", "rename", "run", "rm"], created.log
    assert created.log[1].endswith(" t1 localhost/t1:state") and created.log[2] == "rename t1 t1-prev"
    assert created.log[4] == "rm --force t1-prev"
    c = t1(created)
    assert c["state"] == "running" and c["image"] == "localhost/t1:state"
    assert (5961, 5901, "tcp") in c["ports"] and "t1-prev" not in created.containers
    run = created.run_cmds[-1]
    assert f"pasta:-I,eth0,--ns-mac-addr,{MAC}" in run  # the old container's MAC
    assert f"{created.data}:/home/casper/data:rw" in run

    # unchanged now: the recorded settings are the new ones
    r = up(monkeypatch)
    assert "nothing to do" in r.output


def test_second_keep_replaces_the_saved_contents(created, monkeypatch):
    write(created, vnc=5961)
    assert up(monkeypatch, "--keep", "-y").exit_code == 0
    assert created.images["localhost/t1:state"] == 11
    write(created, vnc=5962)
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 0, r.output
    assert created.images["localhost/t1:state"] == 12  # one more layer
    assert "localhost/t1:state-prev" not in created.images and "t1-prev" not in created.containers
    assert "tag localhost/t1:state localhost/t1:state-prev" in created.log


def test_many_layers_warn(created, monkeypatch):
    created.images["casperbox-base:t1"] = 100
    write(created, vnc=5961)
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 0, r.output
    assert "has 101 layers" in r.output and "up --fresh" in r.output


def test_keep_confirms_unless_yes(created, monkeypatch):
    write(created, vnc=5961)
    r = up(monkeypatch, "--keep", answer="n\n")
    assert r.exit_code == 1 and "Aborted, nothing was changed" in r.output and created.log == []
    r = up(monkeypatch, "--keep", tty=False)
    assert isinstance(r.exception, CasperError) and "--keep --yes" in str(r.exception)
    r = up(monkeypatch, "--keep", answer="\n")  # default yes
    assert r.exit_code == 0, r.output
    assert "rename t1 t1-prev" in created.log


def test_keep_warns_about_what_it_cannot_keep(created, monkeypatch):
    created.content.add("/home/casper/data")  # the container has files where the new mount goes
    write(created, vnc=5961, mount=True)
    r = up(monkeypatch, answer="a\n")
    assert "The new mount hides what the container has at /home/casper/data" in r.output

    t1(created)["state"] = "exited"
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 0, r.output
    assert "its MAC address cannot be read: the new container gets a new random one" in r.output
    assert "pasta:-I,eth0" in created.run_cmds[-1]
    assert t1(created)["state"] == "running"


# ---- something else changed: fresh or abort ----

def test_other_changes_cannot_be_kept(created, monkeypatch):
    write(created, vnc=5961, tz="Asia/Shanghai", password="other-pw")
    r = up(monkeypatch, answer="\n")  # the default: abort
    assert r.exit_code == 1 and "Aborted, nothing was changed" in r.output and created.log == []
    assert "~ container.tz: UTC -> Asia/Shanghai" in r.output
    assert "~ container.password\n" in r.output and "other-pw" not in r.output
    assert "only works when nothing but ports and mounts changed" in r.output
    assert "[k] keep" not in r.output and "Recreate the container? (f/a) [a]" in r.output

    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 1 and created.log == []
    msg = str(r.exception)
    # vnc_password follows password when it is not set
    assert "these changed too: container.password; container.vnc_password; container.tz: UTC -> Asia/Shanghai." in msg
    assert "To recreate it: casperbox-base up --fresh" in msg

    r = up(monkeypatch, tty=False)
    assert "Pass --fresh --yes." in str(r.exception)

    r = up(monkeypatch, answer="f\n")
    assert r.exit_code == 0, r.output
    assert t1(created)["image"] == "casperbox-base:t1"


def test_image_change_cannot_be_kept(created, monkeypatch):
    monkeypatch.setattr(podman, "build_hash", lambda cfg: "new")
    write(created, vnc=5961)
    r = up(monkeypatch, "--keep", "-y")
    assert "these changed too: image contents (build files or settings" in str(r.exception)


# ---- fresh ----

def test_fresh_recreates_from_the_image(created, monkeypatch):
    write(created, vnc=5961)
    assert up(monkeypatch, "--keep", "-y").exit_code == 0
    created.log.clear()

    r = up(monkeypatch, "--fresh", answer="n\n")  # config unchanged, still asks
    assert r.exit_code == 1 and created.log == []
    assert "will be removed and created again from the image" in r.output

    r = up(monkeypatch, "--fresh", "-y")
    assert r.exit_code == 0, r.output
    assert t1(created)["image"] == "casperbox-base:t1"
    assert "localhost/t1:state" not in created.images  # the kept contents are gone too


def test_yes_alone_recreates_from_the_image(created, monkeypatch):
    write(created, vnc=5961)
    r = up(monkeypatch, "-y", tty=False)
    assert r.exit_code == 0, r.output
    assert "pass --keep to keep its contents instead" in r.output
    assert t1(created)["image"] == "casperbox-base:t1" and "rename t1 t1-prev" not in created.log


def test_keep_and_fresh_together(created, monkeypatch):
    r = up(monkeypatch, "--keep", "--fresh")
    assert "--keep and --fresh cannot be used together" in str(r.exception)


def test_keep_without_a_container_creates_it(fake, monkeypatch):
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 0, r.output
    assert "does not exist; creating it" in r.output and t1(fake)["image"] == "casperbox-base:t1"


# ---- failures ----

def test_failed_keep_rolls_back(created, monkeypatch):
    before = dict(t1(created))
    write(created, vnc=5961)
    created.fail[("run",)] = "port is already allocated"
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 1
    msg = str(r.exception)
    assert "Keeping container t1 failed while creating the new container: podman run failed (exit code 125)" in msg
    assert "Rolled back: the previous container t1 is back (running), with its old ports and mounts." in msg
    assert "Your config changes were NOT applied" in msg and "casperbox-base up --fresh" in msg
    c = t1(created)
    assert c["state"] == "running" and c["ports"] == before["ports"] and c["image"] == before["image"]
    assert "t1-prev" not in created.containers and "localhost/t1:state" not in created.images


def test_failed_keep_restores_the_earlier_saved_contents(created, monkeypatch):
    write(created, vnc=5961)
    assert up(monkeypatch, "--keep", "-y").exit_code == 0
    created.images["localhost/t1:state"] = 50  # mark the saved contents of the first keep
    t1(created)["state"] = "exited"
    write(created, vnc=5962)
    created.fail[("run",)] = "boom"
    r = up(monkeypatch, "--keep", "-y")
    assert "the previous container t1 is back (stopped)" in str(r.exception)
    assert created.images["localhost/t1:state"] == 50 and "localhost/t1:state-prev" not in created.images
    assert t1(created)["state"] == "exited"


def test_failed_rollback_says_how_to_restore(created, monkeypatch):
    write(created, vnc=5961)
    created.fail[("run",)] = "boom"
    created.fail[("rename", "t1-prev", "t1")] = "rename failed"
    r = up(monkeypatch, "--keep", "-y")
    assert r.exit_code == 1
    msg = str(r.exception)
    assert "Rolling back also failed: `podman rename t1-prev t1`: rename failed" in msg
    assert "The previous container is kept as t1-prev, and its contents as image localhost/t1:state." in msg
    assert "podman rename t1-prev t1\n  podman start t1" in msg
    assert "t1-prev" in created.containers and "localhost/t1:state" in created.images

    # the next up refuses to go on while t1-prev is there
    created.fail.clear()
    r = up(monkeypatch, "--keep", "-y")
    assert "Container t1-prev exists: an earlier `casperbox-base up --keep` of t1 did not finish" in str(r.exception)


def test_failed_rollback_note_on_saved_auto_ports(created, monkeypatch):
    created.cfg.write_text(created.cfg.read_text().replace("vnc = 5960", "vnc = 0"))
    t1(created)["ports"] = [(2322, 22, "tcp")]  # its VNC port is gone: up picks a new one
    created.fail[("run",)] = "boom"
    r = up(monkeypatch, "--keep", "-y")
    msg = str(r.exception)
    assert "Rolled back" in msg and "(ports.vnc = 5950) are already saved in casperbox-base.toml" in msg


# ---- down / status ----

def test_down_removes_the_saved_contents(created, monkeypatch):
    write(created, vnc=5961)
    assert up(monkeypatch, "--keep", "-y").exit_code == 0
    r = CliRunner().invoke(cli.dev_app, ["status"])
    assert "Image : localhost/t1:state (contents kept by `casperbox-base up --keep`, 11 layer(s)" in r.output
    r = CliRunner().invoke(cli.dev_app, ["down"])
    assert r.exit_code == 0, r.output
    assert "t1" not in created.containers and "localhost/t1:state" not in created.images


# ---- spec_diff ----

def test_spec_diff_of_mounts():
    old = {"keep": {"bind_address": "0.0.0.0", "ports": [], "mounts": ["/a:/x:rw", "/b:/y:ro"]}, "other": {}}
    new = {"keep": {"bind_address": "eno1", "ports": [], "mounts": ["/a:/x:ro", "/c:/z:rw"]}, "other": {}}
    d = podman.spec_diff(old, new)
    assert d.keep == [
        "~ ports.bind_address: 0.0.0.0 -> eno1",
        "- mount /b -> /y (ro; the files stay on the host)",
        "~ mount /x: /a (rw) -> /a (ro)",
        "+ mount /c -> /z (rw)",
    ]
    assert d.new_mounts == ["/z"] and d.keepable and d.known
    assert not podman.spec_diff(None, new).known


def test_state_image_is_lower_case():
    assert podman.state_image("Lab-A") == "localhost/lab-a:state"


def test_spec_is_recorded_and_commit_clears_it(tmp_path):
    from casperbox.config import parse_dev_config

    cfg = parse_dev_config({"os": DEV_DEFAULT_OS, "ports": {"ssh": 2322, "vnc": 5960}}, Path(tmp_path / "c.toml"))
    args = podman.run_args(cfg)
    label = next(a for a in args if a.startswith(f"{podman.LABEL_SPEC}="))
    spec = json.loads(label.split("=", 1)[1])
    assert spec["keep"]["ports"] == ["2322:22/tcp", "5960:5901/tcp"] and "casper" not in json.dumps(spec["other"]["container.password"])
    assert f"LABEL {podman.LABEL_SPEC}=" in podman.commit_args("c", "img")
