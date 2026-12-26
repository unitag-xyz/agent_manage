# Chat2 on DeepSeek Harness (experimental, locally verified)

The Manager protocol supports a dedicated runtime and a shared Manager with
one private native relay per DSH container. Only the container launches the
DSH worker or reads its provider key. This branch does not provision production
DockerManager bindings, expose the native Web UI, or adopt an unrelated live
Web/CLI session. OpenClaw is still the
default. Only @deepseek-ai/dsh 0.2.2-rc.1 is matched; other installed versions
are reported unsupported, not silently tried with this event schema.

## Host provisioning with the existing CLI

On a trusted installed roster, AgentManager indexes one initial thread per agent
with no existing Chat2 threads. The sidebar and thread list return the same
`isMain: true` thread and current segment. Catalog reads do not send a message
or call the model. On first use, the worker opens the native session, resuming
the same segment if its creation was already flushed. Reconnects do not add
threads; agents with existing history and explicit `threads.create` are unchanged.

Each configured chat model uses its own `contextWindow` from the trusted shop catalog.
Gateway-wide catalog rows can supply a matching model's limit but cannot add selectable
models or redirect credentials. If the limit is missing, invalid or ambiguous, the native
worker uses 32,768 tokens for that model only. On worker startup, an installed legacy
profile without limits can resolve them without replacing the profile or chat history.
The context window is separate from the per-call output budget.
On the global gateway, `api.unitag.xyz` rows for the same shop are the shop's own rows;
requests and credentials still use the configured `api.dola.io` route.

`threads.models.list` and `models` show the catalog's published names. The instance side
reads them without a credential, caches them in memory and never writes them to the
profile. Models sharing a name also show their ID; an unavailable or conflicting name,
or an older instance relay, falls back to the ID.

`modelId` and the CLI's model references have the same form as on OpenClaw:
`provider/model`, with the provider key of the shop catalog. DSH, the stored profile and
gateway requests keep the catalog ID; only the adapter converts. The provider is read
together with the names and is not stored. Without one, for example with an older
instance relay or an unreachable catalog, the reference starts with `unipay-fun/`, the
provider OpenClaw uses in that case. `threads.models.update` also accepts that form and
the plain catalog ID. `--model` and `UNITAG_DSH_MODEL_ID` still take the catalog ID.

On a DSH Host the signed order command names are unchanged. DockerManager selects
the engine using the stored runtime template, stages the managed ZIP, and passes its
digest and operation ID to the read-only shared Manager release. The executable
checks the installed DSH package version. The image still supplies the native ZIP
converter and live bridge; a generic DSH npm installation alone is not a Host image.

| Command | DSH 0.2.2-rc.1 behavior |
| --- | --- |
| `create-instance`, `configure-instance` | Install the first Agent, or initialize an empty runtime's model policy. Use the instance model key on stdin, a configured model ID and the selected Dola environment/shop. The public website base URL is **not** a model endpoint. Replacing a previously configured model/key is not a hot update. |
| `add-agent`, `add-agents` | Install a separate preset/workspace. A batch names already verified staged templates; local callers may supply a digest per staged ZIP. Each addition is idempotent, not an all-or-nothing batch transaction. |
| `reinstall-agent` | Retry a failed attachment with a verified ZIP, or repair an existing Agent without discarding sessions and user files. A conflicting user and upstream edit fails before replacing managed files. |
| `refresh-agent` | Update an existing Agent from a staged verified template, not a missing Agent. No model catalog refresh, forced overwrite or service restart. |
| `update-model` | Fetch the shop catalog again and replace the instance's model list. See below. |
| `agents-list`, `check-server-status`, `current-model`, `models` | Read the live roster/bridge status or the configured instance model(s). No provider credentials in results. |

The generated private `/var/lib/unitag-dsh/chat2.json` is the configPath for a local
worker or its relay. It opts into the native installation manifest as the source of
Agent identities and persona text; manually registered static rosters stay static.
Sidebar/list refresh registers added presets on the live worker without interrupting
existing runs. This does not mint a ticket, expand a grant, or generate Host bindings.
OpenClaw hooks/plugins, channel management, gateway tokens, deletion by OpenClaw
installation ID and the OpenClaw segment CLI are not emulated.

`update-model` keeps the provider route, key and public URL. The current default stays
if the shop still publishes it; otherwise the default follows OpenClaw's preference
order. A thread whose chosen model was withdrawn uses the default. If the catalog is
unavailable or has no chat model on the shop's own route, the command fails and nothing
changes. `--dry-run` reports `added` and `removed` without writing. `applied` is:

| `applied` | Meaning |
| --- | --- |
| `now` | The chat worker restarted with the new list. The container and website kept running. |
| `when_idle` | A reply, native job or background command is running. The worker restarts after it ends; a background service must be stopped first. |
| `next_use` | No default chat relay is running. The next start or roster read uses the list. |
| `restart_required` | The relay was started by an older release, or its worker has exited. Restart the container to use the stored list. |

Requests made during the restart wait for the new worker. If it rejects the list, the
command fails and the previous list stays in service. A list rejected after `when_idle`
stays stored but unused; the worker logs a warning, and the next `update-model` tries
again and fails if it is still rejected. Fix the catalog and run the command again before
restarting the container, which reads the stored list. Repeating the original provisioning
command after the default was replaced is accepted and keeps the refreshed list.
As after any worker restart, task IDs end and earlier conversations are not offered to
cross-session history tools.
The shared Manager accepts a changed model list within a container generation only from
this release on; an older running Manager reports `RUNTIME_MISMATCH`.
`dola.models.refresh` remains unsupported on the DSH v1 API.

DSH reserves 65,536 tokens for compaction when an existing conversation changes model,
so switching it to a model with a smaller context window fails natively.

Do not substitute thread-scoped Chat2 operations for instance CLI operations:
`threads.models.update` is not `set-model` (changing every session's default);
`messages.list` is not an implementation of the old OpenClaw cursor/ref CLI.
`set-model`, `delete-agent`, `agent-install`,
`agents-start`, channel commands, `codex-*`, `current-gateway-token` and
`sessions-segments-*` return unsupported on this DSH local port. Direct
`activate-instance` can initialize model configuration like `configure-instance`;
the signed Host endpoint still does not accept the Fly-only activation command.
`instance-profile` is engine-independent and still requires its provisioned
profile socket; enabling DSH does not install one.

## Registration and lifecycle

### Installed Agent project tools

Installed roster sessions discover their packaged Skills in the deployment
prompt. `workspace_read {path,offset?}` reads template instructions, Skills,
references or project source in 4096-character pages (256 KiB/file).
`workspace_write {path,text,sha256}` writes only beneath `projects/`;
use the last read hash, or `absent` for exclusive creation.
`workspace_deliver {path}` streams a file under `projects/` (including images
and HTML, up to 64 MiB) to the native attachment store without applying the
256 KiB source-editing limit. No public URL is minted.
Paths are selected from the current session's trusted Agent workspace, not a
caller-supplied Agent ID. Hidden files, credential names, links and hardlinks
are refused. Ordinary manually registered runtimes do not gain these tools.

Installed Agents can use `runtime_info` for the instance website from trusted policy and
for image-provided Node/Playwright/Chromium. A bound Host tenant reports
`shellScope: "instance-user"` when its installed Agent can run Bash. No separate
Shell approval is needed: `exec` starts in the real Agent workspace using the instance user and
network, not a copied directory. A background service can be polled or stopped
using the same session's `process` tool. See [instance shell contract](dsh-host-parity.md#instance-shell-contract).
The offline preview tool is separate from executing browser code in Bash. `workspace_edit` checks the old
hash and a single exact match. `skills_list` discovers packaged, instance-shared
and platform Skills; use the existing management CLI `add-skill` for Agent or
instance scope. The two platform documents are read-only and do not overwrite
template Skills. Agent-scoped memory, native goal/todo, current-session status and
bounded current-session history are available without giving the model a global session ID.

With a configured Host proxy, `web_fetch` reads public textual HTTP(S) URLs. It is
not a search engine or a JavaScript renderer. The instance uses its Python 3
standard library for a proxy-only GET with TLS origin verification. Each of up
to three redirects is validated. One retry for transient connection failures or
HTTP 408/502/503/504 shares a 12-second deadline with the original request.
No retries for 403, 404, 429, Retry-After, TLS failures or interrupted bodies.
The tool returns at most 24,000 characters of text (HTML markup, scripts, styles
and navigation removed) from the first 512 KiB. Treat this as untrusted content.
Partial downloads set `truncated` and omit `sha256`. Errors report a safe code
such as `HTTP_403`, `NOT_TEXT` or `TLS_ERROR`, never an upstream error page.

`publish_html` publishes an immutable, single-file HTML page
or widget after one-time approval; a URL alone is not proof of delivery. Check
`verified` for a matching complete, direct HTTP content hash, not a preview.
A set-up job does not inherit these
ordinary-chat tools. Instance profile writes also require approval and the private
instance socket. With a separately provisioned offline Chromium service on
`/run/preview/preview.sock`, `browser_preview` returns a private desktop/mobile JPEG.
No JS, arbitrary URL, cross-instance shell or account credentials are passed to it.
For a recognized Dola shop, an authorized ordinary installed-Agent chat can call
`image_generate {prompt}` directly, without a second approval. Each call may incur
a charge and requests one PNG (`n: 1`) from `gpt-image-2` at the configured quality.
This does not enable the tool in setup runs or change other approvals. The shop catalog selects its
official OpenAI route or the same environment's platform image endpoint. A catalog
failure is not permission to try another provider; image submissions are not retried.
After an error, another attempt requires a new run. Only a single inline PNG
from the provider is accepted (64 MiB decoded maximum); provider-supplied URLs
are not followed. The original is saved as a file, not resized as a vision input.
The offline gate uses a loopback provider, not a paid production generation.
Run `python tests/dsh_browser_container_gate.py` against the two local candidate images.

Template library prerequisites declared by `bin` are checked against executables
already present in the image. Unknown checks, versions or required missing binaries
fail before registering the Agent; no package-provided shell command is run.
Multi-Agent ZIPs, background cron, channel accounts and unrestricted project builds
are not enabled by these changes.
Local verification used the original Web Studio 0.1.2 ZIP and a deterministic
SSE model over actual WSS: Skill read, project HTML write, attachment history.
It is not paid-model autonomous design acceptance.

### Experimental script installs (local only)

A Host CLI call with the matching handoff flag/environment, staged SHA-256 and
operation ID can stage a root `install.sh` without executing it during conversion.
The record is `awaitingHost`, not evidence of a working website. Invalid paths,
changed lifecycle files, undeclared retries and unsupported OpenClaw facilities
are not promoted to completed DSH installs. A guide-only ZIP may supply
`install.md` instead of a script. Refresh is not an implicit setup replay.

DockerManager stages the verified ZIP and hands one installation to the shared Manager.
The shared OpenClaw/DSH prompt carries the
instance, Agent, install ID, optional destination, model policy and repair
instructions; only the environment/tool directions differ. Only a Host-granted
run gets the following tools, targeting exactly one job (instance, container
generation, installation, Agent and ZIP digest). The script runs as the ordinary
instance user (UID/GID 1000) in the installed workspace, on the instance network.
The workspace is the starting directory, not a new isolation boundary. No Host
Docker socket, task runner, or task-specific socket is needed. Execution claims
and receipts persist under the instance state directory; the Host reads progress
over the existing generation-bound DSH relay. A lost acknowledgement is not authority
to run a hook again. The public Host installation ledger remains separate.
Compatibility is defined by the outcome, not identical model instructions:
the bound Agent follows the package guide, observable progress stays in its
installation thread, known failures can be repaired there, and only the Host
can register a verified public URL. A runtime may use different prompts,
tools, environment variables and internal steps to satisfy this contract.
Ordinary Host Chat2 can use instance Bash, including stdin pipes for opt-in
background jobs, but not a PTY. This does not grant shell access to an installation
session or automatically rerun `start.sh` on restart. Inside the scoped setup run:

- `setup_read {path,offset?}` reads bounded template text (4096 characters per
  page, up to 256 KiB per source); read root `install.md` before editing or
  running if present. Runtime-generated files are not source inputs.
- `setup_edit {path,sha256,before,replacement}` edits one exact source span
  as the package user, without following links. A guide-only package can create
  `install.sh` with hash `absent` and an empty `before`.
- `install_bound_template {}` executes the prepared hook, or acknowledges
  completed guide-only work without a site. A running result is not success.
- `setup_status {}` returns the attempt, known exit code and sanitized diagnostic,
  not raw logs or keys. After
  a known script failure the Host dispatches a repair turn in the same thread.
  Fix the cause, then use `install_bound_template {after:<failed attempt>}`
  in the same workspace. Hooks must preserve already completed work. A duplicate
  failure signature stops repair; unknown outcomes aren't replayed.

Observers can use the ordinary thread subscription for tool activity and message
snapshots. A successful script exit alone is insufficient: the source fingerprint
must match an independent HTTP read of the intended route before registering a
website. The local gate exercises this with a newly installed website and a
deterministic loopback model, not a browser login, paid LLM or marketplace order.

Run `python tests/dsh_setup_gate.py --deps-volume <server-extras-volume>` for the
positive gate; use `--guide-fixture` for a guide-only site, `--repair-fixture`
for an intentional failed hook and same-thread repair, or
`--broken-asset --expect verifying` to check that a missing
script prevents publication even when the hook exits successfully. For the
original Ziwei 0.1.3 ZIP, use `--archive <zip> --ziwei`. The hook runs without
`--local`: that flag disables the original application's login. The fixture
uses non-secret application settings and prefetches an offline npm cache.

Enable DockerManager's existing Host installation handoff and shared native relay.
For website installs the image must include `/var/lib/unitag-dsh/managed-sites/*.conf`
in its instance nginx server. The installer manages only the assigned prefix, tests
and reloads nginx, and rolls back its route if verification fails. The hook receives
the same prefix via `UNITAG_PUBLIC_PATH` and a loopback application port via `PORT`. Root-serving
applications receive prefix-stripped requests; client assets must still work
under the public prefix. For the unchanged Ziwei ZIP, a policy pinned to the
archive and asset hashes rebases known client URLs in the private extracted
copy. The package configures its own private nginx, never the shared root.
No blanket rewriting, CORS bypass or change to the template ZIP is involved.
The gate checks the public subpath, assets, API, same-origin login, scoped
cookie, rejected foreign Origin, and unchanged root and neighbouring route.
It does not prove that a real model can repair an arbitrary package. Fixture
login and model settings are not production credentials.

The production DockerManager still excludes DSH from its handoff. Before opening
orders it must provision the isolated job and its private socket and persistent
state, bind the actual site's ingress, and make the Host probe reach that ingress.
Do not enable handoff merely by removing the DSH guard.

Use the existing private Manager Unix socket and its normal private ticket flow.
Register an explicit local runtime in the Manager configuration:

    {"id":"demo-dsh","environmentId":"local","engine":"dsh",
     "configPath":"/private/dsh-demo/policy.json","executable":"/usr/local/bin/node"}

Run in an isolated Linux container, using Node 24, server extras, a dedicated
service-owned runtime directory (0700), and that user's regular config file
(0600). Keep this directory outside any tenant-writable tree. Dependencies are
a trusted operator-installed npm project, not an Agent workspace. Policy example:

    {"dependencies":"/opt/unitag-dsh-acceptance","key":"<private-provider-key>",
     "model":{"api":"openai-completions","baseUrl":"https://provider.example/v1",
              "id":"primary","vision":true,"alternatives":[{"id":"secondary",
              "reasoningEfforts":{"low":"low","high":"high"}}]},
     "agents":{"writer":{"name":"Writer","instructions":"Help write drafts."}}}

Use the actual endpoint's model IDs, image support and reasoning options; never
supply these settings or the key from the browser. These are dedicated Manager
sessions with service-owned native DSH history; this is not discovery of an
arbitrary running DSH UI. A single worker has one owner lock and is kept alive
across browser disconnects. Back up the private Manager state **and** the DSH
runtime directory. Do not move a runtime ID to a different data set.

## Implemented

- Stable Agent/Thread IDs, sidebar, create/rename, reset to a new session while
  keeping old segments readable, bounded history pages and individual messages.
- Native user turns, assistant streaming, provider-reported message usage,
  per-segment usage logs, last reported context pressure (not a fresh billing
  measurement), stable user-message/run association, operation/run lookup.
- Concurrent authorized subscribers use the same native run. A socket is not the
  owner of a run. Redelivery of the same client request uses the Manager ledger.
  Cancellation checks the exact active run in the native event loop. A terminal
  run cannot cancel the next one. There is no automatic uncertain-turn retry.
- Model and reasoning changes apply to one thread, without calling the Web
  controller that changes the deployment default. Null restores the configured
  default. Unsupported model/effort and busy changes are rejected.
- Configured vision routes accept inline images. Non-vision routes also accept
  files. Valid UTF-8 TXT/Markdown/CSV/JSON up to 64 KiB can enter the model
  context; a downloadable PDF or ZIP is not evidence that the model parsed it.
- Successful `image_generate`, `workspace_deliver` and `deliver_text_file` results
  retain their tool status and expose a separate assistant message containing
  `type: "resource"`, `purpose: "assistant_output"`, `mimeType`, `fileName`,
  `sizeBytes` and `resourceId`. Deduplicate `message.snapshot`, `messages.list`
  and `messages.get` by message ID in the same thread and segment. Use the
  returned cursors even when a page separates the result from its delivery.
  Read bytes with `resources.get` (128 KiB per WSS request, verify SHA-256).
  IDs resolve via the authorized message/block, never a caller-provided path
  or attachment ID. No attachment bytes are copied into the chat event.
- An instance platform lease can prepare an upload, PUT binary bytes and pass
  the receipt to `runs.create`. Discover `attachmentUploads` in capabilities:
  the shared platform limits are 64 MiB/file, 128 MiB/turn and 50 files. The
  gateway's normal request-size limit does not apply to that binary PUT.
  Relative paths are display metadata, not workspace destinations. A private
  (non-platform) lease cannot use this upload route. For image understanding,
  use the inline vision path: staged binary inputs are retained as files.
- Long history text has a short list preview and an exact `messages.get`
  reference. Tool call/result IDs and status are projected without copying raw
  tool arguments. Session usage and UTC-day time series use the native token
  samples of that thread, including its retained segments. Missing counts are
  not estimated. `commands.list` admits `/compact`; an exact `/compact` turn
  executes the native command and produces a durable command/result, not a
  text prompt asking the model to impersonate the command.
- Blocking native `ask_user_question` calls emit `question.updated` with
  `questionId,runId,questions,status,expiresAt`. List them after reconnect via
  `questions.list {runtimeId,threadId}`. Answer via `questions.answer
  {runtimeId,threadId,questionId,answers,clientRequestId}` (write operation).
  Provide one `{id,selected,custom?}` per question using offered option labels.
  Invalid choices, stale answers, cross-thread answers and implicit permission
  grants are refused. A local wait expires after two minutes. Typed permission
  decisions use approvals instead. The DSH native timed/continued question
  flow is distinct and is not advertised as supported here.
- Approval is an explicit native decision, not a prompt message or a global
  permission. When subscribed to a thread, watch `approval.updated` and on
  reconnect call `approvals.list {runtimeId,threadId}`. Each item has
  `approvalId,runId,toolName,status,expiresAt` (Unix milliseconds) and optional
  `toolCallId`. If the tool/action is not understood, do not approve.
  `approvals.resolve {runtimeId,threadId,approvalId,decision,clientRequestId}`
  uses normal Manager Operation lookup. Only `allowed-once` and `rejected`
  are valid decisions. The same request cannot authorize another action or
  another thread. Unanswered requests lapse after two minutes; a cancelled or
  ended turn withdraws them. The default minimal profile grants no shell tool.
- Background tasks: `tasks.list/get/cancel` use the DSH native job registry.
  Only jobs owned by a segment of the exact authorized thread are visible;
  DSH's otherwise-visible unowned jobs are excluded. Status filters precede
  pagination. `cancelRequested` acknowledges delivery, not settlement:
  observe `tasks.get` for final `cancelled`. IDs are valid for this worker
  lifetime only. Command labels, paths and stdout are not returned.

## Platform integration

Only deployment configuration may provide the engine, container generation and
installation roster. Example shared binding in the existing trusted directory:

    {"engine":"dsh","instanceIdentify":"demo","bindingId":"<64 lower-case hex>",
     "mountRoot":"/srv/instances/demo","entryBindings":[
       {"nativeAgentId":"writer","platformAgentIdentify":"installed-agent","installationId":"installation-42"}]}

The shared Manager resolves only `<relayDirectory>/<bindingId>/dsh.sock`; it
never reads native configuration from mountRoot. The container-side command is
`python -m agent_manage.adapters.dsh.relay --policy /private/dsh/policy.json
--instance demo --generation <bindingId> --socket /export/dsh.sock --peer-uid <uid>`.
Set the expected Linux peer UID for the actual relay hop. The Host-side
generation directory must be root-owned and not peer-writable; never expose
the socket to browsers, the public network or other instances. Probe and
connect match runtime and generation; incompatible versions and removed or changed
Agents fail closed. Publish a new generation on rebuild. The native
worker outlives a browser, and an idle private connection closes once the last
browser and active run are gone. Do not share the private policy, workspaces
or attachment directories across tenants. A dedicated container can use the
same binding with `platformSandbox` instead of the shared relay.

For managed Host instances the DockerManager publisher can instead write
`"installationSource":"installedRoster"` **in place of** `entryBindings`.
This mode requires the shared private relay. The Manager checks the exact native
entry and its template against the current container's installed roster and the
redeemed platform grant for this instance. A display name is not a binding.
The old static profile remains supported and is never silently upgraded.

The publisher listens on the generation-specific Host socket. On connection
it re-inspects the running container, label, state mount and read-only Manager
release and attaches a non-TTY Docker exec to that exact container ID.
`current/scripts/dsh_chat_link.py` runs as UID 1000 and shares one private
native relay within the container. This is separate from the image's
one-command/one-result management bridge. No new container mount, published
port, provider credential in a Host binding, or per-instance Manager is
required. The image must have the compatible DSH release and the Host-mounted
Manager must include the link script.

## Boundaries

| Behavior | Why it is not advertised |
| --- | --- |
| Production Edge + browser | A local test exercises the actual VPS ticket, Edge WSS, signed Host path, Docker binding and DSH worker. No production deployment or browser rendering is implied. |
| Other clients' externally created native runs | This profile owns its own sessions; separate Web/CLI sessions do not share that lifecycle. |
| Browser approval/question cards | Manager events, reconnect reads and scoped writes work. Chat2 needs to consume them; late replies to timed questions require native continued-question projection/resumption. |
| Other native commands, template refresh | Need explicit operator-granted plugins and a trusted implemented refresh target. Static template IDs are only for display. Do not infer permissions or native refresh from a slug. |
| Permanent thread deletion | The pinned session persistence/handle contract is append-only; the workspace controller exposes archive/unarchive. Archiving does not erase a transcript. Do not implement delete as archive. |
| Generated media and sharing | Recognized shop profiles support the image tool described above, not an audio/video generation provider. A verified original does not imply a thumbnail, generation usage, public share or universal document extraction. |
| Subscriptions and cost | No universal provider subscription counters or price receipt can be derived from session tokens. Wallet/billing and Codex login are outside this comparison. |
| Reconnect after native process death | Recover history/committed operation data, not a live model call. A lost response has unknown outcome and is not sent again. |
| Raw event replay | Re-read thread/run and history after subscribing. Live deltas are transient; full durable events are not replayed as live text. |

## Local acceptance

Run `tests/test_dsh_chat2.py` in the pinned acceptance container with
`DSH_TEST_DEPENDENCIES` pointing to the trusted npm installation and the Python
server extra installed. Tests use private authenticated WebSockets and the real
native DSH loop against a loopback SSE fixture, not a paid model. They cover
subscriber fanout, reconnect/lookup, replay, targeted cancellation, segment
retention, isolated model settings, image admission, resource integrity and a
cross-Agent denial. An operator-only fixture also requests real native approval
inside a turn: reconnect, cross-thread refusal, native allowed-once outcome and
replay rejection are asserted. The fixture also creates an owned native job and
an unowned one and checks list/filter/get/cancel without exposing the latter.
Other cases exercise native compact with no model call on empty history, large
UTF-8 preview/expansion, a real native tool producing a file, choice/answer
round-trip and a platform-authorized binary upload/readback.

Run the additional three-container gate on a local Docker installation:

    python tests/dsh_containers_gate.py --image unitag-local/dsh-host-acceptance:rc1-lock90405c --deps-volume dsh-chat2-review-deps-v1

It creates an internal network, two isolated native containers (no Host
Docker socket, no capabilities), per-container socket volumes, and a third
container for the shared Manager and scripted model endpoint. It exercises
the actual Manager platform WS and native model protocol, not an actual
platform issuer, paid inference, DockerManager publisher, Edge or browser.
Bindings, installation identities, tickets and permissions are fixtures. All
test-owned containers, volumes and the internal network are removed on exit.
