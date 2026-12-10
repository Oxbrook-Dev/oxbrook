#!/usr/bin/env python3
"""Fail when a change makes a hot path slower than the last release.

    bench/guard.py --base .venv-base-0.5.0/bin/python          # main vs 0.5.0
    bench/guard.py --base .venv-base-0.5.0/bin/python --current .venv-base-0.5.0/bin/python
                                                               # A/A: the noise band

`make bench-guard` builds the base environment from PyPI and runs this.

Both versions run bench/guard_app.py side by side, one port each, and every
scenario is measured on both in alternating order, round after round. A
regression is judged on the paired ratio of each round (current over base,
measured seconds apart), and the median of those, so drift in the machine's
state across a run cancels instead of landing on one side. Absolute numbers
from different sessions are never compared: on one laptop only a ratio from
one session means anything.

Exit status: 0 when every scenario is within tolerance, 1 when one is slower,
2 on bad arguments or a server that would not start, 3 on an unfit host with
--strict.
"""
import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard_app import KEY
from machine import Session
from run import oha, wait_port

ROOT = Path(__file__).resolve().parent.parent
BASE_PORT, CURRENT_PORT = 8791, 8792

POST_JSON = ["-m", "POST", "-H", "content-type: application/json",
             "-d", '{"name":"ada","age":36,"email":"ada@example.com"}']

#: name -> (path, extra oha arguments, the one status every response must have).
#: A scenario that starts answering errors is measuring the wrong thing, so
#: the status is checked, not assumed.
SCENARIOS: dict[str, tuple[str, list[str], str]] = {
    "hello":       ("/", [], "200"),
    "path param":  ("/users/42", [], "200"),
    "query":       ("/search?q=abc&limit=5", [], "200"),
    "json body":   ("/users", POST_JSON, "200"),
    "header":      ("/headers", ["-H", "x-request-id: 3f2a"], "200"),
    "depends":     ("/depends", [], "200"),
    "auth + mw":   ("/private/me", ["-H", f"x-api-key: {KEY}"], "200"),
    "gzip json":   ("/items", ["-H", "accept-encoding: gzip"], "200"),
    "static 2k":   ("/static/small.txt", [], "200"),
    "not found":   ("/nope", [], "404"),
}


def describe(py: str) -> dict:
    """The Oxbrook an interpreter imports, and where from."""
    out = subprocess.run(
        [py, "-c", "import json, sys, oxbrook; print(json.dumps({'version': "
         "oxbrook.__version__, 'path': oxbrook.__file__, "
         "'gil': sys._is_gil_enabled(), 'python': sys.version}))"],
        capture_output=True, text=True, cwd=ROOT / "bench",
    )
    if out.returncode != 0:
        sys.exit(f"{py} cannot import oxbrook:\n{out.stderr.strip()[-600:]}")
    facts = json.loads(out.stdout)
    # An editable install imports from this checkout; a release from site-packages.
    facts["source"] = "this checkout" if str(ROOT) in facts["path"] and \
        "site-packages" not in facts["path"] else "installed"
    return facts


def start(py: str, port: int, workers: int | None) -> subprocess.Popen:
    cmd = [py, "bench/guard_app.py", "--port", str(port)]
    if workers:
        cmd += ["--workers", str(workers)]
    proc = subprocess.Popen(cmd, cwd=ROOT, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if not wait_port(port, proc):
        err = proc.stderr.read() if proc.stderr else ""
        stop(proc)
        sys.stderr.write(f"{py} did not start the guard app:\n{err.strip()[-800:]}\n")
        sys.exit(2)
    return proc


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGINT)
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def measure(port: int, scenario: str, seconds: int, conns: int) -> dict:
    path, extra, status = SCENARIOS[scenario]
    r = oha(f"http://127.0.0.1:{port}{path}", seconds, conns, extra)
    codes = {str(k): v for k, v in r.get("statusCodeDistribution", {}).items()}
    if set(codes) != {status}:
        sys.exit(f"{scenario} on port {port} answered {codes}, expected only {status}")
    p = r["latencyPercentiles"]
    return {"rps": r["summary"]["requestsPerSec"], "p50_ms": p["p50"] * 1000,
            "p99_ms": p["p99"] * 1000}


def paired_ratio(sides: dict[str, list[dict]]) -> float:
    """Current over base, per round, then the median: each pair was measured
    seconds apart, so the machine's drift over the run cancels within it."""
    return statistics.median(cur["rps"] / bas["rps"]
                             for bas, cur in zip(sides["base"], sides["current"], strict=True))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True, help="interpreter with the release to compare with")
    ap.add_argument("--current", default=str(ROOT / ".venv" / "bin" / "python"),
                    help="interpreter with the build under test (default: .venv)")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--duration", type=int, default=2, help="seconds per measurement")
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--conns", type=int, default=64)
    ap.add_argument("--workers", type=int, default=None,
                    help="worker loops for both servers (default: detected)")
    ap.add_argument("--tolerance", type=float, default=0.05,
                    help="largest slowdown accepted, as a fraction (default: 0.05)")
    ap.add_argument("--strict", action="store_true",
                    help="refuse to measure when the host fails preflight")
    ap.add_argument("scenarios", nargs="*", help=f"a subset of: {', '.join(SCENARIOS)}")
    args = ap.parse_args()

    names = args.scenarios or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        ap.error(f"unknown scenario(s) {unknown}; choose from {list(SCENARIOS)}")

    base_py = str(Path(args.base).absolute())
    current_py = str(Path(args.current).absolute())
    base, current = describe(base_py), describe(current_py)
    # The interpreter is half of what is measured: 3.14.7 against 3.14.8, or a
    # GIL build against a free-threaded one, is not a comparison of Oxbrooks.
    if (base["python"], base["gil"]) != (current["python"], current["gil"]):
        sys.exit(f"the two interpreters differ:\n  base:    {base['python']}\n"
                 f"  current: {current['python']}\nbuild the base environment with "
                 f"the same Python (make bench-guard does)")

    session = Session("guard", executable=current_py, conns=args.conns, strict=args.strict)
    session.announce()
    print(f"base   : oxbrook {base['version']} ({base['source']})  {base_py}")
    print(f"current: oxbrook {current['version']} ({current['source']})  {current_py}")
    print(f"load   : {args.conns} conns, {args.rounds} rounds x {args.duration}s per side, "
          f"tolerance {args.tolerance:.0%}\n", flush=True)

    procs = {"base": start(base_py, BASE_PORT, args.workers),
             "current": start(current_py, CURRENT_PORT, args.workers)}
    ports = {"base": BASE_PORT, "current": CURRENT_PORT}
    samples: dict[str, dict[str, list[dict]]] = {n: {"base": [], "current": []} for n in names}

    def rounds(which: list[str], count: int, label: str) -> None:
        for rnd in range(count):
            # Alternate which side goes first, so neither always runs on the
            # warmer (or more throttled) half of the pair.
            order = ("base", "current") if rnd % 2 == 0 else ("current", "base")
            for name in which:
                for side in order:
                    samples[name][side].append(
                        measure(ports[side], name, args.duration, args.conns))
            print(f"  {label} {rnd + 1}/{count} done", flush=True)

    rechecked: list[str] = []
    try:
        for name in names:
            for side in ("base", "current"):
                measure(ports[side], name, args.warmup, args.conns)
        rounds(names, args.rounds, "round")
        # A scenario over the line gets as many rounds again before the
        # verdict. The A/A run's worst scenario (a small static file) drifts
        # about 5% on its own, so one unlucky set of pairs must not fail a run;
        # a real regression survives a second look.
        rechecked = [n for n in names if paired_ratio(samples[n]) < 1 - args.tolerance]
        if rechecked:
            print(f"  rechecking {', '.join(rechecked)}", flush=True)
            rounds(rechecked, args.rounds, "recheck")
    finally:
        for proc in procs.values():
            stop(proc)

    rows, failed = [], []
    print(f"\n{'scenario':<13}{'base req/s':>12}{'current':>12}{'ratio':>8}"
          f"{'range':>15}{'p99 base':>10}{'p99 cur':>9}  verdict")
    for name in names:
        b, c = samples[name]["base"], samples[name]["current"]
        paired = [cur["rps"] / bas["rps"] for bas, cur in zip(b, c, strict=True)]
        ratio = paired_ratio(samples[name])
        row = {
            "scenario": name,
            "base_rps": statistics.median(s["rps"] for s in b),
            "current_rps": statistics.median(s["rps"] for s in c),
            "ratio": ratio,
            "paired": paired,
            "base_p99_ms": statistics.median(s["p99_ms"] for s in b),
            "current_p99_ms": statistics.median(s["p99_ms"] for s in c),
            "samples": {"base": b, "current": c},
            "rechecked": name in rechecked,
        }
        slower = ratio < 1 - args.tolerance
        row["verdict"] = "SLOWER" if slower else "ok"
        if slower:
            failed.append(name)
        rows.append(row)
        spread = f"{min(paired):.2f}-{max(paired):.2f}"
        print(f"{name:<13}{row['base_rps']:>12,.0f}{row['current_rps']:>12,.0f}"
              f"{ratio:>8.3f}{spread:>15}{row['base_p99_ms']:>10.2f}"
              f"{row['current_p99_ms']:>9.2f}  {row['verdict']}")

    out = session.finish({"args": vars(args), "base": base, "current": current,
                          "rows": rows, "failed": failed})
    print(f"\nsaved {out.relative_to(ROOT)}")
    if failed:
        print(f"\nRESULT: FAIL, slower than {base['version']} beyond "
              f"{args.tolerance:.0%}: {', '.join(failed)}")
        sys.exit(1)
    print(f"\nRESULT: PASS, no scenario slower than {base['version']} beyond {args.tolerance:.0%}")


if __name__ == "__main__":
    main()
