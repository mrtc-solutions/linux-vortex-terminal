# Application trust audit and phased acceptance plan

Status: re-audited, remediated, and re-tested on **Linux** on top of commit
`a599815` (audited baseline; all work below is on `arena/f4c9b1ab-linux-vortex-terminal`).
Date: 2026-12-25.
Companion documents: [`REAL_DEBUGGING_AND_ACCEPTANCE_PLAN.md`](REAL_DEBUGGING_AND_ACCEPTANCE_PLAN.md)
(debugging workflow, ten acceptance domains), [`CI.md`](CI.md) (the runner that
supplies the graphical/model prerequisites).

## Scope and trust standard

This audit separates source-level findings, checks that actually ran here, and
checks blocked by this sandbox. Historical reports and CI results are cited as
context and — where the exact commit was queried — as evidence.

The application has two frontends (`src/` React 19 and `frontend/` compatibility
UI), two runtime targets (Linux/Electron and web), a Python sidecar/API and CLI,
and local-model, terminal, and remote-desktop paths. **A passing mock suite
proves only its tested contract.** Real acceptance needs the production UI, a
real sidecar, actual browser/Electron processes, and actual host/model/
remote-desktop dependencies.

“10/10” is a gate score, not proof that no other bug exists. No gate is complete
while its required evidence is missing, skipped, mocked in place of a required
real dependency, or collected against a different commit. A gate this
environment cannot supply is labelled **BLOCKED BY PREREQUISITE**, never PASS.

## Headline result

| Layer of proof | Result |
|---|---|
| Every gate this sandbox can execute | **PASS.** `final_gates.py` = **10/10 (100%)**; `npm test` = 970 tests + 11 JS suites; production build; **24/24 real-Chromium** browser tests; **5/5 × 3** real-sidecar live UI modes; real `dpkg` package transactions; read-only host acceptance |
| `scripts/release_gates.py` (11 real gates) | **3 gates cannot run in this sandbox** — native Electron, real model inference, real VNC target — because three required hosts are unreachable from here. Proven by HTTP probes, not assumed |
| All 11 real release gates, on **this branch's final commits** | **PASS — `FINAL RELEASE CHECKS: 11/11 (100%)`** — run [`51827766518`](https://github.com/mrtc-solutions/linux-vortex-terminal/actions/runs/51827766518) for `c546c15` (`browser` 1m50s, `release-acceptance` 10m26s), and earlier run [`51784743653`](https://github.com/mrtc-solutions/linux-vortex-terminal/actions/runs/51784743653) for `6fb8762` `browser` job 1m48s, `release-acceptance` job 10m8s; step *“All eleven release gates, no skipped checks”* = `success`; `remote-desktop-acceptance` evidence artifact (2,010 B) uploaded. This covers native Electron/IPC/PTY, real GGUF inference, and the real VNC target |
| Dependency advisories | **Remediated this pass.** `npm audit` went from **6** (1 critical, 3 high) to **0** |
| Accessibility / keyboard | **Implemented and measured.** Window focus entry/return + Tab containment, real tab pattern with roving focus, launcher grid arrow navigation, a browser fixture that fails on console errors and failed requests, three-viewport review with the narrow-window defects it exposed now fixed, accessible names on all 10 native dropdowns, and a rendered-DOM contrast audit with **0 failing text nodes across 17 screens** |

**CI did its job on this branch.** The first real-acceptance run against these
commits reported **10/11 (90%)**: gate 3 (Python suite) failed on a 1-in-64 flake
that local runs had missed. The cause was a genuine CLI defect (approval tokens
beginning with `-`), now fixed and pinned by a deterministic regression test.
This is exactly why the blocked gates must be run on real infrastructure instead
of being declared green from a sandbox.

A local `11/11` is therefore not attainable in this container, but the shortfall
is **infrastructure, not code**: no reachable host serves an Electron binary, a
GGUF weight file, or Mesa/X11 packages. Every blocked gate was verified to fail
honestly (non-zero exit with an actionable message) rather than silently skip.

**The full eleven gates have since passed on CI against this branch's final
commit `6fb8762`** (`FINAL RELEASE CHECKS: 11/11 (100%)`), so every domain —
including native Electron/IPC/PTY, real model inference, and the real VNC
target — now has commit-matched evidence rather than inference.

## Verified baseline (this re-audit)

Measured on 2026-12-25 from the repository root. `node_modules/`, `dist/`, and
`artifacts/` are gitignored, so building produced no untracked output.

### Environment and static checks

| Check | Result | Evidence |
|---|---|---|
| Toolchain | PASS | `node` v22.22.3 (declares `>=22.12.0`), `npm` 10.9.8, `python3` 3.11.2, Debian bookworm |
| Dependency install | PASS | `npm ci` → 112 packages, exit 0. `postinstall` correctly reported no Electron binary and printed the browser fallback |
| Lint + typecheck | PASS | `npm run lint` exit 0 — `compileall` + **28** × `node --check` + `npx tsc --noEmit` |
| Production build | PASS | `npm run build` exit 0 → `dist/index.html` 737,939 B, 1,978 modules, ~3.4 s (`vite-plugin-singlefile`, one inlined file) |
| Dependency advisories | **FIXED** | Before: 6 (1 critical `vite`, 3 high `electron`/`undici`/`source-map-js`, 1 moderate, 1 low). After `vite` 7.3.2→**7.3.8** plus compatible transitive updates: **`found 0 vulnerabilities`** |

### Test suites

| Check | Result | Evidence |
|---|---|---|
| `npm test` | PASS | Exit 0 — **970 tests, `OK (skipped=6)`** in 359.2 s, then all **11** JavaScript suites green (`terminal`, `windows`, `frontend`, `frontend_runtime`, `frontend_auth`, `agents_local_ai`, `hud`, `responsive`, `agent`, `ensure_electron`, `start`). Re-run *after* the dependency update with the same result |
| Skipped tests (enumerated) | FINDING | All 6 are `test_local_real_inference.RealInferenceTests`, gated on `VORTEX_REAL_OLLAMA`/`VORTEX_REAL_MODEL`. `npm test` proves the model **contract**, never real inference — so it does not cover the model gate |
| `scripts/final_gates.py` | PASS | **`FINAL: 10/10 (100%)`**, exit 0. Includes `unauth_rejected: True`, `traversal_blocked` **6/6**, `allowlist: True`, `role_blocked: True`, offline-safe advisor roster, live HTTP smoke over 11 endpoints, CLI smoke. Its own docstring marks it regression-level (mocked model inference) |
| Host acceptance script | PASS | `VORTEX_REAL_ACCEPTANCE=1 ./tests/linux_acceptance.sh` exit 0 — real `doctor`, `adapters`, `db integrity` (`sqlite: ok`, audit head valid, `valid: true`), read-only `dpkg --audit`. **`Real read-only acceptance checks completed. No mutation was performed.`** |

### Real browser and sidecar (previously reported BLOCKED — now executed)

A real **Chromium 158.0.8127.0** binary was provisioned from the npm registry
(the Playwright CDN is unreachable) and injected through the project's own
`PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` hook. No project file was changed to
enable this.

| Check | Result | Evidence |
|---|---|---|
| `npm run test:browser` | PASS | **22/22 passed** (55.0 s, confirmed stable on a repeat run at 1.1 m) in real Chromium against the real React app. Includes popup lifecycle, titlebar drag clamping, keyboard Escape semantics, honest backend refusals, async/race state handling, three keyboard/accessibility regressions (window focus entry + Tab containment + focus return, Local AI tablist roving focus, launcher grid arrow navigation), and an **all-screens inventory** that opens every launcher popup and asserts one named, focused, closable dialog. The shared fixture fails the run on any uncaught exception, console error, or genuine failed request |
| `test_live_ui.py` (production) | PASS | **5/5 passed** (11.7 s) against an unmocked sidecar — real authenticated API, **live PTY output and cleanup**, conversation branch preserving the original |
| `test_live_ui.py --dev` | PASS | **5/5 passed** (17.0 s) through the authenticated Vite proxy |
| `test_live_ui.py --package` | PASS | **5/5 passed** (15.8 s) against a **built `.deb`, extracted, with `dist/index.html` asserted byte-identical** to the source build |

### Packaging

| Check | Result | Evidence |
|---|---|---|
| `npm run package:deb` | PASS | `dist/deb/linux-vortex-terminal_0.3.0_all.deb`, 961,016 B, **219 payload entries**; `/usr/bin/vortex`, `backend/vortex_backend.py`, and `usr/share/vortex/dist/index.html` (737,939 B) present; `Depends: python3 (>= 3.10)`; a `.sha256` sidecar is emitted |
| Real install transactions | PASS | `test_apt_repo.DpkgRootTests` executed genuine `dpkg --root` **install**, **upgrade-repair**, and **remove** transactions here; `dpkg`, `apt`, `apt-get`, `curl`, and the `_apt` sandbox user are present, `euid` 1001 (unprivileged) |
| Artifact reproducibility | **FIXED** | `packaging/deb/build.sh` now defaults `SOURCE_DATE_EPOCH` to the commit time (caller value still wins). Two builds with **every input file touched in between** — simulating a fresh checkout — produced the identical digest `682f6a7c…`, so a published digest is now actually checkable |

### Commit-matched CI (external, queried)

| Check | Result | Evidence |
|---|---|---|
| CI at `a599815` | PASS | Run `51335660847` (`React UI integration` #63): both jobs `success`. `browser` job — typecheck, build, `test:browser`, `test_live_ui.py`, `--dev` all `success`. `release-acceptance` job — step **“All eleven release gates, no skipped checks”** `success`, plus remote-desktop evidence upload |
| Historical cross-check | PASS | Run `35510507043` at `b135b0c` re-queried via API: `conclusion: success`, `headSha` matches the claim in `CI.md` |

## Prerequisite boundary (verified, not assumed)

Each blocked gate was traced to a specific unreachable host with a direct probe.
All three return no connection (`000`); `registry.npmjs.org` and `pypi.org`
return `200`, which is why browser, Python, and packaging work are possible here.

| Gate | Missing prerequisite | Probe result |
|---|---|---|
| Native Electron / IPC / PTY | Electron binary | `github.com/.../releases/download/...` **302 →** `objects.githubusercontent.com` → unreachable (`000`). `node node_modules/electron/install.js` fails with `TypeError: fetch failed`. No Electron binary is published on npm (size limits), and no X server or Xvfb exists (`@cypress/xvfb` ships no binary) |
| Real GGUF inference | Model weights | `huggingface.co` → `000`. A synthetic-weights GGUF was deliberately **not** fabricated: that would prove transport while masquerading as model acceptance |
| Authorized remote desktop | Mesa `libGL` / `libdbus`, or X11 stack | `deb.debian.org` → `000` (apt cannot install `libgl1`, `libdbus-1-3`, `xvfb`, `x11vnc`, `xterm`) |

**Blocked gates fail honestly, they do not skip.** Verified exit codes:

- `node tests/native_acceptance.cjs` → **1**, with an actionable message naming
  `scripts/ensure-electron.js --required` / `ELECTRON_OVERRIDE_DIST_PATH`.
- `python3 tests/real_provider_acceptance.py` → **1** (`VORTEX_REAL_MODEL` absent).
  Consistent with “missing dependencies FAIL”, though a `KeyError` traceback is
  a rough edge worth replacing with a named prerequisite message.
- `python3 tests/remote_desktop_acceptance.py` → **3** (documented BLOCKED), with
  `BLOCKED: no RFB banner on 127.0.0.1:5900 within 25s`.

### Finding: the headless Qt shim path is unexercised and fails here

`tests/fixtures/headless_qt_shims` exists so the RFB gate can run on containers
without Mesa. Its README states it lets the suite “still exercise a genuine RFB
server”. On this host that path does not work: with PyQt5 5.15.19 (Qt 5.15.19)
and the compiled shims, even a bare `QApplication([])` **segfaults**
(`PROBE_EXIT=139`) under both `offscreen` and `vnc` platforms.

This is not a defect in the shims' design intent — they deliberately `abort()`
if any GL entry point is called, and the crash is not that abort — and it is
**not an application bug**. It is a scaffold path that CI never exercises
because CI always installs real Mesa and D-Bus. Two consequences:

1. The gate still degrades correctly: it reports **BLOCKED (exit 3)**, never a
   pass. No false green.
2. ~~Diagnostic quality is poor~~ — **fixed in this pass.** The gate now reports
   `The target process died from SIGSEGV (exit status -11)` plus the actionable
   “install Mesa (libgl1) and D-Bus (libdbus-1-3), or use --target x11vnc” hint,
   instead of an unexplained empty log. Faking GL success was rejected: it would
   destroy the shim's documented “a GL code path can never be silently faked”
   guarantee, so the scaffold keeps failing loudly and now explains itself.

## Changes made in this re-audit

| Change | Why | Verified by |
|---|---|---|
| `package.json`: `vite` `7.3.2` → `7.3.8` (+ compatible lockfile updates to `esbuild` 0.28.2, `electron` 44.13.3, `undici` 7.30.5, `source-map-js` 1.3.0, `semver` 6.3.2) | Clears a **critical** advisory set, including Vite's cross-origin script execution via custom middleware, `server.fs.allow` bypass on non-Windows paths, and **network-exposed dev-server RCE** — relevant because this project intentionally binds dev/preview servers to `0.0.0.0` | `npm audit` → **0 vulnerabilities**; then full re-run: lint 0, build 0, browser suites, live modes, `npm test`, `final_gates` |
| `src/components/WindowManager.tsx`: dialog semantics moved onto the real window surface; `tabIndex={-1}` + focus-on-open; focus returned to the invoking control on close; Tab/Shift+Tab contained within the focused window; restore tray labelled | Windows previously had no focus management at all: opening one left focus on the trigger behind the overlay, and closing it dropped focus to `<body>` | 3 new browser tests plus a containment assertion |
| `src/components/popups/LocalAi.tsx`: real tab pattern — `aria-controls`, `aria-labelledby`, roving `tabIndex`, Arrow/Home/End, `role="tabpanel"` | The tablist was two independent tab stops with no panel association and no arrow keys | New browser test asserts selection, roving tabindex, and panel labelling |
| `src/components/popups/Launcher.tsx`: roving `tabIndex`, Arrow/Home/End across the responsive grid, visible focus ring, labelled `group` | 24 tiles were 24 separate tab stops; arrow keys did nothing | New browser test asserts one tab stop and arrow navigation |
| `tests/browser/integration.spec.ts`: fixture now fails on uncaught exceptions, **console errors**, and genuine **failed requests**; 3 keyboard/a11y tests plus an all-screens inventory added | The old fixture only caught `pageerror`, so silent console errors passed, and no test proved every popup opens correctly | 22 tests pass with the stricter fixture, stable across repeat runs |
| `src/components/popups/common.tsx`: shared buttons gained a `focus-visible` ring; `ErrorLine` is now `role="alert"` | Focus was invisible on keyboard navigation for most controls, and error text was not announced | Same browser suite; visual-only change otherwise |
| `tests/real_provider_acceptance.py`: named prerequisite message instead of `KeyError` | A missing `VORTEX_REAL_MODEL` produced a raw traceback | `BLOCKED BY PREREQUISITE: …` with exit **1** |
| `tests/remote_desktop_acceptance.py`: report target signal/exit status and the remedial hint | An empty log made “Qt crashed” indistinguishable from “target never listened” | Now reports `died from SIGSEGV (exit status -11)` + Mesa/D-Bus hint, still exit **3** |
| `packaging/deb/build.sh`: `SOURCE_DATE_EPOCH` defaults to the commit time | Two builds of identical sources produced different digests, so a recorded digest could not be checked | Two builds with **every input file touched** between them now hash identically |
| `cli/vortex.py`: opaque run flags (`--digest`, `--approval-token`, `--preflight-digest`) are bound inline before parsing | **Real bug found by CI, not by local runs.** A plan approval token is `secrets.token_urlsafe`, so a measurable share begin with `-` (**3,136 of 200,000 = 1.57%**). Passed as a separate argv element, argparse read that dash as another option and aborted a *correct* operator command with `argument --approval-token: expected one argument`. The old test therefore failed roughly once in 64 runs | Deterministic regression test pins a dashed token; `tests/test_vortex.py` passes, and a dashed token is now parsed then evaluated on its merits instead of being rejected by the parser |
| `docs/PHASED_ACCEPTANCE_PLAN.md`, `docs/CI.md` | Record verified evidence and correct earlier claims | — |

Two existing browser tests asserted the *old* DOM shape (`dialog > div` was the window
box). Because the dialog element is now the window surface, they were updated to use
`dialog.boundingBox()`. No assertion was weakened: the same geometry and clamping
properties are still checked, and no gate threshold was altered to obtain a pass.

### Corrections carried forward from the earlier (Windows-workspace) draft

1. **“npm is not on PATH / Python cannot launch”** described that workspace, not
   the project. Both toolchains run on Linux and the gate set passes.
2. **“GitHub CI not independently verified”** is resolved: `a599815` has a green
   `11/11` release-acceptance job.
3. **“Fixes made during this audit”** — the two changes in the earlier draft are
   **absent from the tree**. `scripts/start.js` uses `path.join` (no
   `path.posix`); `tests/test_ensure_electron.js` uses real `fs.chmodSync` mode
   bits. They were never committed and remain **optional, non-blocking**
   Windows-only test-infrastructure items: this package is Linux-native and CI
   runs Linux.
4. **Stale test counts.** `STATUS.md`/`README.md` quote “644 Python tests” from
   the 2026-09-20 record at `b135b0c`. This commit runs **970**. Re-measure
   against the candidate SHA; never carry a count across commits.
5. **Dangling reference removed.** The earlier draft linked
   `UI_PRODUCT_AND_INTEGRATION_PLAN.md`, which does not exist in this repository.
   The verified UI facts are inlined in Phase 2.

## Phased plan and hard gates

Run phases in order on a clean checkout of the exact commit. A failure returns to
the owning phase; never advance by waiving a real check.

### Phase 0 — Reproducible baseline — **PASS**

`npm ci`; Python version check; `npm run lint`; `npm run typecheck`; `npm test`;
clean tree apart from intended changes; record exit codes, test count, **skip
list**, and dependency-audit state. All satisfied above, including the previously
outstanding audit triage (now 0 findings).

### Phase 1 — Core behaviour, security, persistence — **PASS**

`npm test` green with the skip list enumerated, plus
`VORTEX_REAL_ACCEPTANCE=1 ./tests/linux_acceptance.sh` on isolated data
(read-only; it refuses to run without the opt-in variable and allocates its own
temporary data directory). Real host probes, policy refusals, and database
integrity confirmed. No test-only adapter counted as real host evidence.

### Phase 2 — UI system and interaction quality — **PASS locally**

**Current stack (verified):** React 19.2.6, Tailwind CSS 4.1.17,
`lucide-react` 1.45.0, `clsx`, `tailwind-merge`, Vite 7.3.8,
`vite-plugin-singlefile`.

**Existing foundations (verified):** `src/components/popups/common.tsx` already
provides the shared primitive layer (`PrimaryButton`, `GhostButton`,
`DangerButton`, `inputCls`, `Section`, `StateBadge`, `ErrorLine`, `EmptyLine`);
`WindowManager.tsx` is the single popup authority (z-order, drag,
minimize/maximize/close, restore tray, `FocusRequest`, Esc-to-close, lazy mount).

**Accessibility work completed in this pass (verified in Chromium).**

- **Window focus lifecycle.** Dialogs now take focus when they open, return it to
  the invoking control when they close, and keep Tab/Shift+Tab inside the focused
  window while remaining non-modal (focus is never trapped globally).
- **Real tab pattern.** The Local AI tablist is a single tab stop with roving
  `tabIndex`, Arrow/Home/End activation, `aria-controls`, and a labelled
  `role="tabpanel"`.
- **Launcher grid.** 24 tiles are now one tab stop driven by arrow keys (columns
  read from the rendered grid, so it follows the responsive 3/5-column layout),
  with a visible focus ring.
- **Stricter test fixture.** The browser suite fails on uncaught exceptions,
  `console.error`, and genuine failed requests — not only on `pageerror`.

Counts after the change (`src/`): 45 `aria-label`, 5 `role="status"`,
3 `role="group"`, plus `role="dialog"`, `role="tablist"`, `role="tab"`,
`role="tabpanel"`, `role="alert"`, `aria-modal`, `aria-selected`,
`aria-pressed`, `aria-controls`, and `aria-labelledby` where each is required.

**Human review completed in this pass (measured, not asserted).**

- **Screenshots at three viewports** — 1440×900, 834×1112 and 390×844, workspace
  and launcher, rendered in real Chromium and reviewed as images. Two genuine
  narrow-window defects surfaced, both now fixed: header navigation clipped its
  last tabs (labels also wrapped onto two lines, changing the header height), and
  the command bar pushed `Run` off-screen at 390 px. The header rows and the
  action cluster now scroll horizontally (`overflow-x-auto no-scrollbar min-w-0
  whitespace-nowrap`) and the command bar wraps (`flex-wrap gap-2`). After the
  fix: **no horizontal document overflow at any of the three widths**, `Run`
  visible at 390 px, every navigation tab and the `Dependencies` button reachable
  by scrolling, labels on one line, and desktop/tablet geometry unchanged.
- **Dropdown semantics.** All 10 dropdowns in `src/` are native `<select>`, so no
  custom menu/listbox semantics are missing. Three had no accessible name
  (Report Gen engagement, AI Providers Gemini key slot, Memory kind) and now do.
  The popup-inventory test asserts every visible `<select>` in all 15 popups has
  an accessible name; the assertion was **mutation-checked** — deleting one label
  fails the test (`Memory dropdown #1 must have an accessible name`).
- **Contrast.** A WCAG relative-luminance audit run against the rendered DOM on
  17 screens (terminal + 16 popups) found **0 failing text nodes**. Tokens:
  `--theme-primary` 14.65:1, `--theme-dim` **5.32:1** on `--theme-bg` (AA pass,
  so no token change was warranted), stone-300 13.3:1, stone-400 7.9:1. The only
  sub-threshold nodes are four **disabled** buttons (`opacity:.4`, black on the
  primary green, 2.76:1), which WCAG 1.4.3 exempts as inactive controls; enabled,
  the same text renders at ~15:1. `--theme-border` composites to 1.85:1 but is
  decorative — every control it outlines also carries a text label, so 1.4.11
  (non-text contrast) does not fail.
- **Regression cover added** (2 tests, 22 → 24): *narrow viewports keep every
  header target and the primary action reachable* and *short viewports still
  reach every launcher entry by scrolling its body*.

**Integration direction:** keep the existing primitives as the base layer and
evaluate official [Radix Primitives](https://www.radix-ui.com/primitives)
incrementally for managed focus, keyboard behaviour, and ARIA —
[component docs](https://www.radix-ui.com/primitives/docs/components). Keep
Vortex styling in Tailwind. No community registries or unreviewed component
bundles. Review license, version, bundle cost, keyboard behaviour, and desktop
compatibility first: production ships a single inlined ~741 KB `index.html`, so
bundle cost is a real budget. Background:
[official shadcn/ui documentation](https://ui.shadcn.com/docs/official).

**Radix decision (recorded).** Evaluated and **not adopted in this pass.** The
interactions that actually needed managed focus and ARIA semantics — the window
focus lifecycle and the tab pattern — were implemented natively in roughly 100
lines with **zero bundle cost** and no new supply-chain surface, which is
verifiable today. Radix becomes the right choice when the product needs what is
genuinely expensive to build correctly: popovers and menus with collision-aware
positioning, nested submenus, typeahead, and `aria-activedescendant` listboxes.
Adopting it now would add dependencies for behaviour already covered, against a
production bundle that is a single inlined ~741 KB `index.html`.

**Gate:** UI regression suite plus real Chromium at desktop/tablet/mobile
viewports; keyboard and accessibility audit; screenshots/review of the real UI;
bundle budget check; mocked API states only for edge cases, with the happy path
and refusal/error paths on real sidecar HTTP. **22/22 real-browser tests pass,
including the keyboard regressions and the all-screens inventory; the remaining
items are the human-review passes listed above.**

### Phase 3 — Production frontend/backend integration — **PASS**

The built bundle is verified as the one served by the sidecar, the Vite proxy,
and the extracted Debian package (byte-identical `dist/index.html` assertion).
Authenticated same-origin requests, capability discovery, real API errors, and
state refresh all exercised in Chromium. Gate commands:

```bash
npm run build
python3 scripts/test_live_ui.py            # production sidecar
python3 scripts/test_live_ui.py --dev      # authenticated Vite proxy
python3 scripts/test_live_ui.py --package  # extracted Debian package
```

All three pass (5/5 each). Web-mode isolation and CSP remain covered by
`final_gates` gate 8 (`unauth_rejected: True`, `traversal_blocked: 6/6`).

### Phase 4 — Native desktop and lifecycle — **PASS (CI at `6fb8762`); BLOCKED in this sandbox**

Requires a real Electron binary and a display. Neither is obtainable in this
sandbox (see prerequisite boundary). The web-side PTY half **is** proven locally:
`test_live_ui.py` asserts live PTY output, independent PTYs per shell window, and
cleanup on popup close. The Electron/IPC/preload half is green in CI under Xvfb
at this SHA. Re-run `node tests/native_acceptance.cjs` on a provisioned host.

### Phase 5 — Real model and remote desktop — **PASS (CI at `6fb8762`); BLOCKED in this sandbox**

Real weights (Hugging Face) and a real graphical target (Mesa/X11) are
unreachable. Both gates are green in CI at this SHA with a pinned CPU GGUF engine,
a non-fixture model, and `x11vnc`/`xterm`/`xdotool`. No fake model response or
fake graphical server was substituted. Both fail here with honest non-zero exits
(1 and 3).

### Phase 6 — Package, upgrade, release decision — **PASS locally; CI decisive**

Fresh package built, payload and control inspected, real `dpkg --root`
install/upgrade/remove transactions executed, extracted package serving its
bundled UI. `scripts/release_gates.py` reports **11/11 (100%)** on CI at this
branch's commit `6fb8762` with retained remote-desktop evidence. Locally 8 of its 11 gates pass;
the 3 blocked ones are itemised above. Dependency risk is now zero per
`npm audit`, and the `.deb` digest is reproducible from a given commit, so a
recorded digest can be independently re-computed and compared.

## Required evidence packet per phase

Retain per check: exact command, commit SHA, environment/prerequisites, exit
code, duration, raw log, and artifact hashes. Label `PASS`, `FAIL`, or
`BLOCKED BY PREREQUISITE`. Track each bug with reproduction, owning layer, fix,
regression, real retest, and unresolved risk. A UI state that never reached the
real backend must be labelled local/UI-only.

## Next executable steps

Completed in this pass (previously listed here):

- Window focus lifecycle, tab-pattern semantics, and launcher arrow navigation,
  with the browser fixture extended to `console.error` and failed requests.
- Named prerequisite diagnostics for the model and remote-desktop gates.
- `SOURCE_DATE_EPOCH` defaults, making release `.deb`s byte-reproducible.

Still open, in priority order:

1. ~~**Human accessibility review (Phase 2).**~~ **Done in this pass** — see
   Phase 2: three-viewport screenshots, dropdown accessible names, rendered-DOM
   contrast audit, and the two narrow-window defects they exposed, each fixed and
   pinned by a browser test. What remains genuinely human is a screen-reader pass
   with NVDA/Orca (no screen reader is installable here), which is a judgement
   call on announcement order rather than something an assertion can settle.
2. **Run the three blocked gates on a provisioned host** — Electron/IPC/PTY,
   real GGUF inference, and authorized remote desktop. They are green on CI at
   this SHA; a local run needs a host that can reach the Electron binary, model
   weights, and Mesa/X11 packages.
3. **Record CI evidence with the candidate SHA** — confirm the run
   `51335660847` remote-desktop artifact stays attached so Phase 5 evidence is
   inspectable rather than inferred from a green step.
4. **Keep the Windows-only test-infra items optional.** They are unrelated to the
   green Linux result and must not be added as release gates.
