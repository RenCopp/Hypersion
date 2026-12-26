"""Pair Hypersion against Stockfish, then surface Hypersion's biggest blunders.

Steps:
1. Run a small match (default 6 games) with cutechess-cli, alternating colors,
   using popularpos_lichess_v3.epd openings.
2. Parse the PGN. For each Hypersion loss/draw, walk the game move-by-move
   from Hypersion's perspective.
3. Identify the critical move — the one where Hypersion's eval (logged via
   `info` PGN comments) crashed most steeply. If no PGN evals, use Stockfish
   to evaluate every position.
4. At the position BEFORE the critical move, ask Stockfish at high depth:
     - What is the BEST move and its eval?
     - What did Hypersion play, and what does Stockfish think of it?
5. Classify and report the worst N blunders.

Usage:
    py testing/vs_stockfish.py --games 6 --tc 30+0.3 --sf-elo 2400
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import chess
import chess.engine
import chess.pgn

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HYPERSION = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
STOCKFISH = Path(r"C:\Engine\research\src\sf19\src\stockfish.exe")
CUTECHESS = Path(r"C:\Engine\cutechess-bin\cutechess-1.4.0-win64\cutechess-cli.exe")
OPENINGS = HERE / "openings" / "popularpos_lichess_v3.epd"


def run_match(games: int, tc: str, sf_elo: int, concurrency: int, out_pgn: Path) -> None:
    """Run a Hypersion vs Stockfish match. Returns the path to the PGN."""
    print(f"\n== Running {games}-game match: Hypersion vs Stockfish (UCI_Elo={sf_elo}, TC {tc}) ==")
    sf_options = ["option.Threads=1", "option.Hash=64"]
    if sf_elo > 0:
        sf_options.extend(["option.UCI_LimitStrength=true", f"option.UCI_Elo={sf_elo}"])
    cmd = [
        str(CUTECHESS),
        "-engine", f"name=Hypersion",
                  f"cmd={HYPERSION.resolve()}",
                  f"dir={HYPERSION.resolve().parent}",
                  "proto=uci",
                  "option.Threads=1",
                  "option.Hash=64",
                  "option.OwnBook=false",
        "-engine", f"name=Stockfish",
                  f"cmd={STOCKFISH.resolve()}",
                  f"dir={STOCKFISH.resolve().parent}",
                  "proto=uci",
                  *sf_options,
        "-each", f"tc={tc}", "timemargin=100", "proto=uci",
        "-games", str(games),
        "-rounds", "1",
        "-maxmoves", "200",
        "-pgnout", str(out_pgn), "min", "fi",
        "-openings", f"file={OPENINGS.resolve()}", "format=epd", "order=random",
        "-concurrency", str(concurrency),
        "-ratinginterval", "1",
    ]
    print(f"   Command: {' '.join(cmd[:3])} ... (truncated)")
    subprocess.run(cmd, check=False)
    print(f"   PGN: {out_pgn}")


def analyze_game(node: chess.pgn.Game, sf_engine: chess.engine.SimpleEngine,
                 hyp_name: str, depth: int = 16, blunder_thresh: int = 150,
                 max_plies: int = 80) -> list[dict]:
    """Find every Hypersion move where the Stockfish-eval dropped by at least
    blunder_thresh centipawns. Returns a list of blunder reports for this game."""
    if hyp_name in node.headers.get("White", ""):
        hyp_color = chess.WHITE
    elif hyp_name in node.headers.get("Black", ""):
        hyp_color = chess.BLACK
    else:
        return []

    board = node.board()
    moves = []
    cur = node
    while cur.variations:
        nxt = cur.variation(0)
        moves.append(nxt.move)
        cur = nxt

    blunders: list[dict] = []
    fast_depth = max(8, depth - 6)

    for i, mv in enumerate(moves):
        if i > max_plies:
            break
        is_hyp_move = (board.turn == hyp_color)
        if not is_hyp_move:
            board.push(mv)
            continue
        # Eval before Hypersion's move (his perspective)
        info_before = sf_engine.analyse(board, chess.engine.Limit(depth=fast_depth))
        pov_before = info_before["score"].pov(hyp_color).score(mate_score=10000) or 0
        board.push(mv)
        info_after = sf_engine.analyse(board, chess.engine.Limit(depth=fast_depth))
        # pov(hyp_color) already orients to Hypersion's POV; do NOT negate.
        pov_after = info_after["score"].pov(hyp_color).score(mate_score=10000) or 0
        gap = pov_before - pov_after
        # Skip mate-already-found and won-positions where +800 -> +200 is normal
        if gap >= blunder_thresh and abs(pov_before) < 8000:
            board.pop()
            # Deep analysis at this position
            info_root = sf_engine.analyse(board, chess.engine.Limit(depth=depth))
            pre_eval = info_root["score"].pov(hyp_color).score(mate_score=10000) or 0
            sf_best_move = info_root["pv"][0] if info_root.get("pv") else None
            board.push(mv)
            info_post = sf_engine.analyse(board, chess.engine.Limit(depth=depth))
            post_eval = info_post["score"].pov(hyp_color).score(mate_score=10000) or 0
            true_gap = pre_eval - post_eval
            # Skip false positives: if Hypersion played SF's own preferred move,
            # any "gap" is just depth-noise.
            same_move = (sf_best_move is not None and sf_best_move == mv)
            if true_gap >= blunder_thresh and abs(pre_eval) < 8000 and not same_move:
                board.pop()  # to position BEFORE the blunder
                blunders.append({
                    "game_round": node.headers.get("Round", "?"),
                    "white": node.headers.get("White", "?"),
                    "black": node.headers.get("Black", "?"),
                    "result": node.headers.get("Result", "*"),
                    "ply": i + 1,
                    "move_no": (i // 2) + 1,
                    "fen": board.fen(),
                    "hyp_played": mv.uci(),
                    "hyp_played_san": board.san(mv),
                    "sf_best": sf_best_move.uci() if sf_best_move else "?",
                    "sf_best_san": board.san(sf_best_move) if sf_best_move else "?",
                    "sf_best_eval_cp": pre_eval,
                    "sf_hyp_eval_cp": post_eval,
                    "gap_cp": true_gap,
                    "classification":
                        "BLUNDER_LARGE" if true_gap >= 500 else
                        "BLUNDER" if true_gap >= 200 else
                        "INACCURACY",
                    "piece_count": chess.popcount(board.occupied),
                })
                board.push(mv)  # restore to AFTER blunder so loop continues
            # else: board is already at AFTER mv from the deep info_post analysis

    return blunders


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--games", type=int, default=6)
    ap.add_argument("--tc", type=str, default="30+0.3")
    ap.add_argument("--sf-elo", type=int, default=2400, help="UCI_Elo limit for Stockfish")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--depth", type=int, default=20, help="Stockfish analysis depth")
    ap.add_argument("--pgn", type=Path, default=HERE / "vs_sf_match.pgn")
    ap.add_argument("--no-match", action="store_true", help="reuse existing PGN, skip match")
    ap.add_argument("--blunder-thresh", type=int, default=150)
    args = ap.parse_args()

    if not args.no_match:
        if args.pgn.exists():
            args.pgn.unlink()
        run_match(args.games, args.tc, args.sf_elo, args.concurrency, args.pgn)

    if not args.pgn.exists():
        print(f"No PGN at {args.pgn}"); return 2

    # Read all games
    games = []
    with args.pgn.open("r", encoding="utf-8", errors="ignore") as f:
        while True:
            g = chess.pgn.read_game(f)
            if g is None:
                break
            games.append(g)
    print(f"\n== {len(games)} games loaded ==")

    # Tally
    hyp_w, hyp_d, hyp_l = 0, 0, 0
    for g in games:
        white = g.headers.get("White", "")
        black = g.headers.get("Black", "")
        result = g.headers.get("Result", "*")
        if "Hypersion" in white:
            if result == "1-0": hyp_w += 1
            elif result == "0-1": hyp_l += 1
            elif result == "1/2-1/2": hyp_d += 1
        elif "Hypersion" in black:
            if result == "0-1": hyp_w += 1
            elif result == "1-0": hyp_l += 1
            elif result == "1/2-1/2": hyp_d += 1
    pts = hyp_w + 0.5 * hyp_d
    n = hyp_w + hyp_d + hyp_l
    print(f"   Hypersion: +{hyp_w} ={hyp_d} -{hyp_l}  ({pts}/{n})")

    # Analyze
    print(f"\n== Analyzing blunders with Stockfish (depth {args.depth}) ==")
    sf = chess.engine.SimpleEngine.popen_uci(str(STOCKFISH))
    sf.configure({"Threads": 2, "Hash": 256})

    blunders = []
    for i, g in enumerate(games):
        try:
            reps = analyze_game(g, sf, "Hypersion", depth=args.depth, blunder_thresh=args.blunder_thresh)
        except Exception as e:
            print(f"  game {i+1}: analysis error: {e}")
            continue
        for rep in reps:
            blunders.append(rep)
            print(f"  game {i+1}: {rep['classification']:<14} ply={rep['ply']:<3}"
                  f" played={rep['hyp_played_san']:<8} best={rep['sf_best_san']:<8}"
                  f" gap={rep['gap_cp']:>5} cp")

    sf.quit()

    if not blunders:
        print("\n  (no blunders found above threshold)")
        return 0

    print(f"\n== Top blunders ==")
    blunders.sort(key=lambda r: -r["gap_cp"])
    for i, b in enumerate(blunders[:10]):
        print()
        print(f"  #{i+1} [{b['classification']}]  game {b['game_round']} ply {b['ply']} (pieces: {b['piece_count']})")
        print(f"      FEN: {b['fen']}")
        print(f"      Hypersion played: {b['hyp_played_san']} ({b['hyp_played']})  ->  SF eval {b['sf_hyp_eval_cp']:+d} cp")
        print(f"      Stockfish prefers: {b['sf_best_san']} ({b['sf_best']})  ->  SF eval {b['sf_best_eval_cp']:+d} cp")
        print(f"      Gap: {b['gap_cp']} cp (eval went from {b['sf_best_eval_cp']:+d} to {b['sf_hyp_eval_cp']:+d})")

    # Pattern summary
    print(f"\n== Pattern summary ==")
    cats = {}
    for b in blunders:
        cats.setdefault(b["classification"], 0)
        cats[b["classification"]] += 1
    for c, n in cats.items():
        print(f"  {c}: {n}")
    print(f"\n  Avg gap (cp): {sum(b['gap_cp'] for b in blunders) / len(blunders):.0f}")
    print(f"  Avg piece count at blunder: {sum(b['piece_count'] for b in blunders) / len(blunders):.1f}")
    eg_count = sum(1 for b in blunders if b['piece_count'] <= 12)
    print(f"  Endgame blunders (<=12 pieces): {eg_count}/{len(blunders)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
