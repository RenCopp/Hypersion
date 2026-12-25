# NNUE network file (Stockfish 19 SFNNv16)

Hypersion uses **one** NNUE backend and one network file: the genuine
**Stockfish 19 SFNNv16** architecture. The legacy Stockfish 18 SFNNv10
big/small evaluator was removed from this build to avoid a second conflicting
accumulator layout.

| File | Size | SHA-256 | Role |
|---|---|---|---|
| `nn-1a298aa575a0.nnue` | 98,511,183 bytes | `1A298AA575A085434D29027978DC36867FE9C5BCEA9376654B7A8EBA1E52DFC2` | Official Stockfish 19 default network; sole supported NNUE file |

The network is **GPL-3 licensed** and is intentionally not tracked in Git to
keep source clones small. Place it in the engine's working directory (or next
to the executable and launch from there).

## Architecture

- SFNNv16 format version `0x6A448AFA`, network hash `0xA85B2205`, FT hash
  `0xCB685313`, layer-stack hash `0x63337116`.
- Features: HalfKAv2_hm (22,528) + FullThreats (59,808) + PP_3Wide (4,560)
  = 86,896 inputs.
- Dimensions `(86896, 1024, 32, 32, 1)`, 8 PSQT buckets, 8 layer stacks,
  paired squared/clipped activations, `OutputScale=16`.
- Evaluator: SF19-style lazy incremental accumulators stored per `StateInfo`
  (`SF19AccState`: per-perspective i16 accumulators, all 8 PSQT buckets,
  per-perspective generation/computed flags, and `DirtyPiece`/`DirtyThreats`/
  `DirtyPawnPairs` transition metadata). Changed-index updates use AVX2 tiled
  accumulation; `forward()` replays from the nearest computed ancestor or
  rebuilds with a full refresh at a barrier/king move. The default
  `ARCH=x86-64-avx2` build runtime-dispatches an AVX-VNNI `fc0_vnni` FC0
  kernel on capable CPUs and keeps the AVX2 kernel as fallback. Search also
  uses the SF19 root-average evaluation optimism term.

Networks with a different format version, including SFNNv10
(`nn-c288c895ea92.nnue`, `nn-37f18f62d772.nnue`), are rejected without
changing the active SFNNv16 network.

## Download and verify

Official Stockfish network release source:
<https://github.com/official-stockfish/networks/releases> and the Fishtest
network mirror used by Stockfish. Download `nn-1a298aa575a0.nnue` and verify:

```powershell
py tools/fetch_sf19_network.py   # downloads + verifies SHA-256 atomically
# or manually:
Get-FileHash nn-1a298aa575a0.nnue -Algorithm SHA256
# 1A298AA575A085434D29027978DC36867FE9C5BCEA9376654B7A8EBA1E52DFC2
```

## Startup and explicit selection

On startup Hypersion logs:

```
info string nnue_sf19: loaded SFNNv16 network nn-1a298aa575a0.nnue
```

If no valid file is present it prints a warning and falls back to the classical
evaluator. You can select another SF19-format file at runtime:

```
setoption name EvalFile value /path/to/nn-1a298aa575a0.nnue
```

There is no `EvalFileSmall` or `EvalUseSmallOnly` option in this build.

## License

The Stockfish 19 network and format definitions are GPL-3. Hypersion is also
GPL-3. Preserve upstream notices when redistributing the network file.
