# Local AI orchestrator

Vortex can use small local models through native Linux Ollama. One orchestrator
(`backend/models/orchestrator.py`) decides which of them take part in a task.
Models only write text. Actions still go Planner → Guardian → Typed Adapter →
ExecutionManager, and a model answer never becomes a command by itself.

## First use

1. Install and start Ollama (Models view, or your own service on `127.0.0.1:11434`).
2. Type `localai` in the terminal, or open **Local AI** in the start menu.
3. **Download** a model. Vortex downloads one at a time and queues the others.
4. **Benchmark** it. Only a passed benchmark (at least 4 of 5 cases) validates a capability.
5. **Approve for routing.** Nothing is approved for you.

Until a model is approved, Auto keeps using the earlier advisory route and says so.

| Exact tag | Intended role |
| --- | --- |
| `qwen3:0.6b` | General reasoning, classification |
| `qwen2.5:0.5b` | Light general use |
| `gemma3:270m` | Minimal-resource fallback |
| `smollm2:360m` | Summaries |
| `qwen2.5-coder:0.5b` | Coding |
| `hf.co/Nitishsharma9/CyberCoder-0.5B:latest` | Security of code |
| `FableForge-AI/nexus-security:latest` | Security analysis |
| `stratosphere/qwen2.5-1.5b-slips-immune-risk:latest` | IDS and network risk |

These roles are intentions. Validated capabilities are stored separately, for one
model digest. If the model changes, benchmark and approve it again.

## Modes

| Mode | What happens |
| --- | --- |
| Auto | Uses the lowest-cost adequate mode and shows the reason. |
| Fast | One model, one answer, then validation. Another approved model is used only if the first is unavailable, and that is recorded. |
| Specialist | The best validated specialist gets a structured evidence packet. If there is none, Vortex says so and runs nothing else. It reports at most three findings, because a longer reply is cut off at the output limit. A coding specialist returns its code as text. |
| Council | A primary, then a reviewer that gets the same original packet and never sees the first answer. Findings are checked against the evidence; votes are not counted. An unfinished review is labelled as such. Council compares findings, so it reviews code for vulnerabilities and cannot cross-check written code. |

Choose a mode in this order of priority: one task (`@council …` at the start of
a line, or the selector in the Local AI and Agent Mode windows), the session
(selector beside the terminal input), the default (Configuration tab).

To have a log or code reviewed, put the question on the first line and paste the
material below it. With a mode selected (or local privacy and an approved model),
it goes to the models instead of the command planner.

After a command finishes, its output can be reviewed. The review runs in the
background, so a slow model never delays the command. The terminal shows that a
review is running and then replaces that line with the result, also after you
reopen the conversation. In Agent Mode each step
gets one review, not two.

## What the checks mean

A finding is **supported** when its quote occurs literally in the evidence it
cites. It is **not in evidence** when it names an address, path, CVE, hash or
port that the evidence lacks. Anything else is **unverified**. A supported quote
does not prove that the interpretation is right. The benchmark suites are small
screening tests, not proof of professional security ability.

A quote must have at least 10 characters. Replies that contain a destructive
command, a link that is not in the evidence, or a result that contradicts the
recorded exit status carry a warning. A missing warning is not proof that a
reply is right.

The question is limited to 2,000 bytes and a packet to eight items. Vortex says
so when it shortens a question or leaves out evidence. The answer limit is at
most one third of the context limit.

## Small computers

Defaults suit a CPU-only computer with about 8 GB RAM: one loaded model, one
request, a 2048-token context (4096 at most), and bounded answers. Before each
load Vortex compares the memory needed with the free RAM, less the reserve
(1024 MB by default), and refuses if it does not fit. Vortex unloads only models
it manages, not those of other programs.

`llama-server` also caches old prompts, by default up to 8 GB, and Ollama does
not report that memory. Vortex sets `LLAMA_ARG_CACHE_RAM=256` for servers it
starts. If systemd runs Ollama, set it yourself with `systemctl edit ollama`:

```ini
[Service]
Environment=LLAMA_ARG_CACHE_RAM=256
Environment=OLLAMA_MAX_LOADED_MODELS=1
Environment=OLLAMA_NUM_PARALLEL=1
```

## Storage and API

Tables `local_models`, `local_model_benchmarks`, `local_inference_runs`,
`local_inference_steps` and `local_ai_sessions` are separate from the security
audit. Runs keep a digest of the request rather than its text, the redacted
answer, timing, memory, validation and fallbacks. The latest 500 are kept.

Sidecar routes: `GET /api/local-ai`, `/environment`, `/runs`, `/runs/<id>`;
`POST /api/local-ai/` + `runs`, `explain`, `cancel`, `session-mode`, `pull`,
`load`, `unload`, `benchmark`, `benchmark/cancel`, `approve`, `enable`.
Turns and agent runs accept `ai_mode`. Only the sidecar talks to Ollama.

## Tests: mocked and actual

* **Mocked:** `tests/test_local_orchestrator.py` uses a scripted HTTP server
  (`tests/fake_ollama.py`). It proves the logic, not model quality.
* **Actual inference:** `tests/test_local_real_inference.py` is skipped unless
  you name a server and an installed model:

```sh
VORTEX_REAL_OLLAMA=http://127.0.0.1:11434 VORTEX_REAL_MODEL=qwen3:0.6b \
VORTEX_REAL_MODEL_2=qwen2.5:0.5b \
python3 -m unittest -v tests.test_local_real_inference
```

Recorded on 2026-12-23: all six actual tests passed with Ollama v0.40.25 built
from source, on 2 CPU cores and 3.9 GB RAM. The model was **SmolLM2-135M-Instruct
Q4_1**, which is *not* one of the eight. The second council model was a copy of
the same weights with a different digest, so that run tested switching and
comparison, not independent judgement. It scored 3 of 5 on general questions and
was correctly not validated.

Recorded on 2026-12-23: all eight registered models were measured once in
GitHub CI (commit `8af3701`, Ollama 0.40.25, context 2048; see
[LOCAL_MODEL_EVALUATION.md](LOCAL_MODEL_EVALUATION.md)) with five synthetic
cases per capability. None passed `security_analysis` or `ids_risk`, and only
`slips-immune-risk` reached 4/5 on `security_coding`. Those are screening
results, not approval, and CI runners have different CPU and memory from your
computer. **No model is approved for routing by default**; benchmark locally
and approve a model yourself before relying on it.

To measure them on your own computer, follow
[LOCAL_MODEL_EVALUATION.md](LOCAL_MODEL_EVALUATION.md). The desktop application has
its own checklist: [DESKTOP_VALIDATION.md](DESKTOP_VALIDATION.md).
