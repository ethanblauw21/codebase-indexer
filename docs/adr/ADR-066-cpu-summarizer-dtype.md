# ADR-066: Pick the CPU Summarizer's dtype from a Measurement

**Status:** accepted
**Date:** 2026-12-28
**Branch:** `feature/adr-066-cpu-summarizer-dtype`
**Reviewer:** @edb
**Backlog:** [B-081](../backlog.md#b-081)
**Depends on:** [ADR-027](./ADR-027-summarizer-adaptive-batching.md) (the summarizer worker, its 96-text group and `_group_timeout_s`, and the 2026-09-24 CPU timing)
**Depended on by:** none yet

## Context

**The code before this change** picked the summarizer's dtype three different ways:

- `IsolatedChunkSummarizer`, the class the indexer uses, defaulted to `dtype="float16"` on every
  device. Its docstring gave the reason: about 3 GB of model RAM instead of 6 GB.
- The model host's loader in `src/model_host.py` hardcoded `"float16"`.
- The in-process `ChunkSummarizer` used float32 on CPU and float16 on CUDA.

**The failure.** In the #112 gate baseline on the Runner PC (2026-12-15), a CPU index summarized
0 of 147 texts. A 96-text group timed out twice against `_group_timeout_s(96)` = 1,620 s, which
allows about 16.9 s per text, and the summarizer then disabled itself for the run. The gate ran with
`OMP_NUM_THREADS=8`, `MKL_NUM_THREADS=8`, torch 2.15.0+cpu and transformers 4.57.6 on an i9-13950HX.

**The two data points we had disagreed, or at least did not settle it:**

- ADR-027's laptop run (2026-09-24, 14 torch threads) found three float16 chunks the same speed as
  float32 or slightly faster (4.0, 9.5 and 15.5 s).
- A probe on the Runner PC took 117.1 s for 4 short float16 texts, model load included.

They came from different machines with different torch builds and thread counts, and neither timed
both dtypes on the same chunks on the Runner PC. Dtype was the leading suspect and not proven.

It also might not be the whole fix. The laptop's float32 figures for prompts of about 4,000 tokens
(57 to 71 s a chunk) are already far above 16.9 s, so a group of long chunks may exceed its limit in
any dtype.

## Decision

Measure first, with `tools/cpu_dtype_bench.py`, then change `src/` to match.

1. **CPU ships the fastest dtype measured on the Runner PC**, out of float16, float32 and bfloat16.
   "Fastest" is the lowest total time over the same chunks at batch size 1, counting each chunk once
   (the median of its repeats). Load time is recorded apart and is not part of the total.
   **It is float32.**
2. **CUDA stays float16.**
3. **An explicit `dtype=` still wins** over the device's default. The default comes from one place,
   `summarizer.default_dtype(device)`, which `IsolatedChunkSummarizer`, the model host's load and
   `ChunkSummarizer` all use: float32 on a CPU, float16 on every other device. `dtype=` is a
   code-only override. `indexer.toml` has no key for the summarizer's dtype (`[embeddings].dtype`
   is the embedder's).
4. **If dtype alone doesn't bring a 96-text group under its limit**, the CPU group size or timeout
   changes too. The CUDA values don't change. **It doesn't**, so off CUDA a worker job is 8 texts
   with a limit of 120 + 60 + 180 s a text, which is 1,620 s for a full one. The slowest float32
   text measured took 79.9 s, so 180 s leaves about 2x.
5. **`tools/cpu_dtype_bench.py --check`** holds the code to the measurement: it fails when the CPU
   dtype `IsolatedChunkSummarizer` ships is not the fastest one in the results file.
6. **Off CUDA, pass 1 caches each group as it finishes** (added after the code review of
   2026-12-30). Pass 1 writes the cache and a progress line only when a `summarize_batch` call
   returns, and it handed over 192 texts a call, so stopping a CPU run could lose hours of finished
   summaries. `IsolatedChunkSummarizer.slice_size` is now one 8-text group off CUDA; CUDA stays at
   192. `HostSummarizer` names no slice size, so pass 1 still hands it 192 texts, including when it
   falls back to its own worker.

## Results (Runner PC, 2026-12-28)

**Verdict: dtype is confirmed as *a* cause of the failure, but not the only one.** float16 took about
twice as long as float32 on the CPU, and float32 alone is still too slow for a 96-text group.

Measured with `tools/cpu_dtype_bench.py` at `b2d7add`: i9-13950HX, 8 threads, torch 2.15.0+cpu,
transformers 4.57.6, `Qwen/Qwen2.5-Coder-1.5B-Instruct`, batch size 1, 160 new tokens forced, two
repeats of six chunks of this repo's `src/`. The raw figures are in
`tools/results/cpu_dtype_bench.json`. Seconds are the median of each chunk's repeats.

| Prompt tokens | float16 | float32 | bfloat16 | float16 ÷ float32 |
|---|---|---|---|---|
| 250 | 34.6 | 33.4 | 36.9 | 1.04 |
| 250 | 33.3 | 30.2 | 38.1 | 1.10 |
| 1,396 | 85.1 | 42.5 | 95.9 | 2.00 |
| 1,407 | 88.6 | 42.5 | 90.8 | 2.09 |
| 3,486 | 196.7 | 76.5 | 198.8 | 2.57 |
| 3,497 | 192.1 | 79.1 | 190.6 | 2.43 |
| **All six** | **630** | **304** | **651** | 2.07 |
| Load, not in the total | 8.7 | 8.6 | 7.5 | |
| Peak process memory, MiB | 6,297 | 9,242 | 3,726 | |

The two dtypes are nearly equal at about 250 prompt tokens, float32 is about 2x faster at 1,400 and
about 2.5x at 3,500. bfloat16 was no faster than float16.

**Why the group size and timeout change too. This is a projection, not a measurement:** a
straight-line fit of seconds against prompt tokens, assuming every text generates all 160 new tokens,
applied to the 96 longest of p-queue's 147 texts (at `cfa917a`), load included:

| | float16 | float32 | bfloat16 | limit |
|---|---|---|---|---|
| Projected, s | 7,448 | 4,103 | 7,839 | 1,620 |

Even float32 is projected at about 2.5 times the limit, so a 96-text group would still time out and
the summarizer would still disable itself. Hence CPU groups of 8 and 180 s a text (Decision 4).

**ADR-027's laptop run.** Its three float16 chunks timed the same as float32 or slightly faster. That
ADR doesn't give their prompt lengths. **Inference:** they were short prompts, since 4.0 to 15.5 s is
far below the same run's 57 to 71 s for ~4,000-token prompts, and at 250 tokens the two dtypes are
within about 10% here too. So it fits the short-prompt result above. The laptop was not retimed.

**The Runner PC gate probe.** 117.1 s for 4 short float16 texts, less about 8.7 s of load, is about
27 s each. That is in line with short prompts here in either dtype (30 to 35 s at 250 tokens with all
160 new tokens), so the probe alone was never evidence against float16.

**Why the #112 gate used the CPU on a machine with a GPU.** Its environment,
`D:\dep_gate\W\baseline\venv`, has a CPU-only PyTorch build (`2.15.0+cpu`), so CUDA is never
available there. Suggested fix, **not applied**: install a CUDA build of PyTorch in that environment.
Real indexing on the Runner PC should use the GPU; the CPU is the fallback for when no GPU is usable.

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
- `--check` on the committed results fails against the code the timing ran on, which shipped float16,
  and passes with float32.
- The script uses the CPU even with a GPU in the machine. The summarizer model and the embedder's
  tokenizer must already be in the Hugging Face cache.
- It loads the real model three times and generates 13 times per dtype, so allow a long run. It
  prints each chunk's time. A stopped run leaves a file that `--check` refuses; start it again.
- In the results, `projection.project_git_sha` should be the SHA above.

## The p-queue proof run on the Runner PC

**It passed: 147 of 147 texts were summarized.** The log is
[`tools/results/cpu_index_p-queue.log`](../../tools/results/cpu_index_p-queue.log), committed byte for
byte. The goal card gives `1580cb5` as the commit it ran; the log itself names no commit.

| | From the log |
|---|---|
| Project | `D:\adr066\p-queue`, 14 files, 155 chunks |
| Summarizer | `device=cpu`, `dtype=torch.float32` |
| `Pass 1 summarizer:` | 147 distinct texts: 147 summarized, 0 empty (oom 0, error 0, blank 0) |
| Pass 1 | 14:50:28 to 15:55:04, about 65 min |
| Whole run | ended 16:04:03, about 74 min after pass 1 began |

It meets all three pass criteria below: 147 summarized, no `summarization disabled` line, and no text
without a summary. No group failed or hit its limit either (there is no `Worker failed` line). The log
does not record the p-queue SHA or the thread settings; 147 distinct texts is the count at `cfa917a`.

**The run predates the pass 1 slice change (Decision 6), and hasn't been repeated.** The dtype, group
size and time limits are the same as in the run. 192 is a multiple of 8, so the worker also gets the
same texts in the same groups. What changed is that pass 1 caches them and prints a progress line
after each group, where the log has one `[summarize 147/147]` line at the end.

It also shows `SetPriorityClass failed (error 6)`, so the worker ran at normal priority. That is
[B-082](../backlog.md#b-082), still open.

**To repeat it,** check out the code to be tested on the Runner PC. The commands run that checkout's
indexer from inside a p-queue checkout at `cfa917af261fb6db9eb1281221ba21093eb49e3d` that has no
`.code-index`. An existing one is moved aside, not deleted. They overwrite the committed log. Put the
two paths in `<indexer>` and `<p-queue>`, in PowerShell:

```powershell
$indexer = "<indexer>"
Set-Location "<p-queue>"
git checkout cfa917af261fb6db9eb1281221ba21093eb49e3d
if (Test-Path .code-index) { Move-Item .code-index "..\p-queue-code-index-$(Get-Date -Format yyyyMMdd-HHmmss)" }
$env:CODE_INDEXER_DEVICE = "cpu"
$env:OMP_NUM_THREADS = "8"
$env:MKL_NUM_THREADS = "8"
$env:HF_HUB_OFFLINE = "1"
cmd /c "D:\dep_gate\W\baseline\venv\Scripts\python.exe `"$indexer\src\incremental_indexer.py`" > `"$indexer\tools\results\cpu_index_p-queue.log`" 2>&1"
```

**It passes when** `tools/results/cpu_index_p-queue.log` shows all three:

1. A nonzero summarized count on the `Pass 1 summarizer:` line.
2. No line containing `summarization disabled`.
3. At most 5% of the texts without a summary. The indexer prints
   `WARNING: <n> of <total> texts got no summary.` when any are missing; for 147 texts, `<n>` may be
   at most 7.

Expect about an hour and a quarter, and don't run it under a shorter time limit. The model host stays
off on the CPU (`enabled = "auto"`), so the run uses the indexer's own summarizer worker.

## Consequences

**Better:** the CPU default rests on a timing from the machine that failed, and `--check` keeps the
two from drifting apart. CPU-only indexing now finishes with summaries: the p-queue proof run
summarized 147 of 147 texts. A stopped CPU run keeps every finished group (tested with a fake
worker, not by stopping a real run).

**Worse:**

- The summarizer takes about 6 GB of weights on CPU instead of 3 GB, and its measured peak process
  memory was 9,242 MiB against 6,297 MiB. That cost is accepted: a model that fits in 3 GB and
  summarizes nothing is worth less. `dtype=` overrides it in code only. No config key exists, so a
  user short of memory can't set float16.
- CPU summarizing is still slow: tens of seconds a text.
- On CPU, pass 1 prints a progress line every 8 texts. If the summarizer gives up, the lines for the
  rest of the list all print at once.
- A device that is neither a CPU nor CUDA, such as a forced `mps`, gets float16 with the CPU's group
  size, pass 1 slice and limits. None of that was tried. The indexer's worker and the model host
  loaded float16 there before this change too; the in-process `ChunkSummarizer`, which nothing in
  `src/` constructs, loaded float32 there and now loads float16.
- A model host switched on by hand on a CPU-only machine (`[model_host].enabled = true`) has its own
  request limit in `src/model_client.py`, 600 s plus 30 s a text, which long texts may still pass.
  It was not measured or changed here. Pass 1 also hands it 192 texts at a time, so stopping such a
  run can lose that many.

**Neutral:** CUDA keeps float16, 96-text groups, 192-text slices and the same limits. `cuda:0` now
counts as CUDA in `ChunkSummarizer` too, which used to load float32 for it.

## Alternatives Considered

| Option | Why rejected |
|--------|-------------|
| Change the CPU default to float32 without timing it | Not proven. ADR-027's laptop run saw no float16 penalty. |
| Only raise the timeout or shrink the group | Could hide a slow dtype and leave CPU indexing needlessly slow. It was needed as well as float32 (Decision 4). |
| Keep 96-text CPU groups and give each text 180 s | A group's limit would be almost 5 hours, so a hung worker would go unnoticed that long. |
| Turn summarization off on CPU | CPU-only indexing is meant to produce summaries (B-081). |

## Implementation Log

> Updated during development. Record deviations from the design, surprises, and decisions made in the moment.

- [x] `tools/cpu_dtype_bench.py` with `--check`, and its model-free tests
- [x] Runner PC timing, committed as `tools/results/cpu_dtype_bench.json`
- [x] State here whether the timing confirms dtype as the cause, against both data points above
- [x] The `src/` change: the CPU dtype in `IsolatedChunkSummarizer` and the model host's load, the
      comments that call float16 the deliberate CPU default, and the float16 assertion in
      `tests/test_footprint_summarizer_priority.py`; the CPU group size or timeout if Decision 4 applies
- [x] A CPU index of p-queue on the Runner PC, with its log committed: a nonzero summarized count, no
      "summarization disabled" line, and at most 5% of texts without a summary
- [x] Set status to `accepted`
- [x] Resolve the downstream obligations listed in **Depended on by** (none)

**Notes:**

- 2026-12-28: the timing ran on the Runner PC at `b2d7add`. The results file is committed unedited
  (source SHA-256 `2dd75c35c07f8b11782ca3f8819125245c67c3105fa52871234ec553bb0235b9`).
- 2026-12-28: `_group_timeout_s(n)` with no device still returns the CUDA limit, because the bench
  script calls it that way for its projection.
- 2026-12-28: the `SetPriorityClass` failure seen in the same gate log is
  [B-082](../backlog.md#b-082), not fixed here.
- 2026-12-30: recorded the proof run (147 of 147, about 74 min) and accepted this ADR.
- 2026-12-30: the planning session ran `/code-review high` on `5f2ae25...730e1f3`. It returned three
  findings, each marked important (line numbers as at `730e1f3`):
  1. `src/incremental_indexer.py:1098`: stopping a CPU index in pass 1 loses hours of finished
     summaries. **Fixed** in `5f23f66` (Decision 6). With calls that small, texts sent after the
     worker is given up on would be missing from the `Pass 1 summarizer:` line, so the same commit
     makes `summarize_batch` count them.
  2. `src/summarizer.py:306`: float32 raises peak CPU memory (6,297 to 9,242 MiB for 1.5B) and no
     `indexer.toml` setting restores float16. **Rebutted, no code change.** @edb accepted this cost
     in the goal's answers: "About 3 GB more RAM on CPU for float32 is fine." The measured
     difference is 2,945 MiB. The missing setting is a feature request, not a correctness, security
     or data-loss bug. `dtype=` is a code-only override and no config key exists.
  3. `src/summarizer.py:306`: a forced `CODE_INDEXER_DEVICE=mps` got float32, though only a CPU was
     measured. **Fixed** in `e44890f`.

  That review covered the range above, not the two fix commits.
