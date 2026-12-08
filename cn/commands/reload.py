"""reload: edit a shader while each world runs and check the live reload.

Each world is opened as a session of `cn serve`, which draws only the frames the
tool asks for. Once the frame settles, the tool takes two screenshots to measure
how much the scene moves on its own, replaces `--find` with `--replace` in
`--shader` (a file under the engine's HLSL sources), reloads and screenshots
again; then it restores the file, reloads once more and takes a last screenshot.
Each reload is waited for in the log, then the frame settles before its
screenshot.

The original file is kept beside the outputs until it is restored, so a run
killed mid-edit leaves a copy to restore from; the next run refuses to start
while the file differs from it.

The run fails on an edit the frame does not show above the scene's own motion,
a restored frame that does not come back within it, a rebuild that failed or
did not run, a server that does not exit when asked, or a panic, an engine
assertion or a validation message in the log.

The engine reads shader sources from the tree it was built in, so `--bin` must
name a binary built from this checkout.

The scene's own motion is measured over one settle, between the first two
screenshots; a scene whose motion grows over the longer span to the restored
frame can fail the restore.
"""

import json
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import common, image, launch, repo, verdict

NAME = "reload"

# Where the engine reads shader sources from on a reload, under the checkout.
HLSL = Path("crates") / "concinnity-engine" / "src" / "render" / "shader" / "hlsl"

DEFAULT_PORT = 8777

# Frames the scene settles for before a screenshot: past the warm-up the first
# time, and after a rebuild long enough for temporal history to clear.
DEFAULT_SETTLE = 240

# How long one call may take.
CALL_TIMEOUT = 120.0

# How long a rebuild may take to show in the log once asked for.
REBUILD_TIMEOUT = 120.0

# How long the server has to exit once its stdin closes.
SHUTDOWN_TIMEOUT = 30.0

# Makes the tool the client on the server's stdin, whose closing ends the server.
# A notification, so nothing is answered into the log.
HELLO = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'

# The log lines the engine writes when a reload finishes.
REBUILT = "hot-reload: shader pipelines rebuilt"
FAILED = "hot-reload: shader rebuild failed"

# An edit must move the frame by more than this many times the scene's own
# motion between two shots, plus `MIN_RMSE`; a restored frame must stay within it.
MARGIN = 2.0
MIN_RMSE = 0.003

# Pixels the edited and restored frames must differ by.
MIN_CHANGED = 100


def add_parser(sub):
    parser = sub.add_parser(NAME, help="edit a shader mid-run and check the live reload", description=__doc__)
    common.add_launch(parser)
    common.add_binary(parser)
    common.add_validation(parser)
    parser.add_argument("--shader", required=True, help=f"the file under {HLSL.as_posix()} to edit, e.g. glass.hlsl")
    parser.add_argument("--find", required=True, help="text the edit replaces; must occur once")
    parser.add_argument("--replace", required=True, help="what replaces it")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="the port to serve on (default %(default)s)")
    parser.add_argument("--settle", type=int, default=DEFAULT_SETTLE, help="frames before each screenshot")
    parser.set_defaults(run=run)


class Edit:
    """One text replacement in a file, byte for byte, with the original kept at
    `backup` until it is restored."""

    def __init__(self, path, find, replace, backup):
        self.path = Path(path)
        self.backup = Path(backup)
        if not self.path.is_file():
            raise verdict.Precondition(f"no shader {self.path.name} under {self.path.parent}")
        if find == replace:
            raise verdict.Precondition("--find and --replace are the same text")
        self.original = self.path.read_bytes()
        if self.backup.is_file():
            if self.backup.read_bytes() != self.original:
                raise verdict.Precondition(
                    f"an earlier run left {self.path.name} edited; restore it from {self.backup} or delete that copy"
                )
            self.backup.unlink()
        find, replace = find.encode(), replace.encode()
        if self.original.count(find) != 1:
            raise verdict.Precondition(f"{self.path.name}: the text to replace must occur exactly once")
        self.edited = self.original.replace(find, replace)

    def apply(self):
        if self.path.read_bytes() != self.original:
            raise verdict.ToolError(f"{self.path.name} changed before the edit; left as is")
        self.backup.parent.mkdir(parents=True, exist_ok=True)
        self.backup.write_bytes(self.original)
        self.path.write_bytes(self.edited)

    def restore(self):
        """Put the original back if the file still holds the edit. Returns a
        problem when something else changed it meanwhile. A no-op before an
        edit was applied."""
        if not self.backup.is_file():
            return None
        current = self.path.read_bytes()
        if current == self.edited:
            self.path.write_bytes(self.original)
        elif current != self.original:
            return (verdict.FAIL, f"{self.path.name} changed during the run; left as is, original at {self.backup}")
        self.backup.unlink(missing_ok=True)
        return None


class Api:
    """A running `cn serve`: one tool call at a time."""

    def __init__(self, port, urlopen=urllib.request.urlopen):
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.urlopen = urlopen

    def step(self, frames):
        self.call("session-step", {"frames": frames})

    def call(self, name, arguments=None, timeout=CALL_TIMEOUT):
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }
        ).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        with self.urlopen(request, timeout=timeout) as response:
            reply = json.loads(response.read().decode())
        if "error" in reply:
            error = reply["error"]
            message = error.get("message", error) if isinstance(error, dict) else error
            raise verdict.ToolError(f"{name}: {message}")
        result = reply.get("result", {})
        text = "".join(part.get("text", "") for part in result.get("content", []))
        if result.get("isError"):
            raise verdict.ToolError(f"{name}: {text}")
        return text

    def wait_ready(self, child, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise verdict.ToolError(f"the server exited with {child.returncode} before it answered")
            try:
                self.call("session-status")
                return
            except (urllib.error.URLError, OSError):
                time.sleep(1.0)
        raise verdict.Stall(f"the server did not answer within {timeout:.0f}s")


def rebuilds(log):
    """`(rebuilt, failed)`: the reloads the log shows finished."""
    return log.count(REBUILT), log.count(FAILED)


def reload_shaders(api, read_log, settle):
    """Reload and draw until the log shows it, then let the frame settle."""
    before = sum(rebuilds(read_log()))
    api.call("reload-shaders")
    deadline = time.monotonic() + REBUILD_TIMEOUT
    while sum(rebuilds(read_log())) == before:
        if time.monotonic() > deadline:
            raise verdict.ToolError(f"no rebuild in the log within {REBUILD_TIMEOUT:.0f}s of reload-shaders")
        api.step(1)
    api.step(settle)


def session(api, edit, shots, read_log, settle):
    """Two shots of the settled frame, one with the edit reloaded, and one
    after it is restored and reloaded. Restores the file on every path."""
    api.step(settle)
    api.call("screenshot", {"path": str(shots[0])})
    api.step(settle)
    api.call("screenshot", {"path": str(shots[1])})
    try:
        edit.apply()
        reload_shaders(api, read_log, settle)
        api.call("screenshot", {"path": str(shots[2])})
    finally:
        problem = edit.restore()
    if problem is not None:
        raise verdict.ToolError(problem[1])
    reload_shaders(api, read_log, settle)
    api.call("screenshot", {"path": str(shots[3])})


def judge(noise, edited, restored, apart):
    """Problems with the edited and restored frames, each scored against the
    settled frame, given the scene's own motion `noise` between two shots and
    how far apart the edited and restored frames are."""
    if None in (noise, edited, restored, apart):
        return [(verdict.FAIL, "screenshot sizes differ")]
    floor = MARGIN * noise["rmse"] + MIN_RMSE
    found = []
    if edited["rmse"] <= floor or apart["changed"] < MIN_CHANGED:
        found.append((verdict.FAIL, f"the edit does not show ({image.describe(edited)}; floor rmse {floor:.4f})"))
    if restored["rmse"] > floor:
        found.append(
            (verdict.FAIL, f"the restored frame did not come back ({image.describe(restored)}; floor rmse {floor:.4f})")
        )
    return found


def log_problems(log):
    """A rebuild that failed, or a count other than the edit's and the restore's."""
    rebuilt, failed = rebuilds(log)
    found = [(verdict.FAIL, line.strip()[-200:]) for line in log.splitlines() if FAILED in line][:3]
    if failed == 0 and rebuilt != 2:
        found.append((verdict.FAIL, f"{rebuilt} rebuilds in the log, expected 2"))
    return found


def open_session(api, world, opts):
    arguments = {"file": str(world), "hud": opts.hud}
    if opts.quality is not None:
        arguments["graphics_quality"] = opts.quality
    api.call("session-open", arguments, timeout=opts.timeout)


def shutdown(child):
    """Speak on the server's stdin and close it, which closes its session and
    ends it; a problem when it does not."""
    try:
        child.stdin.write(HELLO)
        child.stdin.close()
    except OSError:
        pass  # Already gone, which its exit code tells.
    try:
        child.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return [(verdict.FAIL, f"did not exit within {SHUTDOWN_TIMEOUT:.0f}s of its stdin closing")]
    return []


def launch_for(world, binary, out, opts):
    return launch.Launch(
        binary=binary,
        world=world,
        out=out,
        graphics_api=opts.api,
        validation=opts.validation,
        log_name=f"{world.stem}.log",
        timeout=opts.timeout,
        command=launch.SERVE,
        http_port=opts.port,
    )


def run_world(plan, edit, cwd, opts):
    stem = plan.world.stem
    shots = [plan.out / f"{stem}.{tag}.png" for tag in ("before", "still", "edited", "restored")]

    def read_log():
        return plan.log_path.read_text(errors="replace")

    api = Api(opts.port)
    found = []
    started = time.monotonic()
    with launch.client(plan, cwd) as child:
        try:
            api.wait_ready(child, opts.timeout)
            open_session(api, plan.world, opts)
            session(api, edit, shots, read_log, opts.settle)
            noise = image.score(shots[0], shots[1])
            edited, restored = image.score(shots[1], shots[2]), image.score(shots[1], shots[3])
            for tag, score in (("still", noise), ("edited", edited), ("restored", restored)):
                verdict.say(f"  {stem}: {tag:8s} {image.describe(score)}")
            found += judge(noise, edited, restored, image.score(shots[2], shots[3]))
        except verdict.ToolError as e:
            found.append((e.code, str(e)))
        finally:
            problem = edit.restore()
            if problem is not None and problem not in found:
                found.append(problem)
            found += shutdown(child)
    outcome = launch.outcome(plan, child, started)
    verdict.say(launch.describe(outcome))
    return found + launch.problems(outcome) + log_problems(outcome.log)


def require_this_tree(binary, checkout):
    """Refuse a binary built from another tree, such as an `ab` snapshot's under
    the scratch directory; one built from this checkout's sources elsewhere
    cannot be told apart, so the help asks for it."""
    if Path(repo.scratch(checkout)).resolve() in Path(binary).resolve().parents:
        raise verdict.Precondition(
            "the engine reloads shaders from the tree it was built in; --bin must be built from this checkout"
        )


def stop_on_sigterm():
    def handler(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handler)


def run(opts):
    stop_on_sigterm()
    if opts.flags:
        raise verdict.Precondition("reload takes no launch flags after --: a session opens with its own options")
    checkout = repo.root(opts.repo)
    worlds = common.worlds(opts.worlds)
    out = common.out_dir(opts, checkout, NAME)
    edit = Edit(checkout / HLSL / opts.shader, opts.find, opts.replace, out / f"{opts.shader}.orig")
    binary = common.current_binary(opts, checkout)
    require_this_tree(binary, checkout)
    out.mkdir(parents=True, exist_ok=True)
    cwd = common.run_cwd(checkout, "current")
    codes = [
        common.report_problems(world.stem, run_world(launch_for(world, binary, out, opts), edit, cwd, opts))
        for world in worlds
    ]
    return verdict.worst(codes)
