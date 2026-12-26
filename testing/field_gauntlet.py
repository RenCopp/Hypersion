"""Field gauntlet: final Hypersion vs external UCI engines, paired openings.

Every match uses the same board settings for both sides (except engine-specific
UCI options that do not affect the board): Threads=1, Hash=64, OwnBook=false
for Hypersion, fixed random opening seed, color-reversed opening pairs, no
eval-based resign/draw adjudication (hard -maxmoves cap only), and a manifest
with SHA-256 hashes of all executables and the SFNNv16 network.

Usage:
  py testing/field_gauntlet.py \
    --engine C:/Engine/strength-bins/final-7f1c1cf5/Hypersion.exe \
    --opponent-name SF19 \
    --opponent C:/Engine/research/src/sf19/src/stockfish.exe \
    --opponent-dir C:/Engine/research/src/sf19/src \
    --tc 10+0.1 --games 100 --concurrency 8 --seed 20261231 \
    --out-dir C:/Engine/out/validation/refreshed_plan_2026-12-25/gauntlet
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_CUTECHESS = Path(r"C:\Engine\cutechess-bin\cutechess-1.4.0-win64\cutechess-cli.exe")
DEFAULT_OPENINGS = HERE / "openings" / "popularpos_lichess_v3.epd"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--engine", type=Path, required=True)
    p.add_argument("--engine-name", default="HYP-FINAL")
    p.add_argument("--engine-dir", type=Path, default=None)
    p.add_argument("--opponent-name", required=True)
    p.add_argument("--opponent", type=Path, required=True)
    p.add_argument("--opponent-dir", type=Path, default=None)
    p.add_argument("--opponent-option", action="append", default=[],
                   help="Extra opponent UCI option (repeatable), e.g. option.Hash=64")
    p.add_argument("--tc", required=True)
    p.add_argument("--games", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--seed", type=int, default=20261231)
    p.add_argument("--maxmoves", type=int, default=200)
    p.add_argument("--openings", type=Path, default=DEFAULT_OPENINGS)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--cutechess", type=Path, default=DEFAULT_CUTECHESS)
    p.add_argument("--label", default=None)
    args = p.parse_args(argv)

    if args.games < 2 or args.games % 2:
        print("ERROR: --games must be a positive even number", file=sys.stderr)
        return 2
    for path, nm in [(args.engine, "engine"), (args.opponent, "opponent"),
                     (args.openings, "openings"), (args.cutechess, "cutechess")]:
        if not path.is_file():
            print(f"ERROR: {nm} not found: {path}", file=sys.stderr)
            return 2
    engine_dir = (args.engine_dir or args.engine.parent).resolve()
    opp_dir = (args.opponent_dir or args.opponent.parent).resolve()
    net = engine_dir / "nn-1a298aa575a0.nnue"
    args.out_dir.mkdir(parents=True, exist_ok=True)
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.label or f"{args.engine_name}_vs_{args.opponent_name}_{args.tc}")
    log_path = args.out_dir / f"{label}.log"
    pgn_path = args.out_dir / f"{label}.pgn"
    man_path = args.out_dir / f"{label}.manifest.json"

    cmd = [
        str(args.cutechess),
        "-engine", f"name={args.engine_name}", f"cmd={args.engine.resolve()}",
        f"dir={engine_dir}", "proto=uci", "option.Threads=1", "option.Hash=64",
        "option.OwnBook=false",
        "-engine", f"name={args.opponent_name}", f"cmd={args.opponent.resolve()}",
        f"dir={opp_dir}", "proto=uci", "option.Threads=1", "option.Hash=64",
        *args.opponent_option,
        "-each", f"tc={args.tc}", "timemargin=100", "proto=uci",
        "-openings", f"file={args.openings.resolve()}", "format=epd",
        "order=random", "start=1",
        "-repeat", "2", "-games", "2", "-srand", str(args.seed),
        "-rounds", str(args.games // 2),
        "-maxmoves", str(args.maxmoves),
        "-concurrency", str(args.concurrency),
        "-ratinginterval", "1",
        "-pgnout", str(pgn_path), "min", "fi",
    ]
    manifest = {
        "started": _dt.datetime.now().isoformat(),
        "engine": str(args.engine.resolve()), "engine_sha256": sha256_file(args.engine),
        "engine_dir": str(engine_dir),
        "network": str(net) if net.is_file() else None,
        "network_sha256": sha256_file(net) if net.is_file() else None,
        "opponent_name": args.opponent_name,
        "opponent": str(args.opponent.resolve()), "opponent_sha256": sha256_file(args.opponent),
        "opponent_dir": str(opp_dir), "opponent_options": args.opponent_option,
        "openings": str(args.openings.resolve()), "openings_sha256": sha256_file(args.openings),
        "tc": args.tc, "games": args.games, "seed": args.seed,
        "concurrency": args.concurrency, "maxmoves": args.maxmoves,
        "threads": 1, "hash_mb": 64,
        "adjudication": "none (hard maxmoves only)",
        "command": cmd,
    }
    man_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("[gauntlet] " + json.dumps({k: manifest[k] for k in
          ("engine_sha256", "opponent_name", "opponent_sha256", "tc", "games", "seed")}), flush=True)
    with log_path.open("w", encoding="utf-8") as lf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        for line in proc.stdout:  # type: ignore[union-attr]
            lf.write(line)
            lf.flush()
        rc = proc.wait()
    text = log_path.read_text(encoding="utf-8", errors="replace")
    scores = re.findall(r"Score of ([^:]+) vs ([^:]+):\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)\s*\[([\d.]+)\]\s*(\d+)", text)
    elo = re.findall(r"Elo difference:\s*([+\-\d.]+)\s+\+/-\s+([\d.]+)", text)
    summary = {"exit_code": rc, "finished": _dt.datetime.now().isoformat(),
               "pgn": str(pgn_path), "log": str(log_path)}
    if scores:
        a, b, w, l, d, score, n = scores[-1]
        summary.update({"score_line_for": a, "opponent_in_score_line": b,
                        "wins": int(w), "losses": int(l), "draws": int(d),
                        "score": float(score), "games_completed": int(n)})
        # HYP is listed first in our command; if Cute Chess swapped labels, flip.
        swapped = a.strip() != args.engine_name
        if swapped:
            summary.update({"wins": int(l), "losses": int(w)})
        if int(w) + int(l) + int(d):
            if elo:
                e0, e1 = float(elo[-1][0]), float(elo[-1][1])
                summary["elo"] = (-e0 if swapped else e0, e1)
            else:
                summary["elo"] = None
    manifest["summary"] = summary
    man_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("[gauntlet] " + json.dumps(summary), flush=True)
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
