# Hypersion Testing Protocol (sole-SFNNv16 overhaul)

This is the source of truth for assessing engine changes on the overhaul branch.
It is designed for a resource-limited local host, so it never turns a noisy point
estimate into an Elo claim.

## 1. Engine under test

- Sole NNUE backend: Stockfish 19 **SFNNv16** (`src/nnue_sf19.*`) with the official
  network `nn-1a298aa575a0.nnue`
  (SHA-256 `1A298AA575A085434D29027978DC36867FE9C5BCEA9376654B7A8EBA1E52DFC2`).
- There is no second NNUE architecture. `setoption name EvalFile value <empty>`
  unloads SFNNv16 and selects the classical fallback; classical results are
  correctness/diagnostic evidence only and must never support a shipping-strength
  claim.
- Every engine process must run with its executable directory as CWD (or an
  explicit `dir=`) so the network resolves. The harnesses in `testing/` do this.
- Any NNUE-affecting change must first pass exact Stockfish 19 oracle parity
  (`testing/test_sfnnv16.py` and the 1100-position static/move oracle checks).
- Preserve the protected v3.2 baseline at `C:\Engine\Hypersion-v3.2-baseline`
  (tag `baseline-v3.2`, binary SHA-256
  `3AA485881A673657D51024EEC45A336FCA27AA0EFD4AC6FC902C3F4A29BED992`).
  Never build in a directory whose existing binary must remain unchanged; use a
  copied tree for clean rebuilds.

## 2. Classify the change

- **Correctness / UCI / parser / lifecycle / loader fix:** focused regression,
  fuzz, oracle parity, sanitizers and deterministic bench. Self-play is optional.
- **Search, evaluation or move-ordering feature/tune:** paired Cute Chess match
  with shipping SFNNv16, `Threads=1`, `Hash=64`, `OwnBook=false`, fixed seeds.
- **Time-management feature:** game-clock testing and a slower-TC guard; report
  both Elo and flag/timeout counts.
- **Memory / SIMD / layout / PGO feature:** exact parity on affected paths,
  deterministic bench, clean-process NPS as the median of at least seven runs
  (interleaved with baseline), then strength at two TCs.
- **Classical-fallback-only change:** classical test only; no shipping claim.

## 3. Mandatory pre-match gates

Before spending games on a rebuilt candidate:

1. Warning-free clean optimized build in an isolated tree.
2. Deterministic UCI `Threads=1` `bench 13` with expected signature; check
   `testing/BENCH_SIGNATURE`.
3. `test_sfnnv16.py`, `test_smoke.py`, `test_uci_lifecycle.py`,
   `test_uci_fuzz.py`, `test_sfnnv16_fuzz.py`, SMP soak, and ASan/UBSan suites
   when the change can affect any of those areas.
4. A short same-binary null check after harness changes.
5. Record SHA-256 of candidate, baseline and network in a manifest.

## 4. Match invariants

Use `testing/sprt.py` or `testing/field_gauntlet.py`:

- `OwnBook=false`, `Threads=1`, `Hash=64`, pondering off.
- Every opening is a color-reversed pair (`-repeat 2`, even game count).
- Explicit `-srand`; for independent confirmation change the seed and/or opening
  sample.
- Broad legal EPD openings (`testing/openings/popularpos_lichess_v3.epd`).
- **No eval-based resign/draw adjudication** for new strength claims. Games end
  by the rules of chess or a uniform hard `-maxmoves` cap; record the cap.
  Legacy Dec-2026 matches used `-draw/-resign` adjudication and are labelled as
  such; do not mix those protocols when comparing candidates.
- No `-recover` for a result that will be used as evidence (it is diagnostic only).
- Keep binaries and network in a stable copied directory while matches run.
- Put generated PGNs, logs and manifests outside tracked source (ignored
  `testing/` or `C:\Engine\out\...`).

## 5. Decision ladder

### Stage 0 — smoke (20-40 games)
Catches crashes, gross slowdowns, illegal moves and startup failures. No Elo
authority.

### Stage 1 — paired triage (240 games, e.g. 5+0.05 or 3+0.03)
Report W-L-D, Elo with 95% CI, seed, TC, concurrency, and manifests.
- infrastructure/correctness failure: reject;
- catastrophic result with entire 95% CI below -50 Elo: reject/tombstone;
- otherwise record INCONCLUSIVE / advance only on theory + trend.

### Stage 2 — sequential confirmation (SPRT)
Cute Chess SPRT `elo0=0`, `elo1=10` or `15`, `alpha=beta=0.05`, cap 600-800
games, at 5+0.05 or slower. H1 accepted = pass this TC; H0 accepted = reject and
tombstone the exact formulation; cap reached = INCONCLUSIVE (not a tombstone).
For local-resource exhaustion only: an explicit owner cutoff after >=150 games
is a practical tombstone, not H0 and not an Elo regression claim.

### Stage 3 — generalization guard
Before shipping a search/eval/TM change that passed Stage 2, run at least 120-160
games at a slower TC (e.g. 30+0.3) with a fresh seed; it must not accept a
regression hypothesis. TM changes also need a bullet/blitz flag-rate check.
Then run an independent fresh-seed Stage-2 confirmation at a different TC.

### Shipping rule
Ship only after H1 accepted and the generalization guard passes. A fixed-node or
fast-TC-only point estimate never ships a search claim. Any accepted source change
must be rebuilt cleanly and re-pass all oracle/correctness gates; update the final
binary hash and reports only after that.

## 6. SPSA on the sole-SFNNv16 base

- Knobs are the runtime `Tune_<NAME>` UCI options (see `src/search.cpp`).
- Prefer **TC-mode** SPSA at 5+0.05 (or slower) or a slower-TC SPRT gate after a
  fixed-node proxy. Historical fixed-node campaigns (`nodes=50000..500000`) often
  failed to transfer to LTC; do not repeat that mistake.
- Use `testing/spsa.py` with explicit parameter JSONs, color-reversed pairs,
  fixed per-iteration seed, manifests and `-maxmoves 200`.
- A tuned point is a **candidate**, not a ship: compare its values (via
  `Tune_*` options on the frozen final binary) against defaults with Stage-2 SPRT,
  then Stage-3 guard. Only then apply with `testing/apply_spsa_result.py --apply`,
  rebuild and revalidate.
- Consult `src/search.cpp` tombstones before retuning or reopening a mechanism.
  Do not retry a tombstoned formulation without a materially new mechanism,
  regime or diagnostic.

## 7. Bench and speed

- `bench 13` is deterministic only with `Threads=1` (via UCI `setoption name
  Threads value 1`), not by direct `Hypersion.exe bench` (default Threads=2).
- For speed, collect >=7 clean-process samples, interleave baseline/candidate,
  discard warm-up, report median and spread. Do not convert a bench speedup into
  an Elo claim.

## 8. Reporting

Keep each experiment's manifest, log, PGN and verdict together under
`C:\Engine\out\validation\...`. Report W-L-D, Elo +/- 95% CI, SPRT LLR/bounds,
TC, threads, hash, seed, opening set, adjudication policy, binary/network hashes,
and any in-flight/omitted games. Never fabricate binary-analysis evidence; use
the existing REA/Ghidra records or mark the claim as source-level only.
