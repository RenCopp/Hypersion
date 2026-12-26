"""SPRT (Sequential Probability Ratio Test) harness for Hypersion development.

Wraps cutechess-cli with a sane default config and parses output live so
each candidate vs baseline test produces a clean PASS / FAIL / INCONCLUSIVE
verdict plus the final ELO +- error.

Usage
-----
  # standard test: candidate exe vs baseline exe, SPRT [0, 15]
  py sprt.py --new dist\\Hypersion_candidate.exe --old testing\\Hypersion_baseline.exe

  # custom bounds (e.g. looking for big regression)
  py sprt.py --new ... --old ... --elo0 -10 --elo1 0

  # quick fixed-game match (no SPRT, just N games + ELO)
  py sprt.py --new ... --old ... --games 200 --no-sprt

  # null sanity test: same exe vs itself should accept H0 or hit the cap
  py sprt.py --new dist\\Hypersion.exe --old dist\\Hypersion.exe --null

Standard local SPRT bounds we use throughout the project:
  elo0 = 0      (H0: no improvement)
  elo1 = 15     (H1: at least +15 ELO)
  alpha = beta = 0.05

The runner always uses color-reversed opening pairs. Point estimates at a game
cap are descriptive only; PASS/FAIL requires an SPRT boundary.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# --------------------------------------------------------------------------
# Paths / defaults
# --------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

DEFAULT_CUTECHESS = Path(
    os.environ.get(
        "CUTECHESS",
        str(Path(r"C:\Engine\cutechess-bin\cutechess-1.4.0-win64\cutechess-cli.exe"))
        if os.name == "nt" and Path(r"C:\Engine\cutechess-bin\cutechess-1.4.0-win64\cutechess-cli.exe").is_file()
        else (shutil.which("cutechess-cli") or "cutechess-cli"),
    )
)
# popularpos_lichess_v3.epd is the official-stockfish/books recommended
# diverse opening source — 200,000 real lichess positions in proper EPD
# format. Older default (eco.bin polyglot) gave inconsistent measurements
# because it's a binary opening book, not a position list.
DEFAULT_OPENINGS  = Path(
    os.environ.get(
        "HYPERSION_OPENINGS",
        str(HERE / "openings" / "popularpos_lichess_v3.epd"),
    )
)
DEFAULT_BASELINE  = ROOT / "Hypersion.exe"
DEFAULT_CANDIDATE = ROOT / "Hypersion.exe"

DEFAULT_TC          = "10+0.1"
DEFAULT_HASH_MB     = 64
DEFAULT_THREADS     = 1
DEFAULT_CONCURRENCY = 12
DEFAULT_MAX_GAMES   = 800
DEFAULT_ELO0        = 0
DEFAULT_ELO1        = 15
DEFAULT_ALPHA       = 0.05
DEFAULT_BETA        = 0.05
DEFAULT_SEED        = 20260807


# --------------------------------------------------------------------------
# cutechess-cli output parsing
# --------------------------------------------------------------------------
# Lines we care about look like one of:
#   Score of NEW vs OLD: 12 - 8 - 30  [0.534] 50
#   Elo difference: 23.7 +/- 38.4, LOS: 89.3 %, DrawRatio: 60.0 %
#   SPRT: llr 0.83 (28.0%), lbound -2.94, ubound 2.94 - H1 was accepted
RE_SCORE = re.compile(
    r"Score of (\S+) vs (\S+):\s+(\d+)\s*-\s*(\d+)\s*-\s*(\d+)"
    r"\s+\[([\d.]+)\]\s+(\d+)"
)
RE_ELO   = re.compile(r"Elo difference:\s+([\-\d.]+)\s+\+/\-\s+([\d.]+)")
RE_SPRT  = re.compile(
    r"SPRT:\s+llr\s+([\-\d.]+)\s*\([^)]+\),\s+lbound\s+([\-\d.]+),"
    r"\s+ubound\s+([\-\d.]+)"
)
RE_SPRT_ACCEPT = re.compile(r"H([01]) was accepted")


@dataclass
class SprtState:
    new_name:    str  = ""
    old_name:    str  = ""
    wins:        int  = 0
    losses:      int  = 0
    draws:       int  = 0
    games:       int  = 0
    elo:         float = 0.0
    elo_err:     float = 0.0
    llr:         float = 0.0
    lbound:      float = 0.0
    ubound:      float = 0.0
    accepted:    Optional[int] = None    # 0 or 1, or None
    last_status: str  = ""

    def line(self) -> str:
        score = f"{self.wins}-{self.losses}-{self.draws}"
        return (
            f"games={self.games:>5}  "
            f"score={score:<14}  "
            f"elo={self.elo:+7.2f} +/- {self.elo_err:5.2f}  "
            f"LLR={self.llr:+5.2f} [{self.lbound:+.2f},{self.ubound:+.2f}]"
        )


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
def _engine_options(values: list[str] | None) -> list[str]:
    """Normalize `Name=Value` CLI options into Cute Chess option tokens."""
    out = []
    for raw in values or []:
        token = raw.strip()
        if not token:
            continue
        if not token.startswith("option."):
            token = "option." + token
        out.append(token)
    return out


PROXY = HERE / "uci_tune_proxy.py"


def _split_tune_options(values: list[str] | None) -> tuple[list[str], dict[str, str]]:
    """Separate advertised options from hidden `Tune_*` options.

    Cute Chess drops `option.Tune_*` tokens because those knobs are not
    advertised in Hypersion's `uci` output.  Hidden knobs are injected through
    `uci_tune_proxy.py` and verified from its compact log after the match.
    """
    public: list[str] = []
    hidden: dict[str, str] = {}
    for raw in values or []:
        token = raw.strip()
        if not token:
            continue
        bare = token[len("option."):] if token.startswith("option.") else token
        if bare.startswith("Tune_") and "=" in bare:
            name, value = bare.split("=", 1)
            hidden[name.strip()] = value.strip()
        else:
            public.append("option." + bare)
    return public, hidden


def verify_proxy_logs(checks: list[tuple[Path, dict[str, str]]]) -> str | None:
    for log_path, options in checks:
        if not log_path.is_file():
            return f"missing proxy log {log_path}"
        text = log_path.read_text(encoding="utf-8", errors="replace")
        for name, value in options.items():
            injected = f"INJ setoption name {name} value {value}"
            acked = f"info string {name} = {value}"
            if injected not in text:
                return f"{log_path.name}: missing injection '{injected}'"
            if acked not in text:
                return f"{log_path.name}: missing engine acknowledgement '{acked}'"
    return None


def build_command(args, pgn_path: Path) -> tuple[list[str], list[tuple[Path, dict[str, str]]]]:
    each_opts = [
        "proto=uci",
        f"tc={args.tc}",
        f"option.Hash={args.hash}",
        "timemargin=100",
    ]
    new_public, new_hidden = _split_tune_options(getattr(args, "new_option", None))
    old_public, old_hidden = _split_tune_options(getattr(args, "old_option", None))
    proxy_checks: list[tuple[Path, dict[str, str]]] = []
    # `--classical-fallback` unloads the sole SFNNv16 backend on both engines
    # (`setoption name EvalFile value <empty>`). Useful only for testing the
    # classical fallback; it is NOT a shipping-strength setting.
    if getattr(args, "classical_fallback", False):
        each_opts += ["option.EvalFile=<empty>"]
    # Each engine runs in the directory of its executable so that its default
    # `nn-1a298aa575a0.nnue` resolves independently of the caller's CWD.
    new_dir = Path(args.new_dir).resolve() if args.new_dir else args.new.parent.resolve()
    old_dir = Path(args.old_dir).resolve() if args.old_dir else args.old.parent.resolve()

    def engine_tokens(name: str, exe: Path, exe_dir: Path,
                      public: list[str], hidden: dict[str, str],
                      side: str) -> list[str]:
        if not hidden:
            return [f"name={name}", f"cmd={exe.resolve()}", f"dir={exe_dir}", *public]
        if not PROXY.is_file():
            raise FileNotFoundError(f"hidden-option proxy not found: {PROXY}")
        log_path = pgn_path.with_name(f"{pgn_path.stem}_{side}_proxy.log")
        proxy_checks.append((log_path, hidden))
        toks = [
            f"name={name}", f"cmd={sys.executable}", f"arg={PROXY}",
            "arg=--engine", f"arg={exe.resolve()}",
            "arg=--engine-dir", f"arg={exe_dir}",
            "arg=--log", f"arg={log_path}",
        ]
        for knob, value in hidden.items():
            toks += ["arg=--option", f"arg={knob}={value}"]
        toks += public
        return toks
    # Random selection with an explicit seed samples the broad opening set while
    # remaining reproducible. Every candidate is compared directly with a frozen
    # baseline; do not chain ELO estimates across different A/B matches.
    opening_order = "sequential" if args.sequential_openings else "random"
    new_threads = args.new_threads or args.threads
    old_threads = args.old_threads or args.threads
    cmd = [str(args.cutechess)]
    cmd += [
        "-engine", *engine_tokens(
            "NEW", args.new, new_dir, new_public, new_hidden, "new"),
        "option.OwnBook=false", f"option.Threads={new_threads}",
        "-engine", *engine_tokens(
            "OLD", args.old, old_dir, old_public, old_hidden, "old"),
        "option.OwnBook=false", f"option.Threads={old_threads}",
        "-each", *each_opts,
        "-openings", f"file={args.openings.resolve()}", "format=epd",
        f"order={opening_order}", f"start={args.opening_start}",
        "-repeat", "2", "-games", "2",
        "-srand", str(args.seed),
        "-concurrency", str(args.concurrency),
        "-rounds", str(args.games // 2),
        "-ratinginterval", "1",
        "-maxmoves", "200",
        "-pgnout", str(pgn_path), "min", "fi",
    ]
    if args.recover:
        cmd += ["-recover"]
    if not args.no_sprt:
        cmd += [
            "-sprt",
            f"elo0={args.elo0}",
            f"elo1={args.elo1}",
            f"alpha={args.alpha}",
            f"beta={args.beta}",
        ]
    return cmd, proxy_checks


def stream_run(cmd: list[str], state: SprtState, log_path: Path) -> int:
    """Spawn cutechess-cli and stream its output, updating state inline."""
    print(f"[sprt] launching: {shlex.join(cmd)}")
    print(f"[sprt] log file:  {log_path}")
    print(f"[sprt] starting at {_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    # Open process; cutechess-cli prints to stdout
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=1,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    log_f = log_path.open("w", encoding="utf-8")

    last_print = 0.0
    interactive = bool(getattr(sys.stdout, "isatty", lambda: False)())
    try:
        for line in proc.stdout:                    # type: ignore[union-attr]
            log_f.write(line)
            log_f.flush()

            stripped = line.rstrip()

            m = RE_SCORE.search(stripped)
            if m:
                state.new_name = m.group(1)
                state.old_name = m.group(2)
                state.wins   = int(m.group(3))
                state.losses = int(m.group(4))
                state.draws  = int(m.group(5))
                state.games  = int(m.group(7))

            m = RE_ELO.search(stripped)
            if m:
                state.elo     = float(m.group(1))
                state.elo_err = float(m.group(2))

            m = RE_SPRT.search(stripped)
            if m:
                state.llr    = float(m.group(1))
                state.lbound = float(m.group(2))
                state.ubound = float(m.group(3))

            m = RE_SPRT_ACCEPT.search(stripped)
            if m:
                state.accepted = int(m.group(1))

            # Throttle progress prints to once / sec to avoid console flood
            now = time.time()
            interval = 1.0 if interactive else 10.0
            if now - last_print > interval and state.games > 0:
                if interactive:
                    print("\r" + state.line() + "   ", end="", flush=True)
                else:
                    print(state.line(), flush=True)
                last_print = now

        ret = proc.wait()
    except KeyboardInterrupt:
        print("\n[sprt] Ctrl-C: terminating cutechess-cli ...")
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        ret = 130
    finally:
        log_f.close()
        if interactive:
            print()  # newline after the carriage-return progress

    return ret


def verdict(args, state: SprtState) -> str:
    if state.accepted == 1:
        return f"PASS  (H1 accepted, candidate >= +{args.elo1} ELO)"
    if state.accepted == 0:
        return f"FAIL  (H0 accepted, candidate <= +{args.elo0} ELO)"
    if args.no_sprt:
        return f"FIXED-GAMES match complete: {state.games} games"
    return "INCONCLUSIVE  (game cap hit before either bound)"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--new", type=Path, default=DEFAULT_CANDIDATE,
                   help="Candidate engine exe (default: %(default)s)")
    p.add_argument("--old", type=Path, default=DEFAULT_BASELINE,
                   help="Baseline engine exe  (default: %(default)s)")
    p.add_argument("--cutechess", type=Path, default=DEFAULT_CUTECHESS,
                   help="cutechess-cli.exe path")
    p.add_argument("--openings", type=Path, default=DEFAULT_OPENINGS,
                   help="Opening book .epd or .pgn or polyglot .bin")

    p.add_argument("--tc",          default=DEFAULT_TC,         help="time control (default %(default)s)")
    p.add_argument("--hash",        type=int, default=DEFAULT_HASH_MB,    help="hash MB / engine")
    p.add_argument("--threads",     type=int, default=DEFAULT_THREADS,    help="threads / engine")
    p.add_argument("--new-threads", type=int, default=None,
                   help="candidate thread count (overrides --threads)")
    p.add_argument("--old-threads", type=int, default=None,
                   help="baseline thread count (overrides --threads)")
    p.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,help="concurrent games")
    p.add_argument("--new-option", action="append", default=[], metavar="NAME=VALUE",
                   help="Extra Cute Chess UCI option for NEW, e.g. Tune_NMP_EVAL_BETA_DIV=300 "
                        "or 'Move Overhead=10' (repeatable; 'option.' prefix optional)")
    p.add_argument("--old-option", action="append", default=[], metavar="NAME=VALUE",
                   help="Extra Cute Chess UCI option for OLD (repeatable)")

    p.add_argument("--games",  type=int, default=DEFAULT_MAX_GAMES, help="max games")
    p.add_argument("--elo0",   type=float, default=DEFAULT_ELO0,    help="SPRT H0 lower (default %(default)s)")
    p.add_argument("--elo1",   type=float, default=DEFAULT_ELO1,    help="SPRT H1 upper (default %(default)s)")
    p.add_argument("--alpha",  type=float, default=DEFAULT_ALPHA)
    p.add_argument("--beta",   type=float, default=DEFAULT_BETA)
    p.add_argument("--no-sprt", action="store_true",
                   help="Run a fixed-games match instead of SPRT")
    p.add_argument("--null",   action="store_true",
                   help="Sanity null test: force --old to equal --new")

    p.add_argument("--label",  default=None,
                   help="Tag for output PGN/log filenames")
    p.add_argument("--new-dir", type=Path, default=None,
                   help="Working directory for NEW (default: executable's directory; "
                        "holds the SFNNv16 network)")
    p.add_argument("--old-dir", type=Path, default=None,
                   help="Working directory for OLD (default: executable's directory)")
    p.add_argument("--classical-fallback", "--no-nnue", dest="classical_fallback",
                   action="store_true",
                   help="Pass EvalFile=<empty> to both engines: tests ONLY the "
                        "classical fallback, not the sole-SFNNv16 shipping strength.")
    p.add_argument("--output-dir", type=Path, default=HERE,
                   help="Where to write PGN/log/manifest (default: testing/)")
    p.add_argument("--manifest", action="store_true",
                   help="Write a JSON manifest with binary/network SHA-256 hashes and config")
    p.add_argument("--sequential-openings", action="store_true",
                   help="Use sequential openings (default: fixed-seed random)")
    p.add_argument("--opening-start", type=int, default=1,
                   help="Starting position index in the opening file (default 1)")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED,
                   help="Cute Chess opening RNG seed (default %(default)s)")
    p.add_argument("--recover", action="store_true",
                   help="Restart crashed engines (diagnostic only; invalid for strength claims)")

    args = p.parse_args(argv)

    if args.games < 2 or args.games % 2:
        p.error("--games must be a positive even number (color-reversed pairs)")
    if args.concurrency < 1:
        p.error("--concurrency must be positive")
    if not args.no_sprt and not (args.elo0 < args.elo1):
        p.error("SPRT requires --elo0 < --elo1")

    if args.null:
        args.old = args.new

    # Validate paths
    for name, pth in [("cutechess", args.cutechess), ("new", args.new),
                      ("old", args.old), ("openings", args.openings)]:
        if not pth.exists():
            print(f"ERROR: {name} not found: {pth}", file=sys.stderr)
            return 2

    label = args.label or f"{args.new.stem}_vs_{args.old.stem}"
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", label)
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    pgn   = out_dir / f"sprt_{label}_{stamp}.pgn"
    log   = out_dir / f"sprt_{label}_{stamp}.log"
    if args.manifest:
        import hashlib, json
        def sha(p: Path) -> str:
            h = hashlib.sha256()
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest()
        new_dir = Path(args.new_dir).resolve() if args.new_dir else args.new.parent.resolve()
        old_dir = Path(args.old_dir).resolve() if args.old_dir else args.old.parent.resolve()
        net = new_dir / "nn-1a298aa575a0.nnue"
        manifest = {
            "new": str(args.new.resolve()), "new_sha256": sha(args.new),
            "old": str(args.old.resolve()), "old_sha256": sha(args.old),
            "new_net": str(net) if net.is_file() else None,
            "new_net_sha256": sha(net) if net.is_file() else None,
            "tc": args.tc, "threads": args.threads, "hash_mb": args.hash,
            "new_threads": args.new_threads or args.threads,
            "old_threads": args.old_threads or args.threads,
            "new_options": _engine_options(args.new_option),
            "old_options": _engine_options(args.old_option),
            "seed": args.seed, "openings": str(args.openings.resolve()),
            "openings_sha256": sha(args.openings),
            "games_cap": args.games, "sprt": not args.no_sprt,
            "elo0": args.elo0, "elo1": args.elo1,
            "classical_fallback": bool(args.classical_fallback),
        }
        (out_dir / f"sprt_{label}_{stamp}.manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"[sprt] manifest: {json.dumps(manifest)}", flush=True)

    state = SprtState()
    cmd, proxy_checks = build_command(args, pgn)
    t0  = time.time()
    rc  = stream_run(cmd, state, log)
    dt  = time.time() - t0

    proxy_error = verify_proxy_logs(proxy_checks)
    if proxy_error:
        print()
        print("=" * 72)
        print(f"INVALID: hidden Tune_* option delivery not verified: {proxy_error}")
        print("=" * 72)
        return 3

    print()
    print("=" * 72)
    print(f"VERDICT: {verdict(args, state)}")
    print(f"  games:  {state.games}  (+{state.wins} ={state.draws} -{state.losses})")
    print(f"  elo:    {state.elo:+.2f} +/- {state.elo_err:.2f}")
    print(f"  LLR:    {state.llr:+.2f}  bounds [{state.lbound:+.2f}, {state.ubound:+.2f}]")
    print(f"  time:   {dt:.0f}s ({dt/60:.1f} min)")
    print(f"  pgn:    {pgn}")
    print(f"  log:    {log}")
    print("=" * 72)

    # Exit code: 0 = pass, 1 = fail, 2 = inconclusive, 3 = error
    if rc != 0 and rc != 130:
        return 3
    if state.accepted == 1: return 0
    if state.accepted == 0: return 1
    return 2 if not args.no_sprt else 0


if __name__ == "__main__":
    sys.exit(main())
