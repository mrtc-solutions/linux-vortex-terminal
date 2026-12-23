# Architecture decision record: one local execution authority

## Decision

Linux Vortex Terminal uses a Linux-only Electron renderer with a Python 3.11
local sidecar. Electron owns the desktop lifecycle and window; its renderer is
context isolated and receives only the typed preload API. The Python sidecar is
the only production component permitted to spawn a process.

The repository also ships a dependency-free `vortex` CLI that calls the same
core modules directly. The current HTTP handler uses Python's standard library
so a fresh Linux host has no runtime dependency download. A future FastAPI /
Pydantic handler must preserve the same route and authority boundary.

## Request flow

```text
renderer or CLI
  -> conversation + VTX task
  -> natural-language deterministic planner
  -> Agent Council discovery (advisory; missing = UNAVAILABLE)
  -> Guardian (independent risk/policy/scope; not LLM-controlled)
  -> actual host and tool probes
  -> typed CommandSpec / Engagement gate
  -> policy + cwd + executable identity + freshness validation
  -> exact approval token or policy auto low-risk
  -> Python ExecutionManager (shell=False, new session)
  -> bounded sanitized evidence + exit/signal
  -> objective evaluation / optional replan proposal
  -> SQLite operation + hash-chain audit + report + memory
```

SQLite WAL remains the local store. PostgreSQL/FastAPI are not required for
this release and were not introduced as unused infrastructure.

An optional model and local workers may propose structured candidates later. They
never get process access, scope authority, policy access, or a network transport
outside an explicit loopback/Unix-socket allowlist. The adapter registry applies
to AI-proposed operations. An operator using the real PTY or explicit
`vortex run -- ...` retains native Linux access, with the direct path visibly
attributed and still audited rather than falsely described as adapter-validated.

## Scope gate: two independent computations

The engagement requirement is computed twice from the same evidence and must
agree. `security.guardian.requires_engagement` runs during evaluation and
`vortex_backend.plan_requires_engagement` runs inside the execution authority.
Both derive the answer from the typed command specs — assessment adapters
(`security.*`), `linux.ssh.connection`, declared scope targets, and the
`outbound-read` network class require a live engagement. Neither consults the
planner's `kind` label, so a new or mislabelled plan kind cannot slip a network
command past the gate. A regression test asserts the two functions agree.

Local package and systemd mutations are deliberately excluded: they are
operator-administered host changes governed by the root requirement and the
fresh-preflight gate, not by third-party engagement scope.

If the scope module cannot be imported, Guardian blocks rather than continuing
without an exclusion check.

## Crash recovery

An operation advances only while the thread that owns it is alive; that thread
belongs to exactly one process — but the store is shared by the desktop sidecar
and every `vortex` CLI invocation, and several of them may execute at once.
Every operation is therefore stamped at start with the owner's process identity
(`authority`: pid plus the kernel start time from `/proc/<pid>/stat`, so a
recycled pid is never mistaken for the original owner). On startup the
execution authority calls `Store.reconcile_stale_operations()`, which closes a
row still marked `started`/`running` as `unknown_after_crash` only when its
owner is dead, a zombie, recycled, or unrecorded; rows owned by a live process
are left untouched, so a concurrent `vortex run` cannot declare the sidecar's
live operation crashed (or the reverse). The server then calls
`Workspace.reconcile_orphaned_tasks()` to move the waiting tasks to `PAUSED`
with a recorded recovery note. Sessions are handled by the pre-existing
`mark_stale_sessions()`, which only the session authority (the sidecar, or a
CLI that could not reach one) invokes. Nothing is ever promoted to a success
state on the basis of an unobserved outcome.

## Replan budget

Automatic follow-ups are started from the executor thread, so an in-memory
recursion counter cannot survive between iterations. The budget is persisted on
the task result (`result.replan_budget`) and carries both the iteration count
and the digests of plans this task has already run. A follow-up is refused when
the cap (2) is reached or when the proposed plan repeats a digest already
executed, and the stop reason is recorded as a `replan_stopped` task event.

## Data model

- `plans`: random 256-bit identity, expiry, exact command digest, approval token,
  working-directory scope, policy/source versions, and lifecycle metadata.
- `operations`: one claimed execution of a plan and its per-command observed
  timeline. Plan claim is transactional, so a second caller cannot double-run.
- `engagements`: operator-declared authorization reference, normalized targets,
  classes, and expiry.
- `audit_events`: append-only event payloads chained with SHA-256. The chain
  detects ordinary alteration; it does not protect a compromised account.
- `feedback`: redacted local corrections only. It cannot create capabilities or
  relax policy.
- `artifacts`: hashes, parser provenance, and redacted observations for supplied
  files or real adapter output; raw generated evidence is removed by default.

The database is SQLite WAL with a five-second busy timeout. The data root is
created as mode 0700 and the database is intended to be mode 0600. Runtime raw
evidence is not retained in this slice; stored stdout/stderr is sanitized,
bounded, and redacted.

## Process safety

One-shot commands are invoked with `subprocess.Popen(..., shell=False)`,
`start_new_session` and `close_fds=True`. The environment is rebuilt from a
small allowlist. The executor reads stdout and stderr concurrently, caps output,
sends TERM then KILL to the process group on timeout, and records `exit_code`,
`signal`, and `termination_reason` separately.

Priority 1 also adds `SessionManager`: Linux `pty.fork()` creates a controlling
terminal, a dedicated process group, a bounded in-memory event ring, input,
resize, cancellation escalation, and a reaper. Session output is sanitized and
redacted before transport; input is never persisted. The renderer now offers
session tabs, a two-pane split view, safe SGR rendering, and per-key input
forwarding. Session metadata is stored, but old `running` sessions become
`unknown_after_crash` when a new sidecar owns the store. The desktop uses
authenticated event polling over the sidecar API. Full cursor/erase emulation
and durable daemon attach remain follow-up work.

## Desktop security

Electron starts the sidecar bound to `127.0.0.1` with a random per-launch token.
The renderer has no Node integration and uses a frozen preload bridge that accepts
only `/api/` routes. The local preview intentionally has no token and serves the
renderer and API same-origin; it is development convenience, not a production
LAN deployment. The sidecar never binds a public interface in desktop mode.

## Local models

`backend/models/orchestrator.py` alone selects the eight orchestrated Ollama
models. Its output is advisory and never enters the execution pipeline as a
command. Every local Ollama inference, including the older advisory route, takes
one process-wide gate. See `LOCAL_AI_ORCHESTRATOR.md`.

## Asset graph (read-only derived view)

`Workspace.asset_graph()` builds a node/edge graph that is a *projection* of the
local store, never an authoritative model. Nodes come from engagements and
declared targets, observed findings, operations, the tools they invoked, tasks,
and PTY sessions. Edges are only the explicit relationships in those records
(`authorizes`, `reported_in`, `from_task`, `used`, `scoped_to`, `under`,
`runs_in`). It is served as `GET /api/assets/graph` and `vortex assets`, and
rendered in an "Assets" view. Because it is derived purely from what already
exists, it cannot invent an asset, a host, or a connection; an empty graph is an
honest empty graph. The intentional segregation from execution keeps this a
reporting surface, not a control path.

## Deliberate non-decisions

No cloud API, plugin execution, remote host management, automatic sudo, terminal
RC mutation, package auto-install, fake scan fixtures, or silent model fallback
is introduced. Each is an explicit future design requiring its own threat review.
