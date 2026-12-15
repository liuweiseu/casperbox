"""Command-line interfaces: `casperbox` (CASPER toolflow containers) and
`casperbox-base` (general-purpose base containers). Both are built by make_app()
and share every command except `list` and `init`."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from . import __version__, plugins, podman, portreg
from .config import (
    AUTO_PORT,
    AUTO_PORT_START,
    CONFIG_NAMES,
    DEV,
    DEV_DEFAULT_OS,
    DEV_TESTED_OS,
    RELEASE,
    SSH_CONTAINER_PORT,
    TOOL_NAMES,
    VNC_CONTAINER_PORT,
    Config,
    load_config,
    normalize_image,
    render_dev_template,
    render_template,
    save_ports,
)
from .errors import CasperError
from .versions import (
    PLUGIN_PATH_ENV,
    list_versions,
    load_toolflow,
    plugin_dirs,
    user_plugin_dir,
)

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def info(msg: str) -> None:
    typer.secho("[INFO]  ", fg=typer.colors.GREEN, nl=False, err=True)
    typer.echo(msg, err=True)


def warn(msg: str) -> None:
    typer.secho("[WARN]  ", fg=typer.colors.YELLOW, nl=False, err=True)
    typer.echo(msg, err=True)


def stdin_is_tty() -> bool:
    """Whether questions can be asked (separate function so that tests can replace it)."""
    return sys.stdin.isatty()


def error(msg: str) -> None:
    typer.secho("[ERROR] ", fg=typer.colors.RED, nl=False, err=True)
    typer.echo(msg, err=True)


def _print_table(rows: list[tuple[str, ...]]) -> None:
    """Print rows as left-aligned columns; the first row is the header."""
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        typer.echo("  ".join(f"{v:<{w}}" for v, w in zip(r, widths, strict=True)).rstrip())


def _in_git_repo(directory: Path) -> bool:
    if not shutil.which("git"):
        return False
    r = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True, check=False,
    )
    return r.stdout.strip() == "true"


def _write_config(file: Path, content: str, force: bool) -> Path:
    path = file.expanduser().absolute()
    if path.exists() and not force:
        raise CasperError(f"{path} already exists (use --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    # The file holds passwords: readable by the current user only
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, 0o600)
    return path


def _after_init(path: Path, file: Path, tool: str, default_name: str) -> None:
    if _in_git_repo(path.parent):
        warn(f"{path.parent} is inside a git repository; add {path.name} to .gitignore (it contains passwords)")
    cfg_arg = "" if path == Path.cwd() / default_name else f" -c {shlex.quote(str(file))}"
    typer.echo(f"\nNext: edit {file}, then run: {tool}{cfg_arg} up")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def make_app(kind: str) -> typer.Typer:
    tool = TOOL_NAMES[kind]
    default_name = CONFIG_NAMES[kind]
    app = typer.Typer(
        help=(
            "Build and run CASPER toolflow development containers with rootless podman."
            if kind == RELEASE
            else "Build and run general-purpose containers (any apt-based OS with SSH and a VNC desktop) "
            "with rootless podman; also useful for early tests of CASPER toolflow components."
        ),
        no_args_is_help=True,
        add_completion=True,
        context_settings={"help_option_names": ["-h", "--help"]},
    )
    # Options whose help text depends on the tool are given as default values (not in
    # Annotated[...]): annotations are evaluated by Typer later, outside this function.
    config_opt = typer.Option(None, "-c", "--config", help=f"Config file (default: ./{default_name})", show_default=False)

    def version_callback(value: bool) -> None:
        if value:
            typer.echo(f"{tool} {__version__}")
            raise typer.Exit()

    @app.callback()
    def main_callback(
        ctx: typer.Context,
        config: Path | None = config_opt,
        version: bool = typer.Option(
            False, "--version", "-v", callback=version_callback, is_eager=True, help=f"Show the {tool} version"
        ),
    ) -> None:
        ctx.obj = {"config": config}

    def load(ctx: typer.Context, config: Path | None) -> Config:
        """Load the config given by the command's -c, the global -c, or the default file."""
        cfg = load_config(config or (ctx.obj or {}).get("config"), kind)
        for w in cfg.warnings:
            warn(w)
        return cfg

    def prepare(ctx: typer.Context, config: Path | None) -> Config:
        podman.check_dependencies()
        return load(ctx, config)

    def do_build(cfg: Config, no_cache: bool = False) -> None:
        if cfg.kind == DEV:
            info(f"Checking base image {cfg.base_image}")
            podman.check_base_image(cfg)
        info(f"Building image {cfg.image} (the first build downloads a lot, please be patient)")
        with podman.build_context(cfg) as context:
            podman.run(podman.build_args(cfg, context, no_cache))
        info(f"Image built: {cfg.image}")

    # ---- kind-specific commands: list, init ----

    if kind == RELEASE:

        @app.command("list")
        def list_cmd() -> None:
            """List toolflow versions: built-in ones and plugins."""
            rows = [("TOOLFLOW", "OS", "VIVADO", "SCILAB", "PYTHON", "SOURCE")]
            for v in list_versions():
                tf = load_toolflow(v)
                rows.append((v, tf.os, tf.vivado_version, tf.params["SCILAB_VERSION"], tf.params["PYTHON_VERSION"],
                             tf.source))
            _print_table(rows)

        plugin_app = typer.Typer(
            help="Toolflow version plugins: your own versions, in the same layout as the built-in ones.",
            no_args_is_help=True,
        )
        app.add_typer(plugin_app, name="plugin")

        @plugin_app.command("new")
        def plugin_new(
            name: Annotated[str, typer.Argument(help="Name of the new toolflow version, e.g. m2025a")],
            template: Annotated[str | None, typer.Option(
                "--from", help="Version to copy (built-in or plugin; default: the newest built-in version)",
                show_default=False)] = None,
            directory: Annotated[Path | None, typer.Option(
                "--dir", help="Directory to create the plugin in (default: ~/.config/casperbox/versions)",
                show_default=False)] = None,
            force: Annotated[bool, typer.Option("--force", "-f", help="Replace an existing plugin")] = False,
        ) -> None:
            """Create a plugin from a template (a copy of an existing version)."""
            new = plugins.create_plugin(name, template, directory, force)
            info(f"Created plugin {name} in {new.path} (copied from {new.template})")
            if not new.searched:
                warn(f"{new.path.parent} is not searched for plugins; add it to {PLUGIN_PATH_ENV}, e.g.\n"
                     f"  export {PLUGIN_PATH_ENV}={shlex.quote(str(new.path.parent))}")
            typer.echo(f"\nNext: edit the files in {new.path} (see README.md there), then run:")
            typer.echo(f"  {tool} plugin check {name}")
            typer.echo(f"  {tool} init --toolflow {name}")

        @plugin_app.command("check")
        def plugin_check(
            name: Annotated[str, typer.Argument(help="Toolflow version to check (plugin or built-in)")],
        ) -> None:
            """Check a plugin's files without building it."""
            _print_table([("", ""), *plugins.check_version(name)])
            info(f"{name}: OK")

        @plugin_app.command("path")
        def plugin_path() -> None:
            """Show the directories searched for plugins."""
            env = os.environ.get(PLUGIN_PATH_ENV, "")
            typer.echo(f"{PLUGIN_PATH_ENV}={env}" if env else f"{PLUGIN_PATH_ENV} is not set")
            user_dir = user_plugin_dir().absolute()
            for d in plugin_dirs():
                note = "exists" if d.is_dir() else "does not exist"
                origin = "user" if d == user_dir else PLUGIN_PATH_ENV
                typer.echo(f"  {d}  ({origin}, {note})")

        @app.command()
        def init(
            file: Annotated[Path, typer.Argument(help="Config file to create")] = Path(default_name),
            toolflow: str | None = typer.Option(None, "--toolflow", "-t", help=f"Toolflow version (see `{tool} list`)"),
            force: Annotated[bool, typer.Option("--force", "-f", help="Overwrite an existing file")] = False,
        ) -> None:
            """Create a config file from the template."""
            versions = list_versions()
            if toolflow is None:
                if len(versions) != 1:
                    raise CasperError(
                        f"Multiple toolflow versions available, choose one with --toolflow ({', '.join(versions)})"
                    )
                toolflow = versions[0]
            tf = load_toolflow(toolflow)
            path = _write_config(file, render_template(tf), force)
            info(f"Created {path} (toolflow {tf.version})")
            _after_init(path, file, tool, default_name)

    else:

        @app.command("list")
        def list_cmd() -> None:
            """List tested base OS images (any apt-based image can be used)."""
            rows = [("OS", "IMAGE", "")]
            for o in DEV_TESTED_OS:
                rows.append((o, normalize_image(o), "default" if o == DEV_DEFAULT_OS else ""))
            _print_table(rows)

        @app.command()
        def init(
            file: Annotated[Path, typer.Argument(help="Config file to create")] = Path(default_name),
            os_image: str = typer.Option(
                DEV_DEFAULT_OS, "--os", help=f"Base OS image, name:tag (tested: see `{tool} list`)"
            ),
            force: Annotated[bool, typer.Option("--force", "-f", help="Overwrite an existing file")] = False,
        ) -> None:
            """Create a config file from the template."""
            path = _write_config(file, render_dev_template(os_image), force)
            info(f"Created {path} (os {os_image})")
            if os_image not in DEV_TESTED_OS:
                warn(f"os {os_image!r} has not been tested (tested: {', '.join(DEV_TESTED_OS)})")
            _after_init(path, file, tool, default_name)

    # ---- shared commands ----

    @app.command()
    def build(
        ctx: typer.Context,
        config: Path | None = config_opt,
        no_cache: Annotated[bool, typer.Option("--no-cache", help="Do not use the build cache")] = False,
    ) -> None:
        """Build the image."""
        do_build(prepare(ctx, config), no_cache)

    def confirm_warnings(cfg: Config, yes: bool) -> None:
        """Ask before creating a container when the config produced warnings."""
        if not cfg.warnings or yes:
            return
        if not stdin_is_tty():
            raise CasperError(
                f"{len(cfg.warnings)} warning(s) above; not continuing without confirmation "
                "(stdin is not a terminal). Fix them, or pass --yes to continue anyway."
            )
        if not typer.confirm(f"{len(cfg.warnings)} warning(s) above. Continue creating the container?", default=False):
            info("Aborted, nothing was changed")
            raise typer.Exit(1)

    def kept_paths(cfg: Config) -> list[str]:
        """Container paths of the mounted directories (their files survive a recreate)."""
        paths = []
        if cfg.kind == RELEASE:
            paths += [f"{cfg.home}/work", f"{cfg.home}/.Xilinx"]
        paths += [m.container for m in cfg.mounts]
        return [f"~{p[len(cfg.home):]}" if p.startswith(f"{cfg.home}/") else p for p in paths]

    def confirm_recreate(cfg: Config, own: podman.ContainerInfo, yes: bool) -> None:
        """Ask before removing an existing container: what is not in a mount is lost."""
        if yes:
            return
        kept = kept_paths(cfg)
        warn(
            f"Container {cfg.name} already exists ({own.state}). It will be removed and created again "
            f"from {cfg.path.name}:\n"
            "  - changes made in the container outside the mounted directories are lost\n"
            "    (e.g. packages installed with apt, edits in ~/toolflow or other files in the home directory)\n"
            "  - programs running in it and SSH/VNC sessions are stopped\n"
            + (f"  Kept: files in the mounted directories ({', '.join(kept)})\n" if kept
               else "  No directories are mounted, so nothing in the container is kept\n")
            + f"  To only restart it and keep its data, run `{tool} restart` instead."
        )
        if not stdin_is_tty():
            raise CasperError(
                f"Container {cfg.name} already exists; not recreating it without confirmation "
                "(stdin is not a terminal). Pass --yes to recreate it."
            )
        if not typer.confirm(f"Remove and recreate container {cfg.name}?", default=False):
            info("Aborted, nothing was changed")
            raise typer.Exit(1)

    def reserve_ports(cfg: Config, own: podman.ContainerInfo | None) -> dict[str, int]:
        """Pick the ports set to 0 and reserve all host ports in the shared registry, under its lock,
        so that `up` of another user (or another config) cannot pick the same ones, also while this
        image is being built. Returns the picked ports."""
        with portreg.lock() as reg:
            containers = podman.list_containers()
            portreg.prune_own(cfg, {c.name for c in containers}, reg)
            portreg.record_existing([c for c in containers if c.name != cfg.name], reg)
            taken = portreg.taken_by_others(cfg, reg)
            auto_ports = podman.pick_auto_ports(cfg, own, taken)  # ports.ssh / ports.vnc = 0
            for key, port in auto_ports.items():
                setattr(cfg, f"{key}_port", port)
            podman.check_ports_free(cfg, own, taken)
            portreg.reserve(cfg, reg)
        return auto_ports

    def recheck_ports(cfg: Config, own: podman.ContainerInfo | None, auto_ports: dict[str, int]) -> None:
        """Just before the container is created (after a possibly long build): check the ports again.
        A picked port that was taken meanwhile (by a program outside casperbox) is picked again."""
        with portreg.lock() as reg:
            taken = portreg.taken_by_others(cfg, reg)
            lost = {key.removeprefix("ports."): why for key, why in podman.port_problems(cfg, own, taken)
                    if key.removeprefix("ports.") in auto_ports}
            if not lost:
                podman.check_ports_free(cfg, own, taken)  # fixed ports: reports them all
                return
            old = {key: getattr(cfg, f"{key}_port") for key in lost}
            for key in lost:
                setattr(cfg, f"{key}_port", AUTO_PORT)
            repicked = podman.pick_auto_ports(cfg, own, taken)
            for key, port in repicked.items():
                setattr(cfg, f"{key}_port", port)
            podman.check_ports_free(cfg, own, taken)
            portreg.reserve(cfg, reg)
            save_ports(cfg.path, repicked, old)
        for key, why in lost.items():
            warn(f"{why}; picked ports.{key} = {repicked[key]} instead (saved in {cfg.path.name})")

    def require_ports(cfg: Config, own: podman.ContainerInfo | None) -> None:
        """ports.ssh and ports.vnc must be set: `up` does not choose host ports the user did not ask for."""
        if not cfg.missing_ports:
            return
        current = {p.container: p.host for p in own.ports if p.protocol == "tcp"} if own else {}
        lines = []
        for key, cport in (("ssh", SSH_CONTAINER_PORT), ("vnc", VNC_CONTAINER_PORT)):
            if key not in cfg.missing_ports:
                continue
            if cport in current:
                lines.append(f"{key} = {current[cport]:<22} # the port container {cfg.name} uses now")
            else:
                lines.append(f"{key} = 0{'':<22}# 0 = up picks the first free port from {AUTO_PORT_START[key]}")
        raise CasperError(
            f"{' and '.join(f'ports.{k}' for k in cfg.missing_ports)} must be set in {cfg.path.name}; "
            "the container is not started. Add to its [ports] section:\n\n[ports]\n" + "\n".join(lines)
            + "\n\n(a host port, or 0 to let up pick a free one and write it back)"
        )

    def do_up(cfg: Config, yes: bool) -> None:
        own = podman.get_container(cfg.name)
        if own:
            podman.check_owner(cfg, own)
        require_ports(cfg, own)
        podman.resolve_host_settings(cfg)  # interface name -> IP, RDMA device nodes (casperbox-base)
        if cfg.bind_name:
            info(f"ports.bind_address {cfg.bind_name} = {cfg.bind_address}")
        podman.check_host_display(cfg, own)
        podman.check_limits(cfg)
        podman.check_gpus(cfg)
        if own:
            confirm_recreate(cfg, own, yes)  # before a possibly long image build
        auto_ports = reserve_ports(cfg, own)
        if auto_ports:
            save_ports(cfg.path, auto_ports)
            info("Picked free host port(s) " + ", ".join(f"{k} {p}" for k, p in auto_ports.items())
                 + f"; saved in {cfg.path.name}")

        state = podman.image_state(cfg)
        if state == "missing":
            info(f"Image {cfg.image} not found, building it")
            do_build(cfg)
        elif state == "outdated":
            info(f"Image {cfg.image} is out of date (build files or settings changed), rebuilding it")
            do_build(cfg)
        podman.check_image_matches(cfg)

        if cfg.work_dir and not cfg.work_dir.exists():
            info(f"Creating work directory {cfg.work_dir}")
            cfg.work_dir.mkdir(parents=True)

        recheck_ports(cfg, own, auto_ports)
        if own:
            info(f"Recreating container {cfg.name}")
            podman.remove_container(cfg.name)
        podman.run(podman.run_args(cfg), env=podman.container_env(cfg))
        print_access(cfg, "is up")

    def print_access(cfg: Config, what: str) -> None:
        host = "localhost" if cfg.bind_address in ("0.0.0.0", "::") else cfg.bind_address
        cfg_arg = "" if cfg.path == Path.cwd() / default_name else f" -c {shlex.quote(str(cfg.path))}"
        typer.echo(f"\nContainer {cfg.name} {what} ({cfg.describe})")
        typer.echo(f"  SSH  : ssh -p {cfg.ssh_port} {cfg.user}@{host}")
        typer.echo(f"  VNC  : {host}:{cfg.vnc_port}")
        typer.echo(f"  Shell: {tool}{cfg_arg} shell")
        if cfg.gpus:
            typer.echo(f"  GPUs : {', '.join(cfg.gpus)}")
        if cfg.rdma:
            typer.echo(f"  RDMA : {', '.join(cfg.rdma)}")
        if cfg.host_network:
            typer.echo("  Network: host (all NICs of this machine are available in the container)")
        else:
            for p in cfg.extra_ports:
                typer.echo(f"  Port : {p.host} -> {p.container}/{p.protocol}")

    @app.command()
    def up(
        ctx: typer.Context,
        config: Path | None = config_opt,
        yes: Annotated[bool, typer.Option(
            "--yes", "-y", help="Do not ask for confirmation (warnings, recreating an existing container)")] = False,
    ) -> None:
        """Start the container (builds the image if missing or outdated; asks before recreating an existing one)."""
        cfg = prepare(ctx, config)
        confirm_warnings(cfg, yes)
        do_up(cfg, yes)

    @app.command()
    def down(ctx: typer.Context, config: Path | None = config_opt) -> None:
        """Stop and remove the container."""
        do_down(prepare(ctx, config))

    def do_down(cfg: Config) -> None:
        own = podman.get_container(cfg.name)
        if not own:
            info(f"Container {cfg.name} does not exist")
            return
        podman.check_owner(cfg, own)
        podman.remove_container(cfg.name)
        info(f"Container {cfg.name} removed")

    @app.command()
    def restart(ctx: typer.Context, config: Path | None = config_opt) -> None:
        """Stop and start the container again, keeping its data (config changes need `up`)."""
        cfg = prepare(ctx, config)
        own = podman.get_container(cfg.name)
        if not own:
            raise CasperError(f"Container {cfg.name} does not exist, please run: {tool} up")
        podman.check_owner(cfg, own)
        info(f"Restarting container {cfg.name} ({own.state}); its data is kept")
        podman.run(["podman", "restart", cfg.name])
        info(f"The container keeps the settings it was created with; run `{tool} up` to apply config changes")
        print_access(cfg, "restarted")

    @app.command()
    def shell(ctx: typer.Context, config: Path | None = config_opt) -> None:
        """Open a login shell in the container as the container user."""
        cfg = prepare(ctx, config)
        own = podman.get_container(cfg.name)
        if not own:
            raise CasperError(f"Container {cfg.name} does not exist, please run: {tool} up")
        if own.state != "running":
            raise CasperError(f"Container {cfg.name} is {own.state}, please run: {tool} up")
        podman.exec_(["podman", "exec", "-it", *podman.terminal_env(), "-u", cfg.user, "-w", cfg.home,
                      cfg.name, "bash", "-l"])

    @app.command()
    def status(ctx: typer.Context, config: Path | None = config_opt) -> None:
        """Show the image and container status."""
        cfg = prepare(ctx, config)
        image_note = {
            "missing": "not built",
            "outdated": f"out of date, `{tool} up` or `{tool} build` will rebuild it",
            "current": "up to date",
        }[podman.image_state(cfg)]
        typer.echo(f"{cfg.image}: {image_note}")
        own = podman.get_container(cfg.name)
        if not own:
            typer.echo(f"{cfg.name}: not created")
            return
        typer.echo(f"{own.name}: {own.status}")
        limits = podman.container_limits(own.name)
        typer.echo("  Limits: " + (", ".join(f"{k} {v}" for k, v in limits.items()) or "none"))
        if kind == DEV:
            gpus = [d.removeprefix("nvidia.com/gpu=") for d in podman.container_gpus(own.name)]
            typer.echo("  GPUs  : " + (", ".join(gpus) or "none"))
            rdma = [d.removeprefix("/dev/infiniband/") for d in podman.container_rdma(own.name)]
            typer.echo("  RDMA  : " + (", ".join(rdma) or "none"))
            typer.echo(f"  Network: {podman.container_network(own.name) or 'unknown'}")
        if own.ports:
            typer.echo("  Ports:")
            for p in own.ports:
                typer.echo(f"    {p.host} -> {p.container}/{p.protocol}")
        mounts = podman.container_mounts(own.name)
        if mounts:
            typer.echo("  Mounts:")
            width = max(len(m.source) for m in mounts)
            for m in mounts:
                typer.echo(f"    {m.source:<{width}} -> {m.destination} ({m.mode})")

    @app.command()
    def logs(
        ctx: typer.Context,
        config: Path | None = config_opt,
        follow: Annotated[bool, typer.Option("--follow", "-f", help="Follow log output")] = False,
    ) -> None:
        """Show the container logs."""
        cfg = prepare(ctx, config)
        cmd = ["podman", "logs"]
        if follow:
            cmd.append("-f")
        podman.exec_([*cmd, cfg.name])

    @app.command()
    def commit(
        ctx: typer.Context,
        image: Annotated[str | None, typer.Argument(
            help="Image name[:tag]; default localhost/<container>:snapshot-<date>-<time>")] = None,
        config: Path | None = config_opt,
        output: Annotated[Path | None, typer.Option(
            "--output", "-o", help="Also save the image to this tar file (load it with `podman load -i FILE`)")] = None,
        force: Annotated[bool, typer.Option("--force", help="Overwrite the --output file if it exists")] = False,
    ) -> None:
        """Save the container, with the changes made in it, as an image (optionally to a tar file)."""
        cfg = prepare(ctx, config)
        own = podman.get_container(cfg.name)
        if not own:
            raise CasperError(f"Container {cfg.name} does not exist, please run: {tool} up")
        podman.check_owner(cfg, own)
        if output:
            output = output.expanduser().resolve()
            if output.exists() and not force:
                raise CasperError(f"{output} already exists; use --force to overwrite it")
            if not output.parent.is_dir():
                raise CasperError(f"Directory does not exist: {output.parent}")
        image = image or f"localhost/{cfg.name.lower()}:snapshot-{datetime.now():%Y%m%d-%H%M%S}"

        kept = kept_paths(cfg)
        if kept:
            warn(f"Mounted directories are not part of the image: {', '.join(kept)}")
        warn("The image contains the container's passwords (user and VNC) and SSH host keys; "
             "only share it with people who may know them")
        info(f"Committing container {cfg.name} ({own.state}) to image {image}")
        podman.run(podman.commit_args(cfg.name, image))
        info(f"Image created: {image}")
        if output:
            if output.exists():
                output.unlink()
            info(f"Saving {image} to {output} (this can take a while)")
            podman.run(["podman", "save", "-o", str(output), image])
            info(f"Saved: {output}; load it on another machine with: podman load -i {output.name}")

    @app.command("config")
    def config_cmd(ctx: typer.Context, config: Path | None = config_opt) -> None:
        """Show the resolved config and the podman commands (passwords masked)."""
        cfg = load(ctx, config)
        rows = [("config", str(cfg.path))]
        if cfg.kind == RELEASE:
            rows.append(("toolflow", f"{cfg.version} ({cfg.toolflow.source})"))
            rows.append(("dockerfile", str(cfg.dockerfile)))
            rows.append(("pkgs.list", str(cfg.toolflow.pkgs_list)))
            rows.append(("patches", " ".join(p.name for p in cfg.toolflow.patch_scripts) or "-"))
        else:
            rows += [("os", cfg.base_image), ("packages", " ".join(cfg.packages) or "-")]
            rows += [("apt repo", f"{r.name}: {r.url} {r.suite or '<codename>'} {' '.join(r.components)}".rstrip()
                      + (" (key fingerprint checked)" if r.key_fingerprint else ""))
                     for r in cfg.apt_repos] or [("apt repos", "-")]
            rows += [("tool", f"{t.name}{' ' + t.version if t.version else ''} ({t.run_as})") for t in cfg.tools] \
                or [("tools", "-")]
        rows.append(("apt mirror", cfg.apt_mirror or "default"))
        rows += [
            ("image", cfg.image),
            ("container", cfg.name),
            ("user", f"{cfg.user} ({os.getuid()}:{os.getgid()})"),
        ]
        if cfg.kind == RELEASE:
            rows += [
                ("vivado", f"{cfg.vivado_dir} ({cfg.vivado_mount})"),
                ("license", str(cfg.license_dir)),
                ("work", str(cfg.work_dir)),
            ]
        rows.append(("ports", ", ".join(
            f"{key} " + ("missing (required by up)" if key in cfg.missing_ports
                         else f"auto (first free from {AUTO_PORT_START[key]}, picked by up)" if port == AUTO_PORT
                         else str(port))
            for key, port in (("ssh", cfg.ssh_port), ("vnc", cfg.vnc_port)))))
        rows.append(("limits", " ".join(podman.limit_args(cfg)) or "none"))
        if kind == DEV:
            rows.append(("gpus", ", ".join(cfg.gpus) or "none"))
            rows.append(("rdma", ", ".join(cfg.rdma) or "none"))
        rows.append(("network", podman.pasta_network(cfg)))
        if cfg.bind_name:
            try:
                podman.resolve_bind_address(cfg)
                rows.append(("bind", f"{cfg.bind_name} = {cfg.bind_address}"))
            except CasperError as e:
                warn(str(e))
        if cfg.rdma:
            try:
                cfg.rdma_paths = podman.rdma_devices(cfg.rdma)
                rows.append(("rdma nodes", " ".join(cfg.rdma_paths)))
            except CasperError as e:
                warn(str(e))
        width = max(len(k) for k, _ in rows)
        for k, v in rows:
            typer.echo(f"{k:<{width}}  {v}")

        typer.echo("\nenvironment:")
        for k, v in podman.container_env(cfg).items():
            typer.echo(f"  {k}={'******' if k in podman.SECRET_ENV else v}")
        typer.echo("\nbuild (CONTEXT: temporary copy of " + ", ".join(
            f"{name}/ <- {src}" for name, src in cfg.build_sources)
            + (", tools/ <- [[tools]]" if kind == DEV else "") + "):")
        typer.echo("  " + shlex.join(podman.build_args(cfg, Path("CONTEXT"))))
        typer.echo("\nrun:")
        typer.echo("  " + shlex.join(podman.run_args(cfg)))

    @app.command()
    def ps() -> None:
        """List all containers created by this tool."""
        podman.check_dependencies()
        containers = [c for c in podman.list_containers() if c.kind == kind]
        if not containers:
            typer.echo(f"No {tool} containers")
            return
        label, header = (podman.LABEL_TOOLFLOW, "TOOLFLOW") if kind == RELEASE else (podman.LABEL_OS, "OS")
        rows = [("NAME", header, "STATUS", "PORTS", "CONFIG")]
        for c in containers:
            ports = ",".join(f"{p.host}->{p.container}/{p.protocol}" for p in c.ports)
            if c.labels.get(podman.LABEL_HOST_PORTS):
                ports += " (host network)"
            rows.append((c.name, c.labels.get(label, ""), c.status, ports, c.config_path))
        _print_table(rows)

    return app


app = make_app(RELEASE)
dev_app = make_app(DEV)


def _run(typer_app: typer.Typer) -> None:
    try:
        typer_app()
    except CasperError as e:
        error(str(e))
        sys.exit(1)


def main() -> None:
    _run(app)


def main_dev() -> None:
    """The `casperbox-base` command."""
    _run(dev_app)


if __name__ == "__main__":
    main()
