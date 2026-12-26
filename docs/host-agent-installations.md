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
default, for example `/ziwei-doushu-agent/`. Without either declaration, only a
version 1 `runtime-manifest.json` with the exact `packageType`
`agent-with-website-source` opts in. A web directory alone does not opt in.
Website templates must support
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
When the Host has published another container for the instance for two minutes, the
unfinished installation becomes failed with `INSTALL_RUNTIME_REPLACED`; its Agent and
path can then be installed again under a new ID. A missing or unreadable binding is not
evidence of a replacement, and the installation keeps waiting.
Changed input for an existing ID or a conflicting path gives 409.
Responses use `{ok:true,result:...}`; state is installing, installed or failed.
An expected URL is not a verified `websiteUrl`.

The scheduler uses the same native instance Chat ledger as Chat2 and a narrow,
internal Agent lease, not a browser ticket. Operation lookup uses a stable key
per installation. Ambiguous run submission is not automatically repeated.
For an instruction-only package (only `install.md`, no website), a known
successful terminal result for the exact installation thread and run completes
setup. Assistant text, unknown outcomes and unrelated runs do not count.
For a website job the scheduler compares the public page with the pre-install
baseline. It requires a nonempty final HTML response and a source
for that assigned prefix: either the managed proxy block for that workspace and
Agent, or a static index whose bytes match the response. There is no public
proof file. Unchanged content or an unrecognized route is not registered.
Script jobs also require
the scoped lifecycle receipt: the install script and any subsequent start script
must both succeed.

### Website origins and aliases

Browser asset, fetch and redirect URLs stay on the current website hostname.
CORS, when required for an actual cross-origin integration, belongs at Edge.
Keep application CSRF protection: compare the unchanged browser Origin with
the current request's target origin, not a hostname baked into the installation.
Only use proxy target metadata on a request authenticated by the application's
trusted proxy mechanism. Do not allow sibling domains to submit cross-origin writes.

Edge owns website alias resolution and overwrites incoming forwarding headers.
For HTTPS Host websites on `dola.site`, Edge overwrites
`X-Unitag-Website-Host` with the incoming website hostname and forwards along
the existing `/instances/{instanceIdentify}/web/...` route. Its upstream Host
and TLS server name stay unchanged. Host Gateway validates the hostname syntax,
sets the private Nginx request Host and removes the internal header. The header
is routing metadata, not authorization. No Edge IP list is required.
The generated Nginx mount uses that Host as the application-facing forwarded
host and never copies an incoming X-Forwarded-Host. The upstream app's private
Host and the scoped cookie policy remain unchanged. Chat and control do not
use the new website authority policy.

**Rollout TODO:** Evaluate connection-level Edge peer authentication separately
if required. Do not interpret the website authority header as peer authentication.

### What the installation Agent receives

For a long deterministic final command, the OpenClaw runtime supplies a local
launcher prefix. Append the documented command and its arguments after `--`
in the registered workspace. The entry point can be Shell, Node, Python or
another executable; there is no required filename. Keep any post-hook health,
configuration and mounting steps within that command. Never pass credentials
on its command line. This is not a browser method or a privileged Host shell.

The launcher returns `running` once the supervisor has taken ownership as the
container user. Report that the installation is in progress and end the chat
turn; do not ask the model to poll. The same installation, Agent and attempt
cannot submit a different command or start the original twice. The Chat2
thread retains the dispatch and tool history; it is not a live pip log.
The Host waits for the outer command as well as the existing verification
gates. A completed chat turn, a detached PID or a successful inner hook alone
does not deliver a URL. A lost supervisor is not automatically relaunched.

For an existing OpenClaw Agent, the explicit local reinstall path is
`reinstall-agent --template-name NAME --agent-name AGENT --template-zip-sha256 SHA256`.
It uses the Host-staged `NAME.zip` (or an explicit `--template-zip-url`) and
verifies the digest before planning changes. Explicit reinstall replaces
same-path template files, including locally edited workspace Skills, without
matching them against old ZIPs or saved fingerprints. Legacy
`--previous-template-zip` options are accepted but ignored. Files absent
from the new ZIP and protected user/runtime paths are not removed or replaced.
Ordinary refresh retains its existing conflict and Skill policies.

If Agent workspaces overlap, reinstall fills a fresh, exclusive workspace
and only changes the named Agent's workspace binding. It does not copy files
from the shared directory, change another Agent's binding, or delete native
sessions. With Host handoff enabled, the command returns only the named
Agent for installation and does not execute a local hook.
When a configured Agent has no explicit workspace, reinstall reads the
native OpenClaw roster to resolve its effective path before checking overlap.
An incomplete or inconsistent roster aborts the operation.
The existing delete command is restricted to the original canonical
attachment layout; it does not automatically delete relocated workspaces.

### Host website probe

Keep the shared Manager's `PrivateNetwork=yes`. Install the two systemd units
under `tools/host-website-probe/` on each Host that runs website installations,
reload systemd and enable/start `unitag-chat-website-probe.socket`. The socket
uses the standard shared Manager UID 1000; adapt its owner if the Host uses a
different Manager UID. Deploy a Manager release containing the probe script
before probing or resuming website orders.

The Host worker starts at the canonical instance website and permits up to
three HTTP 301/302/303/307/308 hops, on the same HTTPS origin and within that
site's assigned path. Each hop is a fresh anonymous GET to a public address.
Loops, out-of-scope targets and ambiguous paths are rejected. The order always
returns the original entry URL, not the final page (for example, a login page).
Static delivery needs a changed page matching
the local index. A scripted managed proxy may serve identical HTML on reinstall
only when the workspace, Agent, prefix, current installation's mount receipt and
generated route all match. A successful public GET by itself is not delivery.

On an explicit reinstall, the container compares the verified ZIP digest with
the previous managed mount. After install/start succeed it checks the assigned
workspace, unique generated location, actual workspace-owned listener, proxy
authentication settings (including the current private token file), and active
Nginx configuration. It tests and reloads that configuration without rewriting
it. Only then does it refresh the mount receipt. No extra model turn, CLI flag
or platform API is needed. A repeated managed command checks an unresolved
mount without repeating successful scripts. The Host accepts automatic reuse
only for the website it already verified for the same instance, Agent binding,
native Agent, container generation, path and ZIP; it still probes the public URL.

The managed command may report `mountRecheck.state=confirmed` or
`unconfirmed`. For an unconfirmed result the existing explicit scoped mount
is still available. Old mounts without saved options require one explicit
mount with the updated helper; do not discover credentials by scanning an
Agent's files. The stored options contain a relative credential file reference
and a route digest, never the private token. The Host timeout distinguishes
`INSTALL_MOUNT_OPTIONS_UNKNOWN`, `INSTALL_MOUNT_SCOPE_MISMATCH`,
`INSTALL_MOUNT_RELEASE_MISMATCH`, `INSTALL_MOUNT_LISTENER_MISMATCH`,
`INSTALL_MOUNT_CONFIG_MISMATCH` and `INSTALL_MOUNT_INGRESS_UNAVAILABLE`.

For a scripted installation, a known failed Chat turn enters verification; it
does not override the managed hook receipt or rewrite the Chat Run. A matching
completed hook can pass verification, a repairable hook follows the normal
repair flow, and a failed hook fails setup. A cancelled or timed-out turn is not
eligible. A document-only installation without a website still requires a known
completed turn. OpenClaw failed Runs record a bounded diagnostic signal
(`terminalSignal`: `chat.error` or `agent.wait:error`), not upstream error text.

After the turn, a missing receipt or unverified website is rechecked on the
same installation for up to two minutes per verification stage. A receipt for
a still-running hook allows up to 35 minutes for install, start and cleanup.
The wait survives Manager restart; it does not resubmit a Chat Run. These
limits do not apply to the initial pre-install baseline probe.

The normal `add-agent` request is unchanged. The platform retry dispatcher must
explicitly opt in and provide the pinned digest; deploying the Manager alone
does not change the behavior of old retry requests.

For a managed OpenClaw attachment with a matching hook receipt that records the
current workspace identity,
`delete-agent --agent-name AGENT --installation-id ID` is a separate destructive
maintenance action. Stop the native Gateway and any processes still running in
the target workspace first; the CLI does not stop them.
It refuses the default Agent, overlapping workspaces and custom session stores.
A failed setup may have reserved a website prefix without ever mounting it:
if the supported Nginx configuration and the static public directory both show
that the prefix is free, the reservation can be retired without a mount receipt.
An existing route still requires that installation's mount receipt. Ambiguous
routes and static site content are never deleted by guessing. Deletion removes
the native registration, the dedicated workspace and native sessions. A running
Nginx is reloaded even if a previous attempt already changed the file on disk.
Native OpenClaw can move files to its Trash; this does not promise
secure erasure. A retry against the same installation resumes cleanup; a stale
installation ID cannot delete a replacement Agent. This command is not wired
to the order UI or the failure-record DELETE API. Other engines do not acquire
deletion support automatically.

Successful deletion archives the active template baseline outside the workspace,
so a later installation under the same Agent name cannot adopt it. On the next
Host website-list read or overlapping site request, the shared Manager checks
the completion receipt in the current instance mount and independently checks
the prefix. Only the matching instance, path, Agent binding and installation
ID can be retired from the active website list. If the trusted mount is unavailable,
the entry is retained until it can be verified. Installation history and the
original order snapshot remain historical, not a live list of websites.

The first turn reads the package's root `install.md`, when present. If it
documents a bundled installer using the managed hook, run that command next;
the individual scoped commands are fallbacks, not additional steps. On a
successful receipt, report the result and end the turn without extra probes,
reading login data, or writing memory. Keep the existing workspace and
completed work on repair. Diagnose
a concrete failing step; resume a failed hook only against its matching
attempt, never an unknown outcome. For older package instructions requesting
a nonce, do not fabricate one. The Host independently verifies delivery.

For packages that require an application LLM, follow the package's private
configuration instructions without changing the installer's chat default.
Older packages with no application-model setup use the platform fallback
(`official/deepseek-v4-flash`) with the application's supported private input.
Do not print credentials or make a paid smoke request. Successful installation
is not an attestation of a real model reply.

On OpenClaw Hosts the message includes the instance identify and the exact
container-side workspace obtained while checking the grant, **not** a Host mount
or a guarantee that the directory is writable. From that workspace the Agent runs
`python3 -IB /opt/unitag-agent-manager/current/scripts/installation_tools.py`
with the stage and scope arguments supplied in its install message. On older images
without the bundled checks, `scripts/installation_env.py` provides environment facts
if present. The inspect JSON shows effective UID, cwd/write access, Node/nginx paths,
the recognized nginx master config and observable TCP listener ports, and a
Chrome/Chromium executable from PATH, standard locations or Playwright caches.
It does not start a browser, reload nginx or read credentials. Null means
unobserved (or no match in the probed locations), not absent. Do not guess a
listening port from the image default. A fallback config is not an edit target.
The instructions limit edits to the bound app and assigned site, prohibit host
administration and global installs, and do not change underlying OS permissions.

For the single-service pilot, the Host handoff records the bound Agent workspace
and package prefix. When a package documents an `install.sh --local` mode that
preserves its access controls, append `--local-service` to the managed hook.
Only the install script receives the flag; a repair of the same attempt
remembers it. Do not change unrelated ingress routes or weaken application security.
After a completed matching hook, use the scoped `mount` command with a
one-segment prefix, the actual workspace-owned IPv4
loopback listener port. Select `--no-proxy-token` explicitly, or provide
`--token-header X-<name>-Proxy-Token --token-file relative/private-file`
when the backend checks a private hop credential. Never pass its value on argv.
For explicit legacy route migrations, the package may also provide
`--replace-route-sha256` for the exact existing redirect and proxy pair.
The mount helper requires the same assigned prefix, private proxy credential
and workspace-owned listener. It rejects divergent routes and atomically
replaces only those locations after testing the rendered configuration.
Repeat the scoped mount for a new installation ID even if its website already
answers. On helpers supporting `verify --managed-proxy`, this read-only check
fails unless the canonical route, workspace and mount receipt belong to the
current installation. Do not use this flag for a static website.
Only the assigned literal routes are generated. The helper
compares the inspect baseline, checks for collisions, tests a candidate before
atomic replacement, and restores the previous config if reload signaling fails.
Multi-upstream, WebSocket upgrades and general nginx directives are unsupported.
Checks and locks protect cooperating installers, not arbitrary programs running
as the same Unix user. Check the assigned website page and its referenced assets,
not application workflows. A login or an authenticated business API call is not
a delivery requirement. The original sites must remain unchanged.

| Stage | Observations and limits |
| --- | --- |
| `inspect` before changing anything | One bounded workspace scan lists entry points and likely source locations, not source lines or secret values. For a site, remember a fingerprint of the active persistent nginx config outside the literal assigned locations, plus the public root and up to three explicitly named neighbours. The first snapshot is reused for that instance/job/Agent/workspace in private temporary storage. `--existing-only` never creates a missing baseline on repair. |
| `check-change` before applying edits | Combine repeated `--syntax FILE` (shell/JS, parse only) with an optional full workspace-relative nginx `--candidate FILE`. Outside-scope structural differences fail. Unsupported layouts or an unavailable baseline cannot pass this comparison. This is not a deployment sandbox, an nginx syntax test, or proof that directives inside a permitted location are safe. |
| `verify` after startup | Report the scoped hook receipt and, for websites, anonymous page, up to six script/stylesheet references, and guard comparisons. Optional `--local-port N --health /path` and `--protected relative/path` use package-specific endpoints. No credentials, redirects, state changes or model calls. Third-party assets, login/cookie behaviour and application model output are not attested. |

Commands emit JSON. Exit 2 means invalid/unreadable inputs; exit 1 means an
observed failure (or a requested syntax/scope comparison could not pass).
Exit 0 is not installation success: inspect returns observations, and verify
may still contain `unknown`. Missing baselines and untested checks stay unknown.
The Host still independently checks the actual receipt and public website;
neither a local snapshot nor model output marks an installation complete.
If a browser client takes its prefix from HTML metadata, pass
`--client-base-meta NAME` to verify the named tag in the delivered HTML.
Neither this nor the page probe substitutes for testing a browser interaction.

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
- If the first run completed with a known outcome but left neither a hook receipt
  nor an execution lock, the Host can send one continuation in that thread. A
  second confirmed completion without starting the hook stops with
  `INSTALL_HOOK_NOT_STARTED`; an inaccessible or ambiguous state is not replayed.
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

### Measuring local installation trials

Use a newly created container and empty state volume for each paid trial. Only the
pinned image, read-only dependencies, original ZIP and harness may be shared.
Record outgoing inference attempts by caller (installation Agent vs application),
HTTP failures, usage coverage, prompt/cache/completion/total tokens and the
effective price schedule. Do not count SSE chunks, local budget refusals or tool
calls as additional model calls. Missing usage is unknown, not zero. Report model
cost estimates separately from settled charges; exclude any independent post-run
application test from the installation Agent's own count.
