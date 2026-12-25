# Current implementation status

VORTEX 0.3.0 is a real Linux application. Production paths use installed host
tools, typed argv, and observed output only. Test doubles exist only inside
controlled tests.

**Automated validation is passing:** the Python unittest suite plus JS terminal,
window-control, frontend smoke, frontend auth, and frontend runtime smoke suites.

## Current validation — 2026-12-25

Measured on the commit that carries these notes (`npm ci` first; `node_modules/`
and `dist/` are gitignored).

- `npm test` → **PASS**: 970 Python tests plus all 11 JavaScript suites.
- `python3 -W error::ResourceWarning -X dev -m unittest discover -s tests` →
  **PASS**: 970 tests, zero `ResourceWarning`s escalated to errors.
- `python3 scripts/final_gates.py` → **PASS**: `FINAL: 10/10 (100%)`.
- `npx playwright test` (real Chromium, mocked sidecar) → **PASS**: 24/24,
  including focus lifecycle, the Local AI tab pattern, launcher grid navigation,
  three-viewport reachability of the header and command bar, and accessible names
  on every visible dropdown in all 15 popups.
- `npm audit` → **0** advisories (`vite` pinned to 7.3.8).
- UI review on rendered output: 1440×900, 834×1112 and 390×844. The two
  narrow-window defects it exposed (clipped header tabs, `Run` pushed off-screen
  at 390 px) are fixed. A rendered-DOM contrast audit over 17 screens found **0
  failing text nodes**.
- `scripts/release_gates.py` (11 gates) runs **11/11 on GitHub CI**; three of
  them (Electron binary, real GGUF weights, Mesa/X11 remote desktop) cannot run
  in this sandbox and fail honestly with an actionable message rather than
  skipping.

## Historic validation — 2026-09-20

See [`REAL_DEBUGGING_AND_ACCEPTANCE_PLAN.md`](REAL_DEBUGGING_AND_ACCEPTANCE_PLAN.md)
for the real-only ten-domain acceptance plan, exact evidence boundary, and
remaining prerequisite gates.

The current low-memory launcher and lifecycle pass was validated on a target-like
2-core / 3.8-GiB / no-swap Linux sandbox:

- `npm test` → **PASS**: 644 Python tests plus all 11 JavaScript suites.
- `python3 scripts/final_gates.py` → **PASS**: `FINAL: 10/10 (100%)`.
- A warning-instrumented full Python run → **PASS**: 644 tests, zero
  `ResourceWarning`s, and zero tracked open file/Popen handles at shutdown.
- The production React bundle repeatedly builds with the automatic **512 MiB**
  V8 cap and with the **384 MiB** OOM-retry cap. A controlled
  `transforming … Killed` first attempt retries and completes; `npm start`
  also completed through the real desktop-launch contract using the available
  test runtime.
- Production preview served the React shell and representative health,
  capability, dashboard, model, and settings endpoints successfully. A fresh
  Vite development server also proxied those real sidecar APIs successfully.
- A fresh Debian package was built and SHA-256-verified. Its extracted payload
  served the production shell plus health/capability/dashboard endpoints, and
  its CLI payload passed `doctor`, `health`, and database-integrity checks.
  The full suite also performs real unprivileged `dpkg --root` install,
  upgrade, and removal transactions.

Actual Electron GUI rendering and Playwright browser execution remain **not
runnable in this sandbox** because their downloadable browser binaries fail
before TLS setup (`ECONNRESET` / connection reset). A noninteractive `sudo`
preflight is available, but the sandbox also cannot connect to Debian APT
mirrors to install Chromium/Xvfb/VNC prerequisites. This is an environment
limitation, not presented as a passed GUI test; all runnable release gates are
green.

## 0.3.x — full-surface review, owner-aware crash recovery

- The desktop sidecar and every `vortex` CLI process share one SQLite store.
  Constructing an execution authority used to close *every* `running`
  operation as `unknown_after_crash`, so a concurrent `vortex run`/`turn`
  falsely declared another process's live, approved operation crashed and
  the waiting CLI then killed it. Operations now carry the owning process
  identity (pid + kernel start time); only rows whose owner is dead,
  recycled, or unknown are closed. Regression-tested, including pid reuse.
- `vortex … | head` no longer prints a `BrokenPipeError` traceback and keeps
  an honest exit code (`interrupted`).
- CLI exit code alignment: `PolicyError` (Guardian blocked, identity mismatch,
  scope denial, token required) now maps to exit 4 (`policy_denied`) as
  specified in `docs/EXIT_CODES.md`.
- Guardian security gate expanded: `unlink`, `truncate`, `mkswap`, and
  `find -delete` are identified as destructive commands. Non-destructive file
  arguments (e.g. `cat unlink.log`) remain unaffected.
- Planner robustness: requests containing newlines/shell syntax cleanly reject
  as `unsupported_shell_syntax` without triggering misleading systemd parser errors.
- Documentation brought back in line with the shipped code: remote desktop
  (VNC) status, test-suite counts, JSON `schema_version` contract wording.

## 0.2.22 — remaining hardening closed

Loopback preview alignment, Git config isolation, usable PTY scrollback with a
4 MiB live cap, sudo timestamp documentation, and a version bump to 0.2.22.

## 0.2.21 — local-AI-first advisory routing and install-flow audit

This round focused on the plan follow-up: re-review the app, investigate the
reported tool-installation failure, test the whole reachable surface, and fix
any remaining inaccuracies.

### What was implemented or tightened

- Local-AI-first advisory routing remains loopback-only and non-authoritative.
- Dependency inventory now covers Node.js, npm, pnpm, yarn, Go, Docker/Podman,
  reviewed wordlists, Ollama runtime, and the local model pool.
- Dependency proposals now distinguish:
  - reviewed apt-plan requests such as `install package <pkg>`
  - manual Ollama bootstrap guidance
  - manual local model-pool pull guidance
- Health/setup checks now surface Node.js, npm, pnpm, yarn, Go, Ollama, and
  model-pool readiness.
- Real read-only acceptance now treats an unavailable `systemctl` bus in this
  sandbox as an honest sandbox limitation instead of a false app failure.

### Defects found in the latest audit pass

| # | Defect | Why it mattered | Fix |
|---|---|---|---|
| 1 | Per-turn execution could lose the intended Ollama settings snapshot | A saved or per-turn Ollama endpoint was not always used consistently across execution analysis | Settings propagation was fixed across backend execution/orchestration/CLI paths and covered by regression tests |
| 2 | Dependency inventory counted `blocked` runtimes like Node/npm/yarn as missing installs | It looked like VORTEX had failed to install tools even when the binaries were already present on the host | Blocked runtimes are now reported as present-but-flagged, with security flags preserved |
| 3 | Dependency inventory ignored saved Ollama settings | `deps` could report the wrong endpoint/runtime state | Inventory now loads saved runtime settings before probing model status |
| 4 | Health/setup checks treated blocked runtimes as unavailable | First-run checks could falsely imply Node/npm/yarn/Go were absent rather than review-needed | Health now reports `warning` for blocked paths and setup checks accept that state honestly |

## Directive coverage

| Area | State |
|---|---|
| Real execution / PTY / NL Linux (reviewed adapters) | Done + tested |
| Guardian, risk policy, STOP ALL | Done + tested |
| Engagements / scope / exclusions / close | Done + tested |
| Tasks, resume, pause, reject, replay, replan bounds | Done + tested |
| Conversations, branch, export, search | Done + tested |
| Tool registry live probes | Done + tested |
| Agent council discovery (builtin + third-party probes) | Done + tested |
| Reports MD/HTML/JSON/PDF + assessment scope | Done + tested |
| Memory / procedures / experiences | Done + tested |
| Missing-dependency inventory and reviewed install proposals | Done + tested |
| User-local install, `vortex serve`, `vortex turn` | Done + tested |
| Android APK client | Done + tested |
| Linux desktop .deb packaging | Done + tested |
| Local-AI-first Ollama advisory routing | Done + tested; advisory only, loopback only |
| Ollama runtime/model-pool dependency visibility | Done + tested |
| Wordlist dependency proposal | Done + tested |
| Node/npm/pnpm/yarn/Go health/setup visibility | Done + tested |
| Docker/Podman runtime probe | Done + tested; execution remains limited |
| Third-party agent code execution | Out of scope by design — VORTEX never downloads or executes it |
| Docker/Podman sandbox execution | Not implemented |
| sqlmap / msf execution adapters | Not implemented |
| MCP | Not implemented |
| Authorized remote desktops (VNC/RFB in-app) | Done + tested; verified against a real VNC server in CI. RDP, clipboard/file/audio redirection, recording: not implemented |

## What the earlier “install failure” really was

There is no general silent installer in this product.

- `scripts/install-user.sh` writes only a launcher.
- `vortex install --user` writes only a launcher.
- Reviewed distro packages become reviewed apt plans.
- Those plans still require an operator/admin to execute them separately.
- Ollama remains operator-installed (verified managed flow in the Models view).
- Binaries found in unsafe paths may show as `blocked`, which means “present but
  not silently trusted,” not “missing because install failed.”

## Remaining host / release gates that cannot be faked

1. Real reviewed apt/systemd mutation on a host you administer
2. Real default Ollama runtime at `http://127.0.0.1:11434` on this sandbox host
3. Reviewed Docker/Podman sandbox execution beyond probe/inspect/log surfaces
4. Signed `.deb` release evidence on a release-controlled VM

## Intelligent terminal workbench (palette, search, dashboard)

The terminal now acts as a coherent operational workspace without replacing
the existing planner, Guardian, executor, conversation, or audit systems.

- **Command palette** (`vortex palette "<request>"`, leading `/` in the chat
  input, `POST /api/palette`). A leading `/` is a convenience command. Plan
  commands (`/health`, `/ports`) route through the same reviewed
  `build_plan` path, so Guardian/engagement/approval semantics are unchanged.
  Query commands (`/history`, `/search <term>`, `/dashboard`) are read-only
  local lookups and never execute anything.
- **Global search** (`vortex search <term>`, `GET /api/search?q=`). Searches
  operations, sessions, findings, artifacts, conversations/messages,
  engagements, and reports for a substring. Nothing is fabricated; an empty
  result is an honest absence.
- **Terminal dashboard** (`vortex dashboard`, `GET /api/dashboard`). Live host
  facts (distribution, kernel, memory, CPU, load, disk), tool inventory
  (installed/catalog/blocked/unavailable), AI/model status, session count, and
  findings. VPN is deliberately reported as `unavailable` because no reviewed
  VPN/Secure Network Mode subsystem exists in this build.
- **Registry metadata**. `inventory()` now reports license, installation
  method, and declared dependencies per tool, so the palette/dashboard can
  label tools honestly instead of guessing.

Persistence, the audit hash chain, redaction, output caps, and the
no-fabrication rule all still apply.

## Asset graph (observed-only)

The terminal exposes an **asset graph** (`vortex assets`,
`GET /api/assets/graph`, Assets view in the UI) that is derived solely from
records VORTEX actually observed or an operator declared:

- **Nodes**: engagements, declared/authorized targets (classified as
  ip / host / url / network), observed findings, operations, the tools they
  invoked, tasks, and PTY sessions / shell locations.
- **Edges**: `authorizes` (engagement → target), `reported_in` (finding →
  engagement), `from_task` / `from_operation` (finding → task/operation),
  `used` (operation → tool), `scoped_to` (operation → target), `under`
  (operation → engagement), `runs_in` (session → location).
- **No fabricated links**: a target, tool, or topology edge appears only
  because it exists in the store or an operator declaring scope put it there.
  An empty graph is an honest empty graph; a finding without a target never
  invents one.

## Results popup actions

A finished result with observed output offers contextual actions in the plan /
analysis card: **VERIFY** (re-checks the audit hash chain against
`/api/audit/verify`), **REPORT** (looks up the real operation report and opens
its Markdown download), and **EXPORT** (downloads the active conversation
JSON). The buttons only appear for a result that actually produced commands, and
each action uses an existing endpoint — no duplicate data or invented state.
"Explain"/"Analyze" remain the reviewed local planner and analysis surfaces
already provided by the pipeline.

## Historical validation summary

- `python3 -m unittest discover -s tests` → PASS (`Ran 431 tests ... OK`)
- `npm test` → PASS (431 Python tests + terminal emulator/window control/frontend
  smoke/frontend runtime/frontend auth/agents local-AI/HUD/responsive suites all PASS)
- `python3 scripts/final_gates.py` → PASS (`FINAL: 10/10 (100%)`)
- `npm run lint` → PASS
- `npm install` / `npm ci` → PASS (postinstall fetches the Electron binary up
  front; unreachable sources degrade to clear remediation, exit 0)
- `VORTEX_REAL_ACCEPTANCE=1 ... ./tests/linux_acceptance.sh` → PASS
- Live sidecar HTTP probe (36 endpoints, all 200) + `POST /api/workspace/turn`,
  `/api/plan`, `/api/palette` (plan + query), `/api/engagements`, `/api/mobile/apk`,
  `/api/desktop/deb` → PASS
- Live CLI validation (24 subcommands: `doctor`, `health`, `tools`, `adapters`,
  `agents`, `deps`, `model status`, `sandbox`, `db integrity`, `audit verify`,
  `dashboard`, `assets`, `search`, `palette`, `plan`, `history`, `memory`,
  `learning`, `tasks`, `conversations`, `plugins`, `benchmark`, `host-tools`) → PASS
- Real end-to-end run (plan → `linux.system.identity` → real `whoami` output →
  SHA-256 evidence digest → analysis `EXECUTED/PASS` → report md/html/json/pdf →
  conversation → valid audit chain) → PASS
- OSINT authorized-HTTP run against a controlled target
  (`security.http.headers` → real `HTTP/1.0 200 OK`, evidence digest,
  `EXECUTED/PASS`) → PASS
- Failure handling: `failed` command (`/bin/false`), `timeout`
  (`timed_out`), `interrupted` (`cancelled`), tool/network/model/unauthorized
  unavailable → PASS
- GIS/satellite/geolocate/map requests → honest `abstain` with zero commands →
  PASS (nothing fabricated)
- Live loopback local-AI state check (no runtime → honest `unavailable`) → PASS

## Final audit report

See `docs/FINAL_AUDIT_REPORT.md` for the per-section (§1–§62) 10/10 validation
matrix. Every capability that can run in this sandbox is green and verified
against real host data; capabilities that require an external provider, a real
Ollama runtime, or a physical device are reported as **NOT TESTABLE IN SANDBOX**
rather than pretended to work.

## Bottom line

Everything reachable in this sandbox for the recent plan is green. The remaining
unknowns are real environment limits outside this sandbox, not untested claims
inside the codebase.
