# Host Agent installation integration (development)

This is an opt-in Manager implementation, not a production rollout. The shared
Host Manager config accepts `"hostInstallations": true` for local integration.
Do not enable it on a real Host until template handoff and delivery verification
are verified end to end. This switch starts the scheduler; it does not turn on
DockerManager handoff. DockerManager's separate `EnableHostInstallationHandoff`
default is false. For digest-pinned Host create/add commands it supplies both
the private CLI flag and invocation environment; an older CLI rejects the flag
before it can run legacy hooks. Prebuilt configure without a ZIP is unchanged.
In the ZIP root's `template.yaml`, `publicPath` names the expected website path,
for example `/ball-game/`. An explicit path takes precedence. A website template
may set `hasWebsite: true` instead and use its path-safe template `id` as the
default, for example `/ziwei-doushu-agent/`. Without either declaration, the
installation is not treated as website delivery. Website templates must support
mounting under the selected path, including assets and API requests. The
installation instruction tells the Agent to configure Nginx and validate the
mount without replacing unrelated routes; setting a path in YAML does not
rewrite Nginx or the template's application by itself.
The current broker supports installation work for the primary Agent only.
Additional Agents without their own install instructions are allowed. Packages
with independent child installation work are rejected before provisioning.

## Private Host API

These routes require a Linux root peer on the existing Manager Unix socket. They
are not container or browser APIs. The broker must derive the instance,
container generation and exact Agent binding from its trusted installation
command and placement; do not accept these values directly from the browser.

| Request | Input | Result |
| --- | --- | --- |
| POST `/v1/internal/agent-installations` | `instanceIdentify`, `installationId`, `agentBinding`, `packageSha256`, `generation`, `nativeAgentId`, `inputs`, optional `publicPath` | Persist the immutable installation and dispatch inputs. Return its current view without waiting for OpenClaw. |
| POST `/v1/internal/agent-installations/batch` | 1–100 pairs of `instanceIdentify` and `installationId` | Return views in input order, with null for missing pairs. |
| POST `/v1/internal/agent-installations/completion` | `instanceIdentify`, `installationId`, `generation`, `agentBinding`, `threadId`, `runId`, boolean `succeeded` | Accept trusted executor evidence only after the exact run has completed. Non-website success becomes installed; website success still requires public delivery verification. |
| GET `/v1/internal/instance-websites/{instance}` | Trusted instance path parameter | Registered, verified website rows only. |

Input file combinations are the canonical ordered list of `install.md` and/or
`install.sh`. A repeat of the same acceptance input is idempotent. A stale
generation cannot start new work. A root broker replay with identical persisted
inputs can still recover the original receipt after the generation changes.
Changed input for an existing ID or a conflicting path gives 409.
Responses use `{ok:true,result:...}`; state is installing, installed or failed.
An expected URL is not a verified `websiteUrl`.

The scheduler uses the same native instance Chat ledger as Chat2 and a narrow,
internal Agent lease, not a browser ticket. Operation lookup uses a stable key
per installation. Ambiguous run submission is not automatically repeated.
For an instruction-only package (only `install.md`, no website), a known
successful terminal result for the exact installation thread and run completes
setup. Assistant text, unknown outcomes and unrelated runs do not count.
For a website job the scheduler records the
canonical page digest before dispatch, then verifies a per-installation marker
and the delivered page digest over HTTPS. An unchanged page, a redirect or
unavailable evidence never registers a ready website. Script jobs also require
the scoped lifecycle receipt: the install script and any subsequent start script
must both succeed.

### Script repair in Chat2

A normal nonzero exit from a managed hook is a diagnostic, not an immediate
order failure. The CLI returns the failed hook, exit code, redacted output and
an integer `resume_after`. The Agent should explain the problem in the install
thread, inspect what actually changed, and repair the cause before continuing:

- Use the same `agent-install --if-needed --agent NAME --installation-id ID`
  command with `--resume-after N`. Only the current failed attempt can be consumed,
  under the Agent lock. If start failed, install is not rerun. If install failed,
  its script starts at the beginning: make completed steps idempotent or guard
  them with checkpoints. There is no generic shell line-level resume or rollback.
- If a safe fix needs credentials, permissions, destructive changes or an
  operator decision, explain why in Chat2 and use `--blocked-after N` instead.
  This records failure without executing either hook.
- If a turn ends before fixing a known recoverable hook error, the Host can
  dispatch a diagnostic turn in the same thread. The order and installation ID
  stay the same; the current `runId` can change. The new turn uses a stable
  operation key. It is not a second purchase or a fresh installation.
- If a diagnostic turn leaves the same failed attempt, or reproduces an error
  already sent for diagnosis (same hook, script digest, exit code and diagnostic
  tail), setup stops with `INSTALL_REPAIR_NO_PROGRESS`. Distinct errors may
  continue. Cancellation, timeout and unconfirmed execution do not cause blind
  replay. No repair can substitute for the verified website check.

The completion route is root-peer-only, like acceptance. It is not an Agent
tool or browser endpoint. A model saying it has finished is not executor
evidence. The Host must independently verify the installation outcome before
calling it. All four binding fields must match the persisted dispatch, the
current container generation must still be admitted, and the phase must be
`verifying`. Exact retries are idempotent and survive Manager restart; a
conflicting outcome cannot overwrite a terminal result. A successful executor
report cannot insert a website or bypass its public verification.

DockerManager exposes signed read-only broker routes below. Both require a
non-deleted managed instance. A missing installation returns 404; an unavailable
Manager or incompatible response returns 503, never a fabricated success or
empty website list. Stopped instances can still be queried.

| Method | DockerManager path | Result |
| --- | --- | --- |
| GET | `/dockerManager/api/internal/v1/instances/{instanceIdentify}/agentInstallations/{installationId}` | `{ok:true,result:<installation view>}` |
| GET | `/dockerManager/api/internal/v1/instances/{instanceIdentify}/websites` | `{ok:true,result:[<verified website>]}` |

Platform create and attach jobs persist the accepted ID in their existing stage
snapshot; each poll uses the signed read route and checks the instance, ID and
Agent binding. A verified website is copied to that order snapshot on success.
The public instance query reads the local projection, not the Host.

The authenticated `GET /api/frontend/agent/fromPurchaseOrder/{purchaseOrderIdentify}`
includes the optional `content.setup` snapshot. A missing setup or missing
thread is not evidence of completion. Open Chat2 with its normal instance ticket, get the
thread, subscribe and fetch history; do not call `runs.create` to resume.

Remaining acceptance gates include full provisioning-to-browser testing
and upgrade/rollback testing. Do not enable in production on the basis of
component tests.
