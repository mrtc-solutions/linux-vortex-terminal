# Security policy

## Authorized use

Linux Vortex Terminal is an operator-assistance tool for Linux hosts and
explicitly authorized cybersecurity work. It does not grant authorization.
Never target systems, networks, accounts, or artifacts without written or
otherwise verifiable permission and a declared scope.

The product blocks credential attacks, spraying/brute force, exploitation,
persistence, evasion, malware, phishing, denial of service, exfiltration, raw
disk writes, unrestricted scanning, firewall/routing/DNS mutation, and
unreviewed network installers. Reviewed package/runtime downloads require
explicit confirmation, fixed typed operations, integrity checks, and verification.
An engagement is not a substitute for legal authorization.

## Reporting a vulnerability

Please report vulnerabilities privately to the repository maintainers rather
than opening a public issue with exploit details. Include the affected version,
Linux distribution/architecture, reproducible steps, impact, and a minimal
redacted proof. Do not include passwords, tokens, private keys, live target data,
or unredacted terminal output.

Maintainers should acknowledge a report within 7 days, triage severity, keep the
reporter informed, prepare a signed release or mitigation, and publish a
coordinated advisory after users have a practical update. Emergency adapter
disablement and rollback are preferred over leaving an unsafe capability live.

## Privacy and data

The default mode is local, offline, and no-telemetry. Vortex writes under XDG
locations with owner-only permissions. It excludes secrets from its minimal
process environment and redacts common secret forms before storing output. Regex
redaction is best effort: operators should not put secrets in requests and
should use the future private-evidence controls for sensitive work.

No cloud model is contacted by default. Local Ollama inference is restricted to
a validated loopback HTTP endpoint, uses bounded responses and proxy-disabled
connections, and receives minimized/redacted advisory context. Model output
cannot create commands, approve a plan, or override Guardian.

## Privilege handoff

Root-required apt/systemd mutations never run over HTTP. The interactive CLI
authenticates on the real TTY with OS `sudo -v` (the password is never visible
to VORTEX), then executes only the already-typed argv as `sudo -n -- …`. The
operating system may cache that authentication for a short timestamp window
(commonly about 15 minutes). That cache is sudo's behaviour, not a VORTEX
credential store. Do not start VORTEX itself with `sudo`.

Non-loopback sidecar binds require a capability token of at least 32
characters. `make preview` and `npm run preview` bind `127.0.0.1` only.

## Execution isolation, prompt defense, and known limits

- **Typed host adapters:** Generic `linux.host.tool` execution is deprecated and
  hard-blocked. Host integrations route through typed flag-schema adapters in
  `backend/tools/host_adapters.py`.
- **Network isolation:** Scoped HTTP/HTTPS adapters run under Profile C
  (`unshare --user --map-root-user --net`, `setpriv` full capability drop, and
  a `0600` Unix-socket `ScopedEgressProxy` with IP-pinned TCP and CIDR/SSRF
  exclusions) and fail closed if the relay cannot start. Protocols that ignore
  `HTTP_PROXY` (e.g. `ping`, `dig`, `nmap`, `ssh`) remain honestly reported as
  Profile B `RESTRICTED_HOST_EXECUTION`.
- **Model & Agent containment:** All local/cloud advisory prompts pass through
  `backend/providers/keys.py:redact_secrets()`. Provider calls enforce HTTPS
  (or loopback HTTP) without credentials or redirects. Model outputs and
  evidence are screened by `backend/models/prompt_guard.py`, and approved Agent
  Mode steps verify `plan_digest` in constant time before execution.
- **Desktop IPC:** Electron restricts IPC (`vortex-request` and window
  controls) to the trusted `mainFrame` on the sidecar origin, strips loader/Python
  override env vars before spawning the sidecar, and blocks off-origin renderer
  requests via `webRequest.onBeforeRequest`.
- **Known limits:** `secrets.json` is stored as owner-only (`0o600`) plaintext
  on disk (OS keyring integration is future work), and the hash-chained SQLite
  audit log does not yet have an external tail-truncation anchor. On hosts with
  Ubuntu 24.04's default `kernel.apparmor_restrict_unprivileged_userns=1`,
  Profile A/C namespace isolation fails closed (`BLOCKED_ISOLATION_UNAVAILABLE`)
  rather than silently downgrading; install a narrow AppArmor `userns` profile
  for `unshare`/`bwrap` (or configure the sysctl in dedicated test/CI hosts) to
  enable kernel-isolated execution.
