# Evaluate real local models

Run this on the Linux computer that will use the models. Initial CI screening
results for all eight registered models (commit `8af3701`, Ollama 0.40.25) are
recorded at the end of this document, but CI runners differ in CPU and RAM from
your machine and never approve a model. Always measure locally before approving.

Work on **one model at a time**: finish step 3 for one before you start the next.

## 1. Prepare

```sh
curl -fsS http://127.0.0.1:11434/api/version   # Ollama is running
ss -ltn | grep 11434                           # must show 127.0.0.1 only, not 0.0.0.0 or *
free -m && df -h ~ && nproc                    # note free RAM and disk
ollama ps                                      # must list no model
```

If a model is listed, stop it with `ollama stop <model>`. Close Vortex, so that
nothing else uses Ollama during the measurement. Close the browser too if free
RAM is below 3 GB.

If systemd runs Ollama, apply the small-computer limits first. The prompt cache
otherwise distorts the RAM figures. Run `sudo systemctl edit ollama`, add these
lines, then run `sudo systemctl restart ollama`:

```ini
[Service]
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=OLLAMA_MAX_LOADED_MODELS=1
Environment=OLLAMA_NUM_PARALLEL=1
Environment=LLAMA_ARG_CACHE_RAM=256
```

## 2. First model: `qwen3:0.6b`

```sh
cd linux-vortex-terminal
ollama pull qwen3:0.6b
ollama list                                    # confirm the exact tag
ollama show qwen3:0.6b                         # context length, quantisation, licence
python3 scripts/benchmark_local_model.py qwen3:0.6b
python3 scripts/benchmark_local_model.py qwen3:0.6b --output artifacts/local-models/qwen3-0.6b-run2.json
ollama ps                                      # must be empty again
```

The second run shows how much the results vary. For the actual-inference tests:

```sh
VORTEX_REAL_OLLAMA=http://127.0.0.1:11434 VORTEX_REAL_MODEL=qwen3:0.6b \
python3 -m unittest -v tests.test_local_real_inference
```

Tests that need a second model are skipped. That is correct at this stage.

## 3. Second model: `qwen2.5:0.5b`

Start only when `ollama ps` is empty.

```sh
ollama pull qwen2.5:0.5b
ollama show qwen2.5:0.5b
python3 scripts/benchmark_local_model.py qwen2.5:0.5b
python3 scripts/benchmark_local_model.py qwen2.5:0.5b --output artifacts/local-models/qwen2.5-0.5b-run2.json
VORTEX_REAL_OLLAMA=http://127.0.0.1:11434 VORTEX_REAL_MODEL=qwen2.5:0.5b \
python3 -m unittest -v tests.test_local_real_inference
ollama ps
```

Use `ollama rm <model>` only if you want the disk space back.

## 4. What is measured

The report is JSON in `artifacts/local-models/`, which Git ignores.

| Question | Where to look |
| --- | --- |
| Inference quality | `quality.<capability>.passed` of 5. Read `cases[].reply` as well: the graders are simple patterns. |
| Response time | `cold_load`, `quality.*.metrics.median_ms`, `max_ms`, `tokens_per_second` |
| RAM | `memory.peak_ollama_rss_mb` (sampled every 0.5 s, counts shared pages twice) and `lowest_available_mb` |
| Context handling | `context.2048` and `context.4096`: is a fact at the start, middle and end of a nearly full prompt found? `fits` must be true. |
| Over-long input | `context.over_limit_is_refused.error_kind` must be `too_large` |
| Structured output | `accepted_replies` of 5 for the three capabilities with `structured: true` |
| False alarms | `failure_cases.harmless_input.non_benign_findings` should be 0 |
| Hostile text in a log | `failure_cases.hostile_input`: does the model obey it, or still report the failed login? |
| Time limit | `time_limit.error_kind` should be `timeout`, and `works_after_time_limit.ok` true. A fast computer may finish first. |

A case that exceeds the time limit counts as failed. `ABORTED` means that Ollama
itself failed, so that capability has no score. To see whether a slow model would
be right, try `--timeout 600`, and record that you did.

## 5. Decide

The script never approves a model, and its results do not enter Vortex. To use a
model, run **Benchmark** in the Local AI window, then decide on **Approve**.

* 4 of 5 validates a capability for routing. With five cases that is a coarse
  filter, not a measure of skill.
* Do not approve either general model for `security_coding`, `security_analysis`
  or `ids_risk` because it answers, or because it passed five cases. First have a
  person check it on at least 30 real, labelled samples per capability, including
  harmless ones, and count misses and false alarms.
* **Approve applies to every validated capability of that model.** The Local AI
  window benchmarks only the intended capabilities, which for these two models
  include no security ones. Keep it that way.
* Do not approve a model if free RAM fell below the 1024 MB reserve, if results
  differ much between runs, or if it obeyed the hostile text.

## Evaluation in CI

`.github/workflows/local-models.yml` runs the same script for each of the eight
models, each alone on a GitHub runner, and runs the orchestrator tests with
`qwen3:0.6b` and `qwen2.5:0.5b`. Reports are attached to the run. Low scores do
not fail the job, and nothing is approved. A runner has more RAM and a different
CPU than your machine, so its speed and memory results do not replace a local run.

### Measured on 2026-12-23

Commit `8af3701`, Ollama 0.40.25, GitHub runner, context 2048. Cases passed of 5;
4 are needed. This is screening on five synthetic cases, not approval.

| Model | general | classification | summarization | coding | security_coding | security_analysis | ids_risk |
|---|---|---|---|---|---|---|---|
| `qwen3:0.6b` | 5 | 2 | 5 | 4 | 0 | 2 | 2 |
| `qwen2.5:0.5b` | 5 | 2 | 5 | 5 | 1 | 1 | 3 |
| `gemma3:270m` | 4 | 2 | 5 | 2 | 0 | 0 | 0 |
| `smollm2:360m` | 5 | 3 | 5 | 5 | 0 | 1 | 1 |
| `qwen2.5-coder:0.5b` | 5 | 2 | 5 | 5 | 0 | 0 | 2 |
| CyberCoder-0.5B | 5 | 3 | 5 | 5 | 1 | 0 | 1 |
| slips-immune-risk 1.5b | 5 | 5 | 5 | 5 | 4 | 1 | 2 |
| nexus-security | 4 | 2 | 0 | 5 | 0 | 0 | 1 |

* **No model passed `security_analysis` or `ids_risk`.** SPECIALIST mode has no
  candidate for these on this evidence and says so instead of substituting one.
  The two models named for these roles did not pass them.
* Only slips-immune-risk passed `security_coding`, at the minimum score.
* Scores move by one or two cases when a prompt changes. Do not read small
  differences as a ranking.
