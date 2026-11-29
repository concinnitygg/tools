"""One guarded `cn` launch, and what its log says about it.

A launch is one client: never stacked on another, force-killed and verified
dead on every exit path. Most commands run a world's benchmark, which ends by
itself under a hard timeout; `reload` runs it under `cn run` with the debug
server on and stops it there.

Each launch runs in a working directory of its own with the repository's
content directories linked in. The directory keeps its shader and pipeline
caches between launches, but never its persisted settings, which would
otherwise beat the world and the launch flags without a word in the log.
"""

import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import fs, logscan, proc, report, verdict

# Repository directories a .jsonl file names its files under, relative to the cwd.
LINKED = ("assets", "worlds", "examples")

# What a run persists from one launch to the next under its cwd.
SETTINGS = Path("settings")

# The first launch bakes a 4K HDRI and compiles every pipeline cold, so the cap
# is generous: the failures it guards against are hangs, not slow starts.
TIMEOUT = 900.0

# The `cn` subcommands a launch runs: the benchmark, which ends by itself, or a
# run, which ends when its debug client stops it.
BENCH = "bench"
RUN = "run"


@dataclass
class Launch:
    binary: Path
    world: Path
    out: Path
    stop_at: float = None
    # (seconds, file name) pairs, written under `out`.
    shots: list = field(default_factory=list)
    graphics_api: str = None
    graphics_quality: str = None
    validation: bool = None
    # Whether the stats HUD shows. Off by default: captures stay comparable and
    # frames are timed without it.
    hud: bool = False
    # Further launch flags, passed through as given.
    flags: list = field(default_factory=list)
    log_name: str = "run.log"
    timeout: float = TIMEOUT
    command: str = BENCH
    # The debug server's port, on for a run a debug client drives.
    debug_port: int = None

    @property
    def log_path(self):
        return Path(self.out) / self.log_name


@dataclass
class Outcome:
    launch: Launch
    exit_code: int
    seconds: float
    log: str

    @property
    def backend(self):
        return logscan.detect_backend(self.log)

    @property
    def report(self):
        return report.parse(self.log)


def seconds_arg(seconds):
    return f"{seconds:g}"


def head(launch):
    """The subcommand and what only it takes: a benchmark's stop and shots."""
    args = [launch.command, "-f", str(launch.world)]
    if launch.command != BENCH:
        return args
    args += ["--screenshots-dir", str(launch.out)]
    if launch.stop_at is not None:
        args += ["--stop-at", seconds_arg(launch.stop_at)]
    for seconds, name in launch.shots:
        args += ["--screenshot-at", f"{seconds_arg(seconds)}:{name}"]
    return args


def flags(launch):
    """The launch flags every subcommand takes, then the passed-through ones."""
    args = ["--hud" if launch.hud else "--no-hud"]
    if launch.graphics_api is not None:
        args += ["--graphics-api", launch.graphics_api]
    if launch.graphics_quality is not None:
        args += ["--graphics-quality", launch.graphics_quality]
    if launch.validation is not None:
        args.append("--graphics-validation" if launch.validation else "--no-graphics-validation")
    if launch.debug_port is not None:
        args += ["--debug-port", str(launch.debug_port)]
    return args + list(launch.flags)


def argv(launch):
    """The `cn` arguments `launch` runs with."""
    return head(launch) + flags(launch)


def prepare_cwd(repo, cwd):
    """Make `cwd` ready for a launch: content linked in, no persisted settings."""
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    for name in LINKED:
        source = Path(repo) / name
        if source.is_dir():
            fs.link_dir(source, cwd / name)
    settings = cwd / SETTINGS
    if settings.is_dir():
        shutil.rmtree(settings)
    elif settings.exists():
        settings.unlink()
    return cwd


def require_free_port(port):
    """Refuse a port something already listens on. A connect rather than a
    bind, which a closed listener's lingering socket would fail."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(2.0)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise verdict.Precondition(f"port {port} in use")


@contextmanager
def client(launch, cwd):
    """`launch` started in `cwd` as the only client, on a free debug port when
    it serves one, force-killed and verified dead when the block ends."""
    proc.require_executable(launch.binary)
    proc.require_free(launch.binary)
    if launch.debug_port is not None:
        require_free_port(launch.debug_port)
    for _, name in launch.shots:
        (Path(launch.out) / name).unlink(missing_ok=True)
    verdict.say(f"launching {launch.binary} {' '.join(argv(launch))}")
    child, handle = proc.launch(launch.binary, argv(launch), cwd, launch.log_path)
    try:
        yield child
    finally:
        handle.close()
        if child.poll() is None:
            child.kill()
        if not proc.force_kill(launch.binary):
            raise verdict.ToolError("client survived SIGKILL", code=verdict.WEDGED)


# Seconds a killed client has to be reaped.
REAP_TIMEOUT = 30.0


def outcome(launch, child, started):
    """The finished `child` of `launch`, with its log."""
    try:
        code = child.wait(timeout=REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise verdict.ToolError("client did not exit after SIGKILL", code=verdict.WEDGED) from None
    log = launch.log_path.read_text(errors="replace")
    return Outcome(launch, code, time.monotonic() - started, log)


def run(launch, cwd):
    """Run `launch` to its end in `cwd`. Raises on a stall or a wedged client."""
    started = time.monotonic()
    stalled = False
    with client(launch, cwd) as child:
        try:
            child.wait(timeout=launch.timeout)
        except subprocess.TimeoutExpired:
            stalled = True
    if stalled:
        raise verdict.Stall(f"run exceeded {launch.timeout:.0f}s; log: {launch.log_path}")
    return outcome(launch, child, started)


def problems(outcome, measured=False):
    """What went wrong in a finished run, worst first, as `(code, text)` pairs.

    `measured` asks that the run's frame report measured something comparable.
    """
    found = []
    log = outcome.log
    if outcome.exit_code != 0:
        found.append((verdict.FAIL, f"exited with {outcome.exit_code}"))
    for line in logscan.panics(log)[:3]:
        found.append((verdict.FAIL, f"panic: {line.strip()}"))
    for line in logscan.assertions(log)[:3]:
        found.append((verdict.FAIL, f"assertion: {line.strip()}"))
    for count, shape in logscan.collapse(logscan.findings(log, outcome.backend), limit=5):
        found.append((verdict.FAIL, f"validation x{count}: {shape}"))
    for _, name in outcome.launch.shots:
        if not (Path(outcome.launch.out) / name).is_file():
            found.append((verdict.FAIL, f"no screenshot {name}"))
    if measured and (why := report.problem(outcome.report)) is not None:
        found.append((verdict.INCONCLUSIVE, why))
    return found


def describe(outcome):
    """One line naming what ran and on what."""
    validation = logscan.layer_loaded(outcome.log, outcome.backend)
    layer = {True: "validation on", False: "validation off", None: "validation unknown"}[validation]
    return (
        f"{Path(outcome.launch.world).name}: {outcome.backend}, {layer}, "
        f"{outcome.seconds:.0f}s, log {outcome.launch.log_path}"
    )
