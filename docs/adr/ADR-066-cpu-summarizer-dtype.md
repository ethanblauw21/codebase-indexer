# ADR-066: Pick the CPU Summarizer's dtype from a Measurement

**Status:** proposed
**Date:** 2026-12-28
**Branch:** `feature/adr-066-cpu-summarizer-dtype`
**Reviewer:** @edb
**Backlog:** [B-081](../backlog.md#b-081)
**Depends on:** [ADR-027](./ADR-027-summarizer-adaptive-batching.md) (the summarizer worker, its 96-text group and `_group_timeout_s`, and the 2026-09-24 CPU timing)
**Depended on by:** none yet

## Context

**The code today** picks the summarizer's dtype three different ways:

- `IsolatedChunkSummarizer`, the class the indexer uses, defaults to `dtype="float16"` on every
  device. Its docstring gives the reason: about 3 GB of model RAM instead of 6 GB.
- The model host's loader, `src/model_host.py:185`, hardcodes `"float16"`.
- The in-process `ChunkSummarizer` uses float32 on CPU and float16 on CUDA.

**The failure.** In the #112 gate baseline on the Runner PC (2026-12-15), a CPU index summarized
0 of 147 texts. A 96-text group timed out twice against `_group_timeout_s(96)` = 1,620 s, which
allows about 16.9 s per text, and the summarizer then disabled itself for the run. The gate ran with
`OMP_NUM_THREADS=8`, `MKL_NUM_THREADS=8`, torch 2.15.0+cpu and transformers 4.57.6 on an i9-13950HX.

**The two data points we have disagree, or at least do not settle it:**

- ADR-027's laptop run (2026-09-24, 14 torch threads) found three float16 chunks the same speed as
  float32 or slightly faster (4.0, 9.5 and 15.5 s).
- A probe on the Runner PC took 117.1 s for 4 short float16 texts, model load included.

They come from different machines with different torch builds and thread counts, and neither timed
both dtypes on the same chunks on the Runner PC.

**Dtype is not yet proven as the cause.** It is the leading suspect, and the only way to settle it is
to time the dtypes on the machine that failed, on the same chunks.

Dtype may also not be the whole fix. The laptop's float32 figures for prompts of about 4,000 tokens
(57 to 71 s a chunk) are already far above 16.9 s, so a group of long chunks may exceed its limit in
any dtype.

## Decision

Measure first, with `tools/cpu_dtype_bench.py`, then change `src/` to match.

1. **CPU ships the fastest dtype measured on the Runner PC**, out of float16, float32 and bfloat16.
   "Fastest" is the lowest total time over the same chunks at batch size 1, counting each chunk once
   (the median of its repeats). Load time is recorded apart and is not part of the total.
2. **CUDA stays float16.**
3. **An explicit `dtype=` still wins** over the device's default.
4. **If dtype alone doesn't bring a 96-text group under its limit**, the CPU group size or timeout
   changes too. The CUDA values don't change.
5. **`tools/cpu_dtype_bench.py --check`** holds the code to the measurement: it fails when the CPU
   dtype `IsolatedChunkSummarizer` ships is not the fastest one in the results file.

If bfloat16 wins, `_worker_init` has to learn it: today it loads any name other than `"float16"` as
float32.

## Running the timing on the Runner PC

Run it from the root of a checkout of this branch (`feature/adr-066-cpu-summarizer-dtype`), in
PowerShell, with the #112 gate's existing environment, `D:\dep_gate\W\baseline\venv`. The projection
needs a p-queue checkout (`https://github.com/sindresorhus/p-queue`) at SHA
`cfa917af261fb6db9eb1281221ba21093eb49e3d`, outside this one; put its path in `<p-queue>`.

```powershell
git -C <p-queue> checkout cfa917af261fb6db9eb1281221ba21093eb49e3d
$env:OMP_NUM_THREADS = "8"
$env:MKL_NUM_THREADS = "8"
$env:HF_HUB_OFFLINE = "1"
D:\dep_gate\W\baseline\venv\Scripts\python.exe tools\cpu_dtype_bench.py --project <p-queue> --out tools\results\cpu_dtype_bench.json
D:\dep_gate\W\baseline\venv\Scripts\python.exe tools\cpu_dtype_bench.py --check tools\results\cpu_dtype_bench.json
```

- The output path is `tools/results/cpu_dtype_bench.json`. Commit it whatever the verdict.
- **`--check` is expected to fail on this branch if float32 or bfloat16 wins**, because the code
  still ships float16. That is the signal for the `src/` change, not a failed run.
- The script uses the CPU even with a GPU in the machine. The summarizer model and the embedder's
  tokenizer must already be in the Hugging Face cache.
- It loads the real model three times and generates 13 times per dtype, so allow a long run. It
  prints each chunk's time. A stopped run leaves a file that `--check` refuses; start it again.
- In the results, `projection.project_git_sha` should be the SHA above.

## Consequences

**Better:** the CPU default rests on a timing from the machine that failed, and `--check` keeps the
two from drifting apart.

**Worse:** if float32 wins, the summarizer takes about 6 GB of RAM on CPU instead of 3 GB. That cost
is accepted: a model that fits in 3 GB and summarizes nothing is worth less.

**Neutral:** CUDA behaviour is unchanged.

## Alternatives Considered

| Option | Why rejected |
|--------|-------------|
| Change the CPU default to float32 now | Not proven. ADR-027's laptop run saw no float16 penalty. |
| Only raise the timeout or shrink the group | Could hide a slow dtype and leave CPU indexing needlessly slow. It stays the second step (Decision 4). |
| Turn summarization off on CPU | CPU-only indexing is meant to produce summaries (B-081). |

## Implementation Log

> Updated during development. Record deviations from the design, surprises, and decisions made in the moment.

- [x] `tools/cpu_dtype_bench.py` with `--check`, and its model-free tests
- [ ] Runner PC timing, committed as `tools/results/cpu_dtype_bench.json`
- [ ] State here whether the timing confirms dtype as the cause, against both data points above
- [ ] The `src/` change: the CPU dtype in `IsolatedChunkSummarizer` and the model host's load, the
      comments that call float16 the deliberate CPU default, and the float16 assertion in
      `tests/test_footprint_summarizer_priority.py`; the CPU group size or timeout if Decision 4 applies
- [ ] A CPU index of p-queue on the Runner PC, with its log committed: a nonzero summarized count, no
      "summarization disabled" line, and at most 5% of texts without a summary
- [ ] Set status to `accepted`
- [ ] Resolve the downstream obligations listed in **Depended on by** (none yet)

**Notes:**
<!-- Add dated comments as you go -->
