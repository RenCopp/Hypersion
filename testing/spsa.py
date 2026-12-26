"""SPSA (Simultaneous Perturbation Stochastic Approximation) tuner.

The engine exposes its search constants as runtime UCI options
(`setoption name Tune_<NAME> value <int>`, see src/search.cpp::set_tunable),
but does not advertise them in `uci` output.  Cute Chess therefore cannot
forward `option.Tune_*` tokens directly (it warns and drops them), so this
runner drives each engine through `testing/uci_tune_proxy.py`, which injects
the hidden `Tune_*` options immediately after the UCI handshake and logs the
engine's acknowledgement.  Every iteration verifies both the PLUS and MINUS
proxy logs before accepting the game score; missing delivery aborts the run.

Algorithm (per iteration k):
  1. Draw a Rademacher perturbation delta over all parameters.
  2. PLUS = clamp(current + step*delta), MINUS = clamp(current - step*delta).
  3. Play a color-reversed paired match (games-per-iter, even) of PLUS vs
     MINUS at the requested time control or fixed node count.
  4. y = (W_plus - L_plus) / games in [-1, +1].
  5. current[i] += learn * y * delta[i], clamped to [min, max].

Properties of this sole-SFNNv16 port:
  * the executable's own directory is the engine working dir (network file);
  * `OwnBook=false`, `Threads=1`, `Hash=64`;
  * no eval-based resign/draw adjudication (only `-maxmoves` as a hard stop);
  * no `-recover`: an early-exit/crashed match contributes y=0 and is counted;
  * explicit `-srand` per iteration and color-reversed opening pairs;
  * JSON output + progress log with every parameter value and delivery check.

Usage:
  py testing/spsa.py --engine C:\\Engine\\strength-bins\\final-7f1c1cf5\\Hypersion.exe \
     --params testing/spsa_params_sfnnv16_search.json \
     --iters 120 --games-per-iter 8 --tc 5+0.05 --concurrency 6 --seed 20261232 \
     --output C:/Engine/out/.../spsa_search.json \
     --log C:/Engine/out/.../spsa_search.log
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CUTECHESS = Path(r"C:\Engine\cutechess-bin\cutechess-1.4.0-win64\cutechess-cli.exe")
OPENINGS = HERE / "openings" / "popularpos_lichess_v3.epd"
PROXY = HERE / "uci_tune_proxy.py"


@dataclass
class Param:
    name: str
    default: float
    minimum: float
    maximum: float
    step: float    # c (perturbation size)
    learn: float   # a (learning rate)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_params(path: Path) -> list[Param]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return [Param(p["name"], p["default"], p["min"], p["max"], p["step"], p["learn"])
            for p in data]


def perturb(rng: random.Random, params: list[Param], current: dict[str, float]) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    delta = {p.name: rng.choice([-1, +1]) for p in params}
    plus_v: dict[str, int] = {}
    minus_v: dict[str, int] = {}
    for p in params:
        cur = current[p.name]
        vp = max(p.minimum, min(p.maximum, cur + p.step * delta[p.name]))
        vm = max(p.minimum, min(p.maximum, cur - p.step * delta[p.name]))
        plus_v[p.name] = int(round(vp))
        minus_v[p.name] = int(round(vm))
    return delta, plus_v, minus_v


def verify_proxy_log(path: Path, values: dict[str, int]) -> str | None:
    """Confirm every hidden tune option was injected and acknowledged."""
    if not path.is_file():
        return f"missing proxy log {path}"
    text = path.read_text(encoding="utf-8", errors="replace")
    for knob, value in values.items():
        injected = f"INJ setoption name Tune_{knob} value {value}"
        acked = f"info string Tune_{knob} = {value}"
        if injected not in text:
            return f"{path.name}: missing injection '{injected}'"
        if acked not in text:
            return f"{path.name}: missing engine acknowledgement '{acked}'"
    return None


def run_match(engine: Path, proxy: Path, plus: dict[str, int], minus: dict[str, int],
              games: int, tc: str | None, nodes: int | None, concurrency: int,
              openings: Path, seed: int, maxmoves: int, engine_dir: Path,
              plus_log: Path, minus_log: Path) -> tuple[float, str, str | None]:
    def engine_tokens(name: str, values: dict[str, int], log_path: Path) -> list[str]:
        toks = [
            f"name={name}",
            f"cmd={sys.executable}",
            f"arg={proxy}",
            "arg=--engine", f"arg={engine}",
            "arg=--engine-dir", f"arg={engine_dir}",
            "arg=--log", f"arg={log_path}",
        ]
        for k, v in values.items():
            toks += ["arg=--option", f"arg=Tune_{k}={v}"]
        toks += ["proto=uci", "option.Threads=1", "option.Hash=64",
                 "option.OwnBook=false"]
        return toks

    for log_path in (plus_log, minus_log):
        if log_path.exists():
            log_path.unlink()

    cmd = [
        str(CUTECHESS),
        "-engine", *engine_tokens("PLUS", plus, plus_log),
        "-engine", *engine_tokens("MINUS", minus, minus_log),
    ]
    if nodes is not None:
        cmd += ["-each", "tc=inf", f"nodes={nodes}", "proto=uci"]
    else:
        cmd += ["-each", f"tc={tc}", "timemargin=100", "proto=uci"]
    cmd += [
        "-openings", f"file={openings}", "format=epd", "order=random",
        "-repeat", "2", "-games", str(games), "-rounds", "1",
        "-srand", str(seed),
        "-maxmoves", str(maxmoves),
        "-concurrency", str(concurrency),
        "-ratinginterval", "1",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    out = proc.stdout + "\n" + proc.stderr

    err = verify_proxy_log(plus_log, plus) or verify_proxy_log(minus_log, minus)
    if err is not None:
        return 0.0, out, err

    # Cute Chess prints a cumulative score line; the last one is the final.
    matches = re.findall(r"Score of PLUS vs MINUS:\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)", out)
    if not matches:
        return 0.0, out, None
    w, l, d = (int(x) for x in matches[-1])
    if w + l + d != games:
        # Early exit/crash: report no signal rather than a biased point.
        return 0.0, out, None
    plus_score = w + 0.5 * d
    minus_score = l + 0.5 * d
    return plus_score - minus_score, out, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--params", type=Path, required=True)
    ap.add_argument("--engine", type=Path, required=True)
    ap.add_argument("--engine-dir", type=Path, default=None,
                    help="Engine working dir (default: executable's directory)")
    ap.add_argument("--openings", type=Path, default=OPENINGS)
    ap.add_argument("--iters", type=int, default=100)
    ap.add_argument("--games-per-iter", type=int, default=8)
    ap.add_argument("--tc", type=str, default=None)
    ap.add_argument("--nodes", type=int, default=None)
    ap.add_argument("--maxmoves", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--log", type=Path, required=True)
    args = ap.parse_args(argv)

    if not args.engine.is_file():
        print(f"ERROR: engine missing: {args.engine}", file=sys.stderr)
        return 2
    if not PROXY.is_file():
        print(f"ERROR: proxy missing: {PROXY}", file=sys.stderr)
        return 2
    if args.games_per_iter < 2 or args.games_per_iter % 2:
        print("ERROR: --games-per-iter must be a positive even number", file=sys.stderr)
        return 2
    if args.tc is not None and args.nodes is not None:
        print("ERROR: --tc and --nodes are mutually exclusive", file=sys.stderr)
        return 2
    if args.tc is None and args.nodes is None:
        args.tc = "5+0.05"
    engine_dir = (args.engine_dir or args.engine.parent).resolve()
    rng = random.Random(args.seed if args.seed else None)
    params = load_params(args.params)
    current = {p.name: float(p.default) for p in params}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    args.log.write_text("# SPSA progress log\n", encoding="utf-8")
    proxy_log_dir = args.output.parent / f"{args.output.stem}_proxy_logs"
    proxy_log_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "engine": str(args.engine.resolve()), "engine_sha256": sha256_file(args.engine),
        "proxy": str(PROXY.resolve()), "proxy_sha256": sha256_file(PROXY),
        "params_file": str(args.params.resolve()), "params_sha256": sha256_file(args.params),
        "openings": str(args.openings.resolve()), "openings_sha256": sha256_file(args.openings),
        "tc": args.tc, "nodes": args.nodes, "games_per_iter": args.games_per_iter,
        "iters": args.iters, "concurrency": args.concurrency, "seed": args.seed,
        "adjudication": "none (only hard maxmoves cap; no resign/draw adjudication)",
        "recover": False,
        "proxy_log_dir": str(proxy_log_dir.resolve()),
        "started": _dt.datetime.now().isoformat(),
    }
    print(f"=== SPSA {len(params)} params, {args.iters} iters x {args.games_per_iter} games ===", flush=True)
    print(f"  engine: {args.engine}  sha256={meta['engine_sha256']}", flush=True)
    print(f"  proxy:  {PROXY}  sha256={meta['proxy_sha256']}", flush=True)
    print(f"  mode: {'tc=' + str(args.tc) if args.nodes is None else 'nodes=' + str(args.nodes)}  "
          f"concurrency={args.concurrency} seed={args.seed}", flush=True)
    t0 = time.time()
    history = []
    verified_iters = 0
    incomplete_iters = 0
    for k in range(1, args.iters + 1):
        delta, plus_v, minus_v = perturb(rng, params, current)
        if plus_v == minus_v:
            y = 0.0
            print(f"  iter {k:>4}: collapsed perturbation, y=0", flush=True)
        else:
            plus_log = proxy_log_dir / f"iter_{k:04d}_plus.log"
            minus_log = proxy_log_dir / f"iter_{k:04d}_minus.log"
            diff, raw, err = run_match(
                args.engine.resolve(), PROXY, plus_v, minus_v, args.games_per_iter,
                args.tc, args.nodes, args.concurrency, args.openings.resolve(),
                args.seed + k * 1009, args.maxmoves, engine_dir, plus_log, minus_log)
            if err is not None:
                msg = f"ERROR iter {k}: hidden option delivery verification failed: {err}"
                print(msg, file=sys.stderr, flush=True)
                args.output.write_text(json.dumps({
                    **meta, "finished": None, "error": msg, "last_iter": k,
                    "final": {n: int(round(v)) for n, v in current.items()},
                    "history": history}, indent=1) + "\n", encoding="utf-8")
                return 3
            verified_iters += 1
            y = diff / args.games_per_iter
            if "Score of PLUS vs MINUS" not in raw:
                incomplete_iters += 1
                print(f"  iter {k:>4}: no score line (crash/incomplete); y=0", flush=True)
            elif y == 0.0 and args.games_per_iter > 0:
                # Could be an even W/L split or an incomplete match.
                matches = re.findall(r"Score of PLUS vs MINUS:\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)", raw)
                if not matches or sum(int(x) for x in matches[-1]) != args.games_per_iter:
                    incomplete_iters += 1
                    print(f"  iter {k:>4}: incomplete match (crash/early exit); y=0", flush=True)
        for p in params:
            current[p.name] = max(p.minimum, min(p.maximum,
                current[p.name] + p.learn * y * delta[p.name]))
        row = {"iter": k, "y": y, "values": {n: int(round(v)) for n, v in current.items()},
               "plus": plus_v, "minus": minus_v}
        history.append(row)
        with args.log.open("a", encoding="utf-8") as f:
            f.write(f"iter={k}  y={y:+.3f}  " +
                    "  ".join(f"{n}={int(round(v))}" for n, v in current.items()) + "\n")
        if k % 5 == 0 or k == args.iters:
            elapsed = time.time() - t0
            eta = elapsed / k * (args.iters - k) / 60
            print(f"  iter {k:>4}/{args.iters}  y={y:+.2f}  elapsed={elapsed/60:.1f}m ETA={eta:.1f}m", flush=True)
            print("    " + " ".join(f"{n}={int(round(v))}" for n, v in current.items()), flush=True)
            # Write partial JSON so an interrupted run is still inspectable.
            args.output.write_text(json.dumps({
                **meta, "finished": None, "last_iter": k,
                "verified_iters": verified_iters, "incomplete_iters": incomplete_iters,
                "final": {n: int(round(v)) for n, v in current.items()},
                "history": history}, indent=1) + "\n", encoding="utf-8")

    final = {n: int(round(v)) for n, v in current.items()}
    meta["finished"] = _dt.datetime.now().isoformat()
    args.output.write_text(json.dumps({
        **meta, "verified_iters": verified_iters, "incomplete_iters": incomplete_iters,
        "final": final, "history": history}, indent=1) + "\n", encoding="utf-8")
    print(f"=== Done: {args.output} (verified_iters={verified_iters}, incomplete_iters={incomplete_iters}) ===", flush=True)
    for p in params:
        v = final[p.name]
        pct = 100.0 * (v - p.default) / max(1.0, abs(p.default))
        print(f"  {p.name:28s} {v:>6}  ({pct:+.2f}% from default {p.default:g})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
