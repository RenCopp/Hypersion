# Hypersion

[![Build](https://github.com/RenCopp/Hypersion/actions/workflows/build.yml/badge.svg?branch=main)](https://github.com/RenCopp/Hypersion/actions/workflows/build.yml)
[![CodeQL](https://github.com/RenCopp/Hypersion/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/RenCopp/Hypersion/actions/workflows/codeql.yml)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

A free, open-source UCI chess engine.

🤖 **Play against Hypersion on Lichess**: [lichess.org/@/Hypersion](https://lichess.org/@/Hypersion) — click the "Challenge" button. The bot accepts standard, rated/casual, Chess960, bullet/blitz/rapid/classical, and supports draw offers + up to 3 takebacks per game.

Hypersion uses an NNUE network for evaluation. The default is the genuine
Stockfish 19 SFNNv16 architecture (HalfKAv2_hm + FullThreats + PP_3Wide,
official `nn-1a298aa575a0.nnue`, 1024-d FT, 8 layer stacks) and it is the
sole NNUE backend in the build. Legacy Stockfish 18 SFNNv10 networks are not
loaded and are rejected, keeping one accumulator layout and evaluator on top
of an alpha-beta search with PVS,
transposition table, aspiration windows, late-move reductions, singular
extensions, ProbCut, futility/razoring/SEE pruning, and lazy-SMP
infrastructure.

> **Project status (v4.0.1 release):** the sole NNUE backend is Stockfish 19
> SFNNv16 with the official `nn-1a298aa575a0.nnue` network, verified exact
> against the Stockfish 19 oracle. The legacy SFNNv10 evaluator was removed
> from the active build to avoid a second conflicting accumulator layout.
> Version 4.0.1 fixes Chess960 castling legality and the `UCI_Chess960`
> protocol mode (exposed-rook/discovered-attack legality, king-takes-rook
> notation in bestmove/PV/ponder output, and a crash on an illegal castling
> line), on top of the 4.0 C-02 stalemate correctness guards, missing-network
> diagnostics, and expanded edge-case/SFNNv16 regression tests. Broad
> search/move-ordering experimentation remains paused; near-term work focuses
> on correctness, portability, reproducibility, and measured NNUE performance.
> See [CONTRIBUTING](#contributing) below.
>
> **Classical-eval expansion session (2026-05-14)**: classical eval
> grew from 14 to 145 tunable scalars across 16 feature rounds
> (Mop-up, OCB scaling, Initiative bonus, KBNK mating, drawish-endgame
> scaling, KPK bitbase, plus 9 other feature blocks). Best WAC depth-8
> tactical: **184/198 (92.9%)**. Historical experiment notes remain local
> and ignored; the deterministic T1 depth-13 signature needed by CI is
> tracked in `testing/BENCH_SIGNATURE`.

## Features

- **Evaluation**: Stockfish 19 SFNNv16 inference by default (official
  `nn-1a298aa575a0.nnue`, with AVX2 16-bit accumulation, SF19-style lazy
  incremental accumulators driven by `DirtyPiece`/`DirtyThreats`/`DirtyPawnPairs`
  changed-index lists across `StateInfo` history, runtime-dispatched
  AVX-VNNI FC0 on capable CPUs with AVX2 fallback, and SF19 root-average eval
  optimism). The legacy SFNNv10 evaluator is removed from this build; only the
  single SFNNv16 accumulator layout remains.
- **Search**: PVS + aspiration windows + LMR + singular extensions +
  multi-cut + ProbCut + razoring + futility + SEE move pruning +
  correction history + counter-moves + 2-ply continuation history.
- **Adaptive strength**: `UCI_LimitStrength` + `UCI_Elo` map a target
  rating from ~500 to ~3300 to a depth cap and move-selection noise.
- **Build**: single Makefile, AVX2 default with runtime AVX-VNNI FC0
  dispatch, optional AVX-512 / native-arch targets.
- **Tablebases**: Syzygy probing via the bundled Fathom library.
- **Opening book**: optional Polyglot `.bin` book.

## Strength

### Version 4.0.1 validation status

Version 4.0.1 is a Chess960 correctness and stability release on the same
sole-SFNNv16 evaluator as 4.0; the evaluator and network are unchanged. Root
cause of the En Croissant crash: on a Chess960 position with an exposed
castling rook (`4k3/8/8/8/8/8/8/rRK5 w Q - 0 1`), the engine generated an
illegal castling move, and a later king capture could leave a side with no
king and crash `set_check_info()`. Fixes: Chess960 castling legality uses a
two-phase occupancy test (king path, then final king+rook squares) matching
python-chess for discovered attacks and off-e-file king/rook setups;
`UCI_Chess960` is stored as a persistent protocol mode and emits
king-takes-rook castling notation in bestmove, PV, ponder, Syzygy diagnostic,
perft divide, and book output while accepting both castling spellings as
input; `legal()` rejects king captures; `set_check_info()` guards missing
kings; `gives_check()` evaluates Chess960 castling with true final occupancy.

Regression coverage in `testing/test_edge_cases.py` (13 checks) adds the
crash FEN, all 960 Chess960 start positions depth-1 move equality with
python-chess, castling legality/perft edge cases vs python-chess (discovered
attacks, off-e kings, checking castles), and `UCI_Chess960` output/input/
toggle/persistence. Deterministic `Threads=1 bench 13` remains **1,745,916
nodes**. Validation gates passed on the rebuilt AVX2 binary and a clang
ASAN+UBSAN build: edge cases 13/13, smoke 12/12, SFNNv16 load/rejection,
UCI fuzz 1000 cases, UCI lifecycle, SFNNv16 fuzz, and 5000-search SMP soak.
An 8-game Cute Chess `fischerandom` smoke match vs Reckless (5+0.05) completed
with zero crashes, disconnects, or illegal moves. No Elo gain is claimed.

### Version 4.0 validation status

Version 4.0 is a correctness-focused release on the same sole-SFNNv16
evaluator as the 3.2 overhaul binary. The C-02 guards fix a depth-1 qsearch
stalemate leaf scoring artifact (`cp 639` → `cp 0` on
`6nk/4NK2/6Q1/8/8/8/8/8 w - - 0 1`, `go depth 1 searchmoves e7g8`) and add
the SF19-style last-piece stalemate exemption to quiet SEE pruning. Evaluator
oracle parity is unchanged (1100/1100 static positions at optimism
0/50/114, 5367/5367 move-sequence positions, 7962/7962 unique null-sequence
FENs). In paired color-reversed matches against the frozen 3.2 final binary,
the 240-game 5+0.05 prototype triage measured +2.90 ± 23.40 Elo, the
120-game 30+0.3 guard measured +0.00 ± 22.70 Elo, and the 240-game 10+0.1
fresh-seed confirmation measured −15.90 ± 19.40 Elo (95% CIs all include
zero; no statistically resolved strength change). No Elo gain is claimed;
the release rests on measured correctness.

The tables and historical session notes below describe earlier 3.0/3.2
measurements and are retained for context.

v3.0 cumulative gains over v2 (sum of 6 SPRT-confirmed shipped
improvements at TC 5+0.05, conc=6, each measured against the immediate
prior baseline):

| Improvement | ELO @ sample size |
|---|---|
| Bullet flag-out fix | +22.6 ± 37 (200g) |
| A2-v2 history weights | +27.9 ± 17 (400g) |
| A3 search margins | +33.1 95% CI (+11.9, +54.6) (600g) |
| A5 LMR-statScore divisor | +38.4 95% CI (+16.7, +61.1) (600g) |
| A9 joint-cluster retune | +28.8 95% CI (+3.5, +54.7) (400g) |
| A10 falling-eval-divisor | +27.2 95% CI (+1.4, +53.0) (400g) |

**Bullet TC strength estimate**: ≈ 2600-2700 SF-Elo (up from v2's
~2500-2600). Long-TC validation (60+0.6, 200g): +17.4 ELO with 95% CI
(-21, +56) — meaningfully positive but not statistically conclusive at
the LTC sample size used. Most session gains are bullet-specific.

Tactical suite results @ fixed depth (300 / 130 / 130 positions):

| Suite | Depth | Solved (NNUE) | Solved (classical-only) |
|---|---|---|---|
| WAC (Win at Chess) | 12 | 94-96 % | 184/198 = 92.9 % |
| mate-in-3 | 8 | ~96 % | ~97 % |
| mate-in-5 | 12 | ~88 % | n/a |

Classical-only WAC is measured at depth 8 (faster validation for
Texel tuning regression checks). The 184/198 result is the project
best across the entire 16-round eval expansion (2026-05-12/14).

## Building

Requires `g++` 12+ with C++20 support and GNU make. From the project
root:

```
make build              # default release build (AVX2 + LTO)
make bench              # build then run a deterministic NPS bench
```

Architecture targets:

```
make build ARCH=x86-64          # SSE2 baseline for older 64-bit CPUs
make build ARCH=x86-64-avx2     # default; works on most modern CPUs
make build ARCH=x86-64-bmi2     # adds PEXT (Zen 3+, Ice Lake+)
make build ARCH=x86-64-avxvnni  # compile-time AVX-VNNI dpbusd (Alder Lake+)
make build ARCH=x86-64-avx512   # AVX-512 (Skylake-X+, Zen 4+)
make build ARCH=native          # auto-detect via -march=native
```

Historically, a dedicated AVX-VNNI build measured **+29.6 ± 35.6 ELO**
over the AVX2 build in a 200-game `5+0.05` match. The default AVX2 build now
runtime-dispatches the AVX-VNNI FC0 kernel on capable CPUs with AVX2 fallback,
so a separate AVX-VNNI build is no longer required; the final release bench
and strength caveats are documented in the project reports.

Distribution-ready stripped binaries:

```
py tools/build_release.py      # clean-builds all five portable x86-64 variants
                               # plus manifest and SHA256SUMS under ./dist/
```

See [docs/BUILDING.md](docs/BUILDING.md) for full options including PGO,
debug builds, and the bundled Texel tuner.

## NNUE network files

The default shipping evaluation needs one NNUE file in the engine's working
directory:

- `nn-1a298aa575a0.nnue` - official Stockfish 19 SFNNv16 network (~94 MB)

Download and verify it with:

```
py tools/fetch_sf19_network.py
```

or fetch it manually from the official network mirror and check the SHA-256
listed in [docs/NNUE.md](docs/NNUE.md).

Legacy SFNNv10 networks (`nn-c288c895ea92.nnue`, `nn-37f18f62d772.nnue`) are
**not supported by this build**: setting `EvalFile` to one is rejected as
non-SFNNv16 and leaves the active SFNNv16 network untouched. The protected
v3.2 source baseline retains the old SFNNv10 implementation if needed.

The SF19 network retains its upstream license/provenance; see
[docs/NNUE.md](docs/NNUE.md) and the accompanying technical reports.

If no network file is present, Hypersion falls back to its classical
evaluator. It still plays — just much weaker.

## Running

After building and placing `nn-1a298aa575a0.nnue` next to the executable:

```
./Hypersion
> uci
> position startpos
> go movetime 1000
> bestmove e2e4 ponder ...
```

It speaks UCI 1.0; any UCI-compatible GUI (Cute Chess, Arena, BanksiaGUI,
ChessBase, Scid, Fritz, …) will drive it.

## UCI options

| Option | Default | Range | Notes |
|---|---|---|---|
| `Hash` | 64 | 1–65536 | TT size in MB |
| `Clear Hash` | — | button | clear the transposition table |
| `Threads` | 2 | 1–1024 | Validated lazy-SMP default; use 1 for deterministic benchmarks. |
| `MultiPV` | 1 | 1–256 | number of principal variations to report |
| `EvalFile` | `nn-1a298aa575a0.nnue` | string | sole supported network format: SF19 SFNNv16 |
| `SyzygyPath` | empty | string | Syzygy tablebase directory |
| `SyzygyProbeDepth` | 1 | 1–100 | minimum search depth before Syzygy probing |
| `Syzygy50MoveRule` | true | check | count rule-50 draws when probing tablebases |
| `SyzygyProbeLimit` | 7 | 0–7 | maximum tablebase pieces to probe (0 disables) |
| `BookFile` | `Perfect2023.bin` | string | optional Polyglot book |
| `OwnBook` | true | check | use the opening book |
| `BookBestMove` | false | check | always pick highest-weight book move |
| `Ponder` | false | check | advertise pondering support to the GUI |
| `UCI_Chess960` | false | check | explicit Chess960 protocol mode: king-takes-rook castling notation for UCI output/input; castling legality always supports Chess960 FENs |
| `Skill Level` | 20 | 0–20 | weaker play at low values |
| `UCI_LimitStrength` | false | check | enable Elo limiting |
| `UCI_Elo` | 1500 | 500–3300 | target rating when limit-strength is on |
| `UCI_AnalyseMode` | false | check | hint that the GUI is analysing, not playing |
| `UCI_ShowWDL` | false | check | show win/draw/loss estimates in `info` output |
| `UCI_Opponent` | empty | string | opponent info from GUI (`<title> <rating> <type> <name>`) |
| `UCI_MatchOpponent` | false | check | auto-match opponent ELO (offset curve, see below) |
| `UCI_GameRated` | false | check | per-game rated/casual flag (set by lichess-bot) |
| `UCI_GameTournament` | false | check | per-game tournament flag — when true, ELO matching applies even in rated games |
| `PersistCorrHist` | false | check | persist correction history to `CorrHistFile` |
| `CorrHistFile` | `hypersion_corrhist.bin` | string | correction-history file path |
| `Move Overhead` | 30 | 0–5000 | ms reserved for GUI / network latency |
| `Contempt` | 0 | −200 to 200 | draw aversion |

The opponent-matching behavior with `UCI_MatchOpponent=true`:

| Game type | Engine plays |
|---|---|
| Rated, non-tournament | Full strength (preserves global ELO) |
| Rated tournament | Match opponent ELO (-50 underbid, see curve below) |
| Casual, any opp w/ rating | Match opponent ELO |
| Anything w/o opp rating | Full strength |

Offset curve (bot plays N ELO below opponent rating):

| Opp rating | Bot underbid |
|---|---|
| <800 | -175 |
| 800-1200 | -150 to -175 |
| 1200-1600 | -150 |
| 1600-2000 | -125 |
| 2000-2400 | -100 |
| 2400-2600 | -75 |
| 2600+ | -50 |

## Contributing

Hypersion v4.0.1 currently prioritizes correctness, portability,
reproducible releases, and low-cost measured improvements. Large NNUE training
and telemetry campaigns are deferred because they require substantially more
compute; they are not prerequisites for contributing useful work.

If you're interested in contributing:

- **NNUE retrain** (deferred, compute-intensive): use
  `nnue-pytorch`, train a fresh net on Hypersion self-play data or the
  public Stockfish training datasets (e.g. `linrock/test80-2024` on
  HuggingFace). Drop the resulting `.nnue` file into the engine's
  working directory; only SFNNv16-format networks (Stockfish 19 architecture)
  are accepted by this build, so trainer output must match that architecture.
- **Long-TC SPSA** (deferred unless resources are explicitly available): the session SPSA campaigns ran at
  `nodes=50000` (bullet-equivalent depth ~10-12). LTC-specific tuning
  campaigns (`nodes=500000+` or `tc=60+0.6`) should find further gains.
- **Bug reports / specific-position blunders**: open issues with the
  problematic FEN and Hypersion's response.
- **Portable tests and tooling**: improve UCI lifecycle, perft, release,
  cross-compiler, and architecture coverage without requiring match farms.

Open an issue or PR at <https://github.com/RenCopp/Hypersion>.

## Repository layout

```
Hypersion/
├── src/                  C++ engine source
│   └── fathom/           bundled Syzygy probe (Fathom)
├── tools/tuner/          Texel-style tuner for classical eval
├── testing/              minimal portable CI validation harness
├── docs/                 build + NNUE-download guides
├── .github/workflows/    CI build job
├── Makefile
├── LICENSE               GPL-3.0-or-later
├── AUTHORS
└── README.md
```

## Acknowledgements

- **Anthropic's [Claude](https://claude.com)** — Hypersion was developed
  with substantial implementation help from Claude, including the NNUE
  port from Stockfish 18, incremental accumulator updates, the Finny
  refresh cache, search-margin retuning for NNUE, and many other parts
  of the engine. Architectural direction was RenCopp's; Claude wrote and
  audited the code under that direction.
- **Stockfish** - The default network is Stockfish 19's official
  `nn-1a298aa575a0.nnue` (SFNNv16: HalfKAv2_hm + FullThreats + PP_3Wide).
  The legacy Stockfish 18 SFNNv10 evaluator was removed from the active
  build to avoid a second conflicting accumulator layout. Stockfish is GPL-3
  licensed and Hypersion inherits that license.
- **Fathom** — Syzygy tablebase probing (bundled in `src/fathom/`).
- The chess-programming community at <https://www.chessprogramming.org>.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
