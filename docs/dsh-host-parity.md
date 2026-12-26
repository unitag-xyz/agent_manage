# DSH Host capability acceptance (local candidates, 2026-12-10)

Baseline: installed OpenClaw 2026.7.35 Host Trial versus installed DSH
0.2.2-rc.1. Compare what an ordinary purchased Agent can actually do, not
installed npm packages. This record does not describe a deployment.

| Capability | DSH candidate | Evidence or outstanding difference |
| --- | --- | --- |
| Instance/site and tools | Public website from trusted policy; tool-visible local inventory | An unknown URL stays unknown. No Host management address or provider key appears in the prompt. |
| Workspace and memory | Scoped project list/read/write/exact edit; Agent memory read, search and append | Listing is bounded, paginated and excludes links and sensitive filenames. Not a general filesystem. |
| Shell and processes | Bash in the bound instance, without a per-command approval; real Agent workspace and instance network | UID/GID 1000, not Host root. Files and services are shared according to the tenant user's actual permissions. Process handles are session-scoped. |
| Skills and provisioning | Template, common installed and two platform Skills, live discovery, add-skill CLI; non-destructive homepage | CLI and actual SDK request tested. Packaged prerequisites based on a binary can use preinstalled software. Arbitrary dependency installers, compound Agent ZIPs and meaningful scheduled hooks are not implemented. |
| Web | Public HTTP(S) text via the configured egress proxy only; validate each of at most three redirects | One deadline and byte budget across hops. Site verification does not follow redirects. No live internet probe, search engine or arbitrary-port fetch. |
| Browsers | Isolated static preview to JPEG, or headless Playwright via instance Bash for JS interaction | The ordinary Chat2 run reads the module and executable paths from runtime_info, loads a page from tenant Nginx and clicks a DOM button. No general persistent browser session was tested. |
| Delivery and profile | Versioned HTML with one-time approval; private profile read/write when bound | Profile Unix socket and public delivery verification checked with fixtures. Public URL returned by a local publish is not by itself proof of reachability. Dynamic site installation from a paid order is not covered. |
| Plans and sessions | Native goal/todo, current-session status/history, live installed Agent roster, optional explicitly approved cross-session history | Only ordinary conversations created and observed by the current instance worker are discoverable. References do not survive worker restart. Unknown, installation and revoked targets are not discoverable. No durable cross-Agent dispatch or scheduler. |
| Images | Approved Dola gpt-image-2 request; shop or same-environment route according to the official catalog | Protocol fixture covers approval and routing; no real charge. Unsupported response forms are not downloaded or retried. |
| Models and sidebar | New policies discover up to 511 additional chat models on the same shop endpoint and protocol (512 in total, as in OpenClaw Chat2). Refresh targets require signed platform installation data and a matching installed Agent. | Reprovisioning does not rewrite an existing catalog. Tool-only models and other providers are not implicitly chat models. |
| Remaining integrations | Privileged Host commands, durable cross-Agent and scheduled work, channel accounts, catalog hot reload, multi-Agent ZIP and interactive terminals are not at parity | Keep these distinct from ordinary chat, template extraction, installed executables and offline preview. |

OpenClaw provisioning itself disables web search, enables web fetch through
the trusted proxy, and enables coding/full exec. Reading a known public URL is
not a news-search service. Likewise, installing Chromium in the main image
does not by itself expose a browser tool.

### Instance shell contract

The DockerManager-bound DSH relay starts the installed Agent's worker as
UID/GID 1000 in the instance container. An ordinary chat can request
`exec {command, background?, timeoutMs?, stdin?}` directly. The authenticated instance
and installed Agent determine the execution target; no approval RPC is needed. There is no
Host shell fallback, source-file copying or project-runner socket. A managed
installation session does not inherit this tool. The workspace is the starting
directory, not a file-access sandbox: Unix permissions, the container mounts
and its network policy apply. No provider key is supplied in the child environment.
`runtime_info.shellScope` is `instance-user` when enabled.

Foreground commands default to 120 seconds; background commands have no
implicit deadline. Explicit deadlines range from 100 ms to one hour. At most
4 jobs per chat and 16 per worker can be active, with the last 16 KiB of each
output stream retained. List only the current session's jobs with `process {action:"list"}`.
For background jobs started with `stdin:true`, use write, submit (adds a newline)
or eof; the input is a pipe, not a PTY. Poll with `process {jobId}` or cancel with
`process {jobId,action:"cancel"}`. Jobs are not a durable service supervisor;
worker shutdown stops tracked groups and does not replay commands. Static
`browser_preview` is a different, still isolated tool.

## Local gates

- `python tests/dsh_instance_shell_gate.py --frontend <path/to/UnifiedChat/connection.ts>`
  exercises the actual browser client, shared Manager, tenant relay and SDK
  in a fresh instance. The package, model and ticket issuer are local fixtures.
  It verifies npm, a background HTTP server, tenant Chromium interaction, the signed
  sidebar target and the completed run's exact history message ID.
- `python tests/dsh_setup_gate.py --image <candidate> --deps-volume <dependencies> --repair-fixture`
  forces an initial hook failure inside the instance and checks same-thread repair.
- In VPSManagement, `tools/dsh-host-acceptance/manager_gate.py --ziwei <original-zip>
  --chat-client <UnifiedChat/connection.ts>` also takes the local DockerManager
  binary, AgentManager checkout, managed-sites image and .NET image. It exercises a
  new instance, real command queue and relay, Chromium, VPSManagement order reader
  and purchase-view mapping, and a separate network peer. Ticket and inference
  are fixtures; this is not a public payment or production Edge test.

- AgentManager Linux test discovery in the DSH diagnostics candidate with native
  dependencies and a private executable temporary directory. Model inference uses fixtures.
- DockerManager .NET suite: 371 passed. Local real-engine acceptance
  (`tools/dsh-host-acceptance/manager_gate.py --preview-image ...` in VPSManagement)
  checked DockerManager HTTP, first install, add, reinstall, rejection of an invalid
  attachment, Nginx reachability, and two distinct conversations continuing after
  stop/start. It checked the renderer's private bind, stop, restart and deletion.
- `python tests/dsh_browser_container_gate.py` independently exercised the
  Manager tool across the real Unix socket and received both JPEGs.
- Local image tags: `unitag-local/dsh-host:diagnostics-candidate` and
  `unitag-local/dsh-preview:volume-recovery-candidate`. Neither tag is a
  published registry digest. No live customer instance or existing container was changed.
