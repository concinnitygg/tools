# Concinnity tools

Scripts for building and testing the engine.

## Files

| Path           | What it is                                                                           |
| -------------- | ------------------------------------------------------------------------------------ |
| `cn.py`        | Entry point for the test tools below.                                                |
| `cn/`          | Their package: the guarded launch, log and report reading, image scoring, snapshots. |
| `cn/commands/` | One module per command.                                                              |
| `cn/tests/`    | Unit tests: `python3 -m unittest discover -s cn/tests -t .`                          |

## Test tools

| Command                   | What it does                                                                                                                                                        |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `capture FILE...`         | Saves the frame `--at` seconds in (default 4) and fails on a nonzero exit, a panic, an engine assertion, any validation message, or a missing screenshot.           |
| `bench FILE...`           | Runs each benchmark with validation off; prints each run's whole-run row and saves the parsed reports to `bench.json`. A run that measured nothing is INCONCLUSIVE. |
| `reload FILE... --shader` | Edits `--shader` mid-run, reloads, restores and reloads; fails on an edit that does not show, a restore that does not return, a failed rebuild, or a capture check. |
| `snapshot NAME`           | Copies the files git would track to `tmp/cn/snapshots/NAME`. Take one before changing code.                                                                         |
| `ab FILE... --base NAME`  | Builds the snapshot and the checkout, alternates benchmark runs between them, and reports the image score of their frames and the change in median frame costs.     |
| `diff A B`                | Scores two PNGs, or the same-named PNGs of two directories. Launches made by `cn` hide the stats HUD unless given `--hud`.                                          |

Commands that run files build `target/debug/concinnity` first unless `--bin`
names a binary, and take `--api`, `--quality` and `--hud` (the stats HUD is
hidden otherwise). Except with `reload`, any other `cn` launch flag follows a
`--`:

```
python3 cn.py capture showcase.jsonl
python3 cn.py capture showcase.jsonl --api vulkan -- --hide-pass ssao
python3 cn.py bench examples/planet/planet.jsonl --stop-at 30
python3 cn.py reload glass.jsonl --api directx --shader glass.hlsl \
    --find "return color;" --replace "return color * 2.0;"
python3 cn.py snapshot before
python3 cn.py ab showcase.jsonl outside.jsonl --base before
python3 cn.py diff tmp/cn/ab/base tmp/cn/ab/after
```

Exit codes: `0` pass, `1` fail, `4` inconclusive, `90` a client was already
running, `91` precondition failed, `98` hard timeout, `99` the client survived
SIGKILL.
