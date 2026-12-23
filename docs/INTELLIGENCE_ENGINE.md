# Vortex Terminal — Evidence-Grounded Intelligence Engine

**Branch:** `arena/3c13c5dd-linux-vortex-terminal` (merged with `origin/main` @ `ab24748`, the local AI orchestrator architecture)
**Design principle:** evidence and deterministic verification determine what is presented as established fact — never model consensus, confidence, length, or majority vote.

---

## 1. Architecture after implementation

```text
User objective (preserved verbatim)
   |
   +-- EvidenceEngine (backend/intelligence/evidence.py)
   |     collects real tool outputs, OS observations, logs, user files,
   |     application records, deterministic calculations, approved retrieved
   |     docs, security artifacts; hashes, bounds, quarantine injection
   |     -> identical EvidencePackage (fingerprint) for every model
   |
   +-- Profiles (profiles.py) -> general / research / data_analysis /
   |     coding / cybersecurity / operational_recommendation / creative
   |
   +-- Governance (governance.py) -> installed models approved via existing
   |     manager.catalog / router.model_status / role activation
   |
   +-- Sequential assessment (model_runner.py)
   |     Model A (primary) -> store -> unload ->
   |     Model B (independent reviewer, NO A output) -> store -> unload ->
   |     [deterministic checks] ->
   |     Model C (conditional adjudicator, only if justified + affordable) -> unload
   |
   +-- DeterministicVerifier (verifiers.py)
   |     AST arithmetic, JSON/XML, exit-code/diagnostic comparison,
   |     security result comparison, Python syntax, configuration kv,
   |     citation existence
   |
   +-- TriangulationEngine (triangulation.py)
   |     claim-level statuses, contradiction detection, evidence precedence,
   |     6 honest outcomes, evidence-support class (no confidence %)
   |
   +-- AnswerSynthesizer (synthesis.py)
         one coherent answer from the verified claim ledger only
```

Authority boundary remains unchanged:
`AI models → Planner → Guardian → Typed Adapter → ExecutionManager`.
Models never approve, execute, change scope, manufacture evidence IDs or tool results.

## 2. Reuse of existing architecture

* `backend/models/router.py` — `model_status`, `hardware_profile`, `loopback_http_endpoint`, `_chat`, `_consult_llamafile`, `_model_keepalive`, Ollama/GGUF/llamafile providers.
* `backend/models/manager.py` — `catalog`, `routing_preferences`, role activation as approval source.
* `backend/models/local_registry.py` / `local_runtime.py` / `ollama_client.py` / `evidence.py` / `orchestrator.py` (PR #35) — digest-bound operator approval and benchmark validation; `local_registry.snapshot` is now the authoritative source for orchestrated models, and managed models run through `local_runtime.infer` (memory guard + `GATE` serialisation).
* `backend/models/gguf.py::unload`, `backend/models/llamafile.py::server_stop` — model release.
* `backend/vortex_backend.py::Store` — SQLite WAL, hash-chained audit, `redact`, `safe_file_target`, `build_plan`, retention/prune.
* `backend/orchestrate.py` — `_conversation_turn` and `finish_task` hooks (observed operations generate evidence packages).
* `backend/security/guardian.py::evaluate` — untouched independent authority.
* `src/components/TerminalView.tsx` / `App.tsx` — real turn data now feeds the new expandable `VerificationPanel.tsx`.

## 3. Key contracts

* `EvidenceItem`: `evidence_id`, `source_type`, `source_reference`, `content`, `timestamp`, `scope`, `content_hash`, `trust_level`, `execution_metadata`, `truncated`, `omitted_chars`, `omitted_note`, `injection_suspected`, `included_in_model_prompt`.
* `Claim`: `claim_id`, `statement`, `category` (`OBSERVATION`, `FACT`, `INFERENCE`, `ASSUMPTION`, `RECOMMENDATION`, `UNKNOWN`), `originating_model`, `role`, `supporting_evidence_ids`, `contradicting_evidence_ids`, `verification_method`, `verification_result` (`SUPPORTED`, `PARTIALLY_SUPPORTED`, `CONTRADICTED`, `UNVERIFIED`, `INSUFFICIENT_EVIDENCE`, `OUT_OF_SCOPE`), `remaining_uncertainty`, `invalid_citation_ids`, `deterministic_check_ids`.
* Triangulation outcomes: `AGREEMENT_SUPPORTED`, `AGREEMENT_UNVERIFIED`, `DISAGREEMENT_RESOLVED`, `DISAGREEMENT_UNRESOLVED`, `SINGLE_MODEL_ANALYSIS`, `INSUFFICIENT_EVIDENCE`.
* Evidence support classes: `High evidence support`, `Moderate evidence support`, `Limited evidence support`, `Unverified`, `Contradicted`, `Unable to determine`. Numerical confidence is never emitted.

### New API routes (local sidecar)
* `GET /api/intelligence/profiles` — verification profiles
* `GET /api/intelligence/models` — approved/excluded installed models and resources
* `GET /api/intelligence/records`, `/api/intelligence/records/<id>`, `/api/intelligence/records/operation/<operation_id>`
* `POST /api/intelligence/verify` — explicit evidence-grounded analysis. Caller-supplied `operation`, `plan` and `guardian` payloads are **never** trusted as observed evidence: only operations and plans already persisted in the local SQLite store are accepted, and the Guardian verdict is recomputed by `security.guardian.evaluate`. Caller-supplied `calculations` are ignored; authoritative calculation evidence is recomputed from the objective. `reviewed` feedback cannot be set directly through the HTTP API.
* `POST /api/intelligence/feedback`, `GET /api/intelligence/feedback` — feedback linked to model versions, claims and evidence

### Settings (`backend/config.py`)
* `intelligence_enabled` (default `true`)
* `intelligence_approved_models` (optional comma-separated operator allow-list; empty = existing role governance)
* `intelligence_model_timeout_seconds` (default `90`)
* `intelligence_verify_conversation` (default `true` for research/data/coding/security/recommendation profiles)

## 4. Phase-by-phase record

| Phase | Changed files | Tests / results |
|---|---|---|
| 0 — audit | none (read-only) | Traced conversation, router, manager, council, guardian, execution, frontend; found missing evidence/claim/triangulation layer |
| 1 — evidence & claims | `backend/intelligence/{__init__,types,evidence,claims,profiles,storage}.py`, `backend/vortex_backend.py` (schema/prune), `backend/config.py` | `tests/test_intelligence_engine.py::EvidenceEngineTests`, `DeterministicVerificationTests`: hashes, truncation omissions, injection quarantine, planned vs executed commands |
| 2 — independent assessment | `backend/intelligence/{governance,model_runner,engine}.py` | A/B identical evidence envelope, B isolation, sequential unload, C gating, single-model and unavailable fallbacks |
| 3 — deterministic verification | `backend/intelligence/verifiers.py` | AST arithmetic override, JSON/XML, exit-code comparison, security evidence, Python syntax, citation existence |
| 4 — triangulation | `backend/intelligence/triangulation.py` | Unsupported agreement stays `AGREEMENT_UNVERIFIED`, contradictions detected/resolved, evidence precedence |
| 5 — synthesis | `backend/intelligence/synthesis.py` | Answer built from verified ledger; no concatenation, no confidence %, objective preserved |
| 6 — interface | `src/components/VerificationPanel.tsx`, `src/types/terminal.ts`, `src/components/TerminalView.tsx` | Main answer remains primary; collapsed verification trail with claims, evidence, checks, disagreements, feedback |
| 7 — evaluation, feedback & security | `backend/intelligence/{feedback,evaluation}.py`, `tests/evaluation/suite_v1.json`, `tests/test_intelligence_engine.py`, `scripts/verify_intelligence_live.py`, `tests/evaluation/live_intelligence_check.sh` | 35 unit/integration tests pass; real production `run_turn("whoami")` → `finish_task` produced a stored verification record with observed command evidence; no Guardian bypass |
| Audit fixes | `backend/intelligence/{triangulation,verifiers,synthesis,storage,model_runner,governance,engine,evaluation}.py`, `backend/models/evidence.py`, `backend/orchestrate.py`, `backend/vortex_backend.py`, `tests/test_intelligence_engine.py` | 9 findings fixed with 13 regression tests (API evidence forgery, scoped disagreement resolution, winner exclusion, agreement gating, inconclusive checks, verbatim objective, orchestrator approval/digest invalidation, single runtime, no double model pass, bounded prompts, honest evaluation metrics) |

## 5. Tests executed in this environment

```bash
python3 -m compileall -q backend cli
python3 -m unittest tests.test_intelligence_engine -v          # 35/35 pass
python3 -m unittest tests.test_intelligence_engine \
    tests.test_local_orchestrator tests.test_local_real_inference \
    tests.test_conversation_routing -q                         # 153 run, all pass (6 real-Ollama skipped)
python3 -m unittest discover -s tests -p 'test_*.py' -q        # 830/901 pass (65 dist/index.html env failures, 6 real-Ollama skipped)
```

**Pre-existing environment failures (unrelated to this feature):** tests that require `dist/index.html` (`npm run build` / Electron packaging; `node_modules` and `dist` are absent in this checkout). `tsc --noEmit` could not run because `node_modules` is absent; TypeScript changes were checked statically. Six tests requiring a live Ollama server with real models are skipped here (CI runs them).

## 6. Honest limitation — real model inference blocked in Arena

This sandbox has **no `ollama` binary, no local Ollama API on `127.0.0.1:11434`, and no installed GGUF/llamafile models**. Therefore no real model inference results are claimed here. The contract harness in `tests/test_intelligence_engine.py` validates *orchestration reliability only*; the evaluation runner reports `model_quality.status = "blocked_no_local_models"` and `model_quality.metrics = null` accordingly.

### Exact live validation on your Linux installation

```bash
# Prerequisites: already-installed approved local model(s), no downloads performed here
ollama serve
./vortex serve --bind-host 127.0.0.1 --bind-port 8765

# Full live acceptance (HTTP verification, real observed operation, versioned suite, feedback)
bash tests/evaluation/live_intelligence_check.sh

# Or directly (uses only digest-benchmarked, operator-approved local models):
python3 scripts/verify_intelligence_live.py --report out/intelligence_live_report.json
```

Inspect the verification trail in the Terminal UI: each answer with evidence or local models now shows a collapsed **VERIFICATION TRAIL** panel with the original objective, models actually consulted, model completion/unload status, extracted claims linked to real evidence IDs, deterministic checks, resolved/unresolved disagreements, missing evidence, and feedback buttons.
