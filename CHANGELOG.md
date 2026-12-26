# Changelog

## 1.0.036 - 2026-12-26

- DSH now returns models as `provider/model` in Chat2 and in `models`, `current-model`
  and `update-model`, like OpenClaw, using the shop catalog's provider. The Chat2 page
  can group DSH models by provider, show the current model's name and switch models
  again. Existing instances need no migration: the stored profile, saved choices and
  gateway requests keep the catalog ID, which is also still accepted as input. Until an
  instance's container runs this version, its models appear under `unipay-fun`.
- DSH `update-model` no longer reports `applied: now` after the chat worker rejected
  the stored list in the background. The command tries that list again and fails if the
  worker still rejects it; new connections do not restart the worker for it.
- A DSH chat connection opened while the model list is being replaced no longer fails
  with `RUNTIME_MISMATCH`.
- Creating or configuring a DSH instance again with its original model ID works after
  `update-model` replaced a withdrawn default. The refreshed list is kept; a different
  model, key or shop is still rejected. If a running chat cannot be asked to refresh,
  `update-model` puts the previous list back before it fails.
- A failed OpenClaw `create-instance` or `add-agent` now restores `openclaw.json` after
  deleting the Agent it had added. Previously the new model key and settings stayed in
  the file. A config changed by someone else before that deletion is still left alone.
- A Host installation whose container was replaced now fails with
  `INSTALL_RUNTIME_REPLACED` after two minutes instead of staying in progress forever
  and blocking new installations of that Agent and path.
- `--dry-run` with `add-weixin-bot` and `delete-weixin-bot` no longer writes or deletes
  WeChat account files.

## 1.0.035 - 2026-12-26

- DSH Chat2 and the `models` command now show each model's published catalog name
  instead of its ID, including for existing shop installations. Models that share a
  name also show their ID. IDs are still used for selection and shown when no name
  is available.
- New DSH installations on the global gateway discover the shop's chat models again
  when its catalog lists the equivalent `api.unitag.xyz` address. Requests and
  credentials still use the configured gateway. Existing installations recover missing
  context windows on worker restart, but keep their current model list until
  `update-model` is run.
- `update-model` now works on DSH instances. It fetches the shop catalog again, stores
  the new list and restarts only the DSH chat worker once no reply or background
  command is running; the container keeps running and history is kept. The default
  model stays if it is still published, otherwise it follows OpenClaw's preference
  order, and conversations on a withdrawn model use the default. The shared Manager
  must run this version before the command is used on its instances.
- DSH accepts up to 512 chat models per instance, matching OpenClaw Chat2, instead of
  64. An instance installed with more than 64 models cannot start its DSH worker on
  1.0.034 or earlier; reduce its private model list before rolling back.
- Turning on Chat2 file transports for OpenClaw no longer disconnects running
  containers. They keep their current Chat, and `attachmentUploads` is only offered
  when the container was created with the attachment volume. Manager logs a warning
  when uploads are enabled but the volume is not ready.
- DSH `capabilities.get` now reports `validation`, `maxHistoryLimit`,
  `historyByteBudget`, `segmentPrecondition` and `nativeSegmentCAS` like OpenClaw.
  `adapterVersion` is now the Manager version; the DSH version stays in `engineVersion`.
  After a dedicated DSH worker exits, methods that need it report `not_connected`.
- Host installation, version selection and optional features now go through declared
  engine interfaces. Installation behaviour, commands and stored state are unchanged.

## 1.0.034 - 2026-12-11

- DSH Chat2 now projects successful image and file deliveries as assistant
  resources in live events and history, including previously saved deliveries.
  Original files up to 64 MiB are read in authorized chunks, not inline chat frames.
- On configured Dola instances, ordinary DSH chat can generate one billable PNG
  per call without an additional approval. Failed or uncertain submissions are
  not retried within the same run. Other tool approvals are unchanged.

## 1.0.033 - 2026-12-11

- WSS queue overflow now identifies each affected runtime so Chat2 can restore
  subscriptions. DSH tool progress uses the same versioned blocks as OpenClaw.
- DSH web_fetch extracts readable HTML, returns bounded previews of large pages,
  reports specific failures, and retries temporary errors at most once. Website
  verification still requires a complete response and an exact digest.
- DSH Chat2 coalesces tiny native text/reasoning fragments into paced live snapshots
  and flushes the last complete snapshot before run completion, reducing WSS
  subscription pressure without hiding in-progress output.
- DSH historical message usage now reports a zero cache-write count only when
  native total tokens prove it; unknown counters remain unknown.

## 1.0.032 - 2026-12-11

- DSH Chat2 now uses each configured model's catalog context window, including for
  existing shop installations on worker restart. Long replies no longer fail merely
  because the worker assumed 32,768 tokens for a larger model.

## 1.0.031 - 2026-12-10

- Script-bearing DSH Host orders can run the hook as the ordinary user of the purchased
  instance. The installation thread and Host share the existing generation-bound DSH link.
  Replayed starts reuse the durable attempt rather than rerunning the hook. Managed websites
  require an image with the managed-sites nginx include and an independent Host URL check.

- Shell commands in installed DSH Agent chats run without a per-command approval as the ordinary
  user in the Agent's actual instance workspace with the instance network.
  Dependency installs and site changes apply directly; background jobs can be
  polled or cancelled from the originating session. No offline shell runner is required.

- Installed DSH Agent chats discover platform/instance skills, runtime information,
  bounded memory and session tools, native goals/plans, and public text fetch through
  the configured Host proxy. Profile updates and immutable static HTML publication
  require approval. Dola image generation is separately approval-gated and routes
  from the trusted shop catalog; offline Chromium preview requires a private renderer.
- DSH provisioning seeds the website homepage without replacing existing content,
  supports the existing per-Agent and common add-skill CLI, and can verify installed
  binary prerequisites without executing template-supplied dependency commands.

- Installed DSH agents with no Chat2 history now have a first conversation on
  discovery. Opening it loads the configured model without sending a message.

## 1.0.030 - 2026-12-10

- DSH Host Chat2 can connect a shared Manager to an existing installed Agent on
  demand through the mounted release. The native model worker honors the
  container's configured Node egress proxy. No public DSH port is required.

## 1.0.029 - 2026-12-09

- Installed DSH Agents discover packaged Skills and can read template guidance,
  write scoped project source and deliver HTML/files through authorized resources.
  Dynamic build, browser preview and public website deployment remain unsupported.

- DSH setup runs now use the common installation instructions, read and adapt
  verified package sources, and resume a known failed hook in the same Chat2
  thread. Ordinary chat runs do not receive installation tools.

- The experimental DSH setup runner can serve a root-based website at its
  assigned prefix without replacing the instance root. The original Ziwei
  0.1.3 package keeps its native login; a broken asset no longer passes
  website verification. Production order provisioning is not enabled.

- DSH Host installations can use the existing provisioning CLI names for first
  install, add, retry/repair and verified template refresh. Managed Chat2 rosters
  discover additions without stopping a streaming turn.

- Experimental private Manager Chat2 support for explicitly registered, isolated
  DSH 0.2.2-rc.1 runtimes, including a generation-bound shared Host relay,
  instance-scoped binary uploads, structured questions, native compact and
  per-thread token history. See `docs/dsh-chat2.md` for gates and limitations.

## 1.0.028 - 2026-12-08

- Shared Host Chat2 can open older and newer July OpenClaw containers on
  the same Host. The binding uses each container's installed version and
  refreshes its trusted configuration revision when the configuration changes.

## 1.0.027 - 2026-12-05

- Website delivery checks follow up to three redirects within the assigned
  HTTPS origin and site prefix, while verifying route ownership and returning
  the canonical entry URL, not the redirect destination.

- Host installation chats can hand the template's complete command to a
  container-local supervisor. A running receipt ends the model's wait, not
  the installation; hook results and Host website verification still apply.

- Managed website subpaths forward WebSocket handshakes as well as ordinary
  HTTP traffic. An explicit remount upgrades the site's generated configuration;
  existing HTTP-only mount receipts remain verifiable and removable.

## 1.0.026 - 2026-12-04

- Follow the package's installation instructions first. Investigate a specific
  failure or route conflict instead of proactively rewriting the application
  or making paid smoke calls; keep managed hook and website verification.
- Keep platform model selection as a fallback for packages that do not set up
  their application model. Stop after a successful bundled installer receipt.
- Allow scoped replacement of a verified legacy proxy on reinstall without
  modifying unrelated routes. Require the exact route snapshot, the same
  private proxy credential, and a listener owned by the assigned workspace.
- Support an opt-in local-service hook and return categorized mount errors
  without printing private config or credentials.

## 1.0.025 - 2026-12-04

- Verify managed install/start receipts independently of a failed OpenClaw
  Chat reply. Preserve Chat failures and their diagnostic signal, and bound
  waits for missing receipts and website delivery without rerunning hooks.
- Accept unchanged public HTML on a same-path reinstall only when its generated
  proxy and mount receipt match this installation. Use portable shell probes.
- An explicit same-ZIP reinstall can now confirm a previously managed website
  during the completed hook, without another model turn. A changed listener,
  proxy credential, release or Host binding cannot reuse the old delivery.
  Older mounts without saved proxy options still require an explicit mount.

## 1.0.024 - 2026-12-04

- Run installation website probes on the Host through a private Unix socket.
  Shared Managers remain network isolated and can resume existing installs.

## 1.0.023 - 2026-12-04

- Resolve implicit OpenClaw workspaces from the native Agent roster before
  checking reinstall overlap. Reject incomplete or inconsistent bindings.

## 1.0.022 - 2026-12-04

- Explicit OpenClaw reinstalls replace same-path template files without an old
  archive or baseline match, preserving protected and unrelated files. Reinstall
  isolates Agents with overlapping workspaces before handing off installation.
  Ordinary refresh conflict handling is unchanged.

## 1.0.021 - 2026-12-03

- Seed a default public portfolio homepage when creating or configuring a managed Nginx container. It reads the site's public instance profile and preserves an existing homepage. The nginx-delivery Skill references the bundled card demo for future updates.

## 1.0.020 - 2026-12-03

- Add an explicit, ZIP-pinned reinstall mode for an existing OpenClaw Agent.
  Refresh the managed files before executing or handing off installation,
  preserve user data, and stop on conflicts including locally edited Skills.
  A shared workspace can be reinstalled without dispatching another Agent. Legacy workspaces can use a
  verified previous ZIP as their file baseline.
- Add local deletion for a verified OpenClaw attachment in maintenance mode.
  Native sessions, the dedicated workspace and owned website routing are
  removed separately from uninstalling a failed order record. Failed setups
  with an unused website reservation can be removed. Cleanup resumes Nginx
  reloads after interruption, archives obsolete template state, and lets the
  Host release verified retired website registrations without erasing history.

- Stop requiring an installation Agent to create a public website proof file. The
  Host checks the assigned site source and the actual public HTML instead.

- Add a scoped Host installation helper for one workspace-owned HTTP listener
  under one assigned website prefix. It renders and tests its own nginx block
  instead of asking the Agent to rewrite the shared configuration.

- Recognize the explicit website type in a version 1 runtime manifest when a legacy
  template does not declare its website settings. An explicit template setting wins.
- Allow one continuation in the original installation conversation when a completed
  run never started the managed hook. Do not replay unknown or locked executions.
- Check a website's declared client prefix in its served HTML on request; successful
  anonymous HTTP probes alone are not proof that browser interactions work.

- Make Host installation chat instructions distinguish the managed hook, optional
  application model setup, and verified website delivery. Repair turns include the
  exact failed attempt without asking for a fresh install.
- Include the verified native workspace, container operation limits and a
  read-only local environment check in OpenClaw Host installation instructions.
- Batch installation preflight, workspace syntax/route comparisons and anonymous
  website checks in local tools. Repair instructions reuse the original baseline;
  no new ZIP fields are required.

## 1.0.019 - 2026-12-03

- Make redirects generated by the default Host container Nginx configuration
  relative, so directory redirects retain the browser's public HTTPS origin
  and website alias. Existing persisted Nginx configurations are not rewritten.

## 1.0.018 - 2026-12-01

- Add opt-in Host installation sessions observable in Chat2. Instruction-only
  setup can finish on its own successful run; script and website delivery
  require separate evidence. This does not enable the feature on existing Hosts.
- Recover ordinary install/start hook failures in the same Chat2 installation
  thread after diagnosis. Resume from the failed hook without replaying a
  successful install; stop on explicit blockers or repeated lack of progress.

## 1.0.017 - 2026-11-30

- Pair user-uploaded image previews with their originals in Chat2 history and resolve inbound media references for original downloads.
- Send Chat2 WebSocket files, ZIPs and images directly through OpenClaw's native attachments. Folders travel as one ZIP with the directory tree intact. Advertise the per-file staging limit and drop the extra Host volume requirement for this path.

## 1.0.016 - 2026-11-30

- Add opt-in single-message Chat2 WebSocket file and directory attachments. Enabled runtimes use the existing byte budgets without a fixed attachment count. ZIP files stay intact and directory entries retain their paths. Existing inline and HTTPS clients keep their published limits when using the legacy flows.

## 1.0.015 - 2026-11-30

- Add opt-in Chat2 binary uploads for ZIP files, ordinary files and directory trees. Uploads use short-lived, thread-scoped IDs and a private Host volume. Chat2 user message projections expose relative attachment names and keep the native upload manifest private. The existing inline attachment path remains available. Enable the Host and Edge route and volume before advertising the new capability.

## 1.0.014 - 2026-11-29

- Add Host instance profiles with owner-scoped CLI access, platform initialization, and revisioned synchronization. Chat state and Fly are unchanged.

## 1.0.013 - 2026-11-29

- Shared Host Chat can enroll its signed backend device on first use with OpenClaw 2026.7.1 through the optional Host pairing socket. No browser changes or disabled device checks are required. Install the Host helper before enabling the new Manager build.

## 1.0.012 - 2026-11-29

- Keep Chat2 run receipt lookup available without a native Gateway RPC. Report the selected adapter's history limits and read multi-page SQLite-family session rosters without silently dropping older threads.
- Route stable OpenClaw versions to the nearest preceding adapter boundary without claiming untested versions are validated. Share the signed backend Gateway, run tracking and event forwarding across sibling adapters while keeping config and history version-specific. The Chat2 wire contract remains unchanged. Shared Host rollout requires trusted configuration revision provisioning.

## 1.0.011 - 2026-11-28

- Report thread model selection readiness only when its required native Gateway methods are available.
- Keep detached Codex login on the OpenClaw executable selected by the initiating command and resolve Node in the command environment.
- Avoid a redundant lease lookup when forwarding scoped WebSocket events; retain the send-time authorization checks.

- Use the workload's actual executable search path and working directory when checking the Host hot-reload package.
- Honor transcript and Codex SDK compatibility separately in supported OpenClaw runtimes.
- Decouple trusted Agent resolution from adapter storage and separate OpenClaw local management mapping and Dola template metadata lookup from native protocol handling.
- Isolate OpenClaw management, container and version-specific SDK, history and Gateway code behind the engine boundary while preserving legacy CLI and image entry points.
- Share explicit version compatibility rules without retrying native operations through a different version family.
- Reject static runtime registrations that would reuse a different engine's durable IDs and operation receipts.

## 1.0.010 - 2026-11-26

- Include optional `triggerMessageId` on OpenClaw Runs when a native user record proves which message triggered the Run. Existing Chat2 events and message history retain their shapes.
- Codex 模型目录同步失败时，刷新结果附带脱敏的失败分类和可用的 HTTP 状态码。

## 1.0.009 - 2026-11-26

- Notify subscribed Host Chat2 windows when a Run is accepted or observed. Preserve early tool events during discovery, recheck overlapping notifications, and finish native observer registration when a tab leaves.

- Route offline CLI operations and service runtimes through one trusted engine registry without changing legacy OpenClaw command lines; optional container binding pins the CLI to an assigned engine and generation.
- Separate shared Host Chat runtime setup by engine, retaining OpenClaw as the only registered engine and the default for existing profiles. Existing CLI and API calls are unchanged.

## 1.0.008 - 2026-11-26

- Observe active OpenClaw Runs started outside AgentManager in Host Chat2 thread detail and correlate their live events without resending the request. An authorized instance Chat2 connection can cancel the exact observed Run in the current session segment.

## 1.0.007 - 2026-11-26

- Return an empty Chat2 title when OpenClaw only has a session-ID fallback; preserve named sessions and do not use the last message as the title.

## 1.0.006 - 2026-11-26

- Return OpenClaw's native session titles in the Chat2 sidebar, expanded lists and thread details without requiring the client to open each conversation.

## 1.0.005 - 2026-11-26

- Accept up to one hour for verified Chat2 instance grants at connect and renewal; one-use platform tickets and ordinary private leases retain their existing limits.

- Keep the Chat2 platform WebSocket, subscriptions and streaming replies alive across successful same-scope ticket renewal. Expired or rejected authorization still ends forwarding.

## 1.0.004 - 2026-11-25

- Keep OpenClaw history page cursors usable after idle periods in both the CLI and Manager API. Scope and snapshot checks remain; message, media and chunk references still expire after one hour.
- Reconcile confirmed failed OpenClaw runs after reconnect and release explicitly refused subscription slots.
- Keep history message revisions stable across renewed read references and batch page resource mappings outside the event loop.
- Use the same file content and permission fingerprint for template refresh and interrupted-refresh recovery.
- Avoid reparsing unrelated transcript records when continuing a signed CLI message chunk. Preserve old cursors, snapshot checks and chunk sizes; timed CLI responses no longer encode the whole payload twice.
- Reject resumed message chunks when the projected content changes, including referenced attachments. Count the trailing LF in the CLI stdout byte budget and diagnostics.

- Preserve confirmed run outcomes across lost acknowledgements, reattach native observers after reconnect without resending, and retain the created thread ID if an optional title update fails.
- Keep shared-Host operation receipts across container rebuilds without reusing old execution authority. Publish a complete refresh journal before modifying live files.
- Batch session mappings, index run lookups and reuse verified transcript indexes for history and media. The Manager reads large messages in one pass; CLI chunking and authorization are unchanged.

## 1.0.003 - 2026-11-25

- Preserve recorded Codex billing source in Chat2 assistant history statistics, without inferring it from model names or the current login.
- Include per-message usage for current and archived Chat2 history, including across pagination and full-message reads.
- Support on-demand, generation-scoped runtime bindings on a shared Host manager. Preserve existing CLI entry points and the legacy Chat path.
- Include the 0.5.11 Codex model-refresh changes from the previous main branch.

- Add an explicit, static shared-Host OpenClaw text Chat registration with separate native/local paths, mounted-history translation, generation-scoped device keys, configuration snapshot verification and installed-Agent identities. Keep the original CLI/local runtime path unchanged.
- Add private Unix-socket business-Agent resolution for trusted Host ticket scoping; Host-bound management writes and media remain unsupported. Real two-container acceptance is still required. See [shared Host registration](docs/v1-shared-host.md).

## 1.0.002 - 2026-11-22

- v1 沿用 0.5 的平台鉴权与主机派发分工。Server API 通过私有 Unix socket 委托本地授权并调用 Manager，移除 Dola 回调兑换和服务凭据配置。旧 CLI 派发方式继续可用。
- HTTP、WSS 和媒体接口统一通过 `stateDirectory/manager.sock` 访问。平台 Server API 需要接入该 socket。升级旧验证环境时按[迁移说明](docs/v1-operations.md#安装和接入)移除旧鉴权与监听配置。

Git tag 和 CLI 版本为 `1.0.002`。Python 安装包版本为 `1.0.2`。

## 1.0.001 - 2026-11-22

### 1.0 统一接口接入验证

- 新增独立 HTTP RPC、WSS 和二进制媒体 Range 服务，统一运行实例、Agent、线程、分段、消息、运行与操作标识。保留现有 CLI 入口和参数，升级行为差异见下文。
- 新增当前 OpenClaw 适配器，连接协议 4，支持真实 Gateway 发送、流事件、取消和会话管理；历史读取继续使用原只读解析器。未来底座与未实现接口显式声明不支持。
- 按底座和协议兼容范围组织适配器。OpenClaw 工厂按实际安装版本选择 `2026.7.x` 实现，其他版本可以查询状态和能力，底座操作返回 `UNSUPPORTED_VERSION`。
- 新增一次性票据、短期租约、逐请求/订阅/媒体读取授权、过期与撤销检查；提供可配置的可信票据服务适配，不内置 Dola 生产地址或账号系统。
- 写操作持久化并按调用者、Runtime、方法及 clientRequestId 去重。重启后的未确认操作标记 unknown，不自动重发；运行状态与观察状态分开。
- Chat 发起者可在自身 Agent 范围内查询接受记录；发送校验当前段并与 Manager 重置串行。分页继承投影设置，媒体区分工具输入与输出，无法关联的直播媒体明确等待历史引用。
- 修复部分本机子进程继承错误 OpenClaw 配置的问题；管理写流程共用环境锁，并加入配置并发检查、刷新写前日志与中断恢复。外部安装脚本的副作用不假装可回滚。
- 媒体块读取改为有界读取和少量文件指纹缓存；历史/控制/媒体采用独立并发预算，慢 WSS 消费者明确要求重新同步。
- Dola 专用初始化和模型目录刷新放在 `dola.*` 命名空间；保留上层 DockerManager 的容器生命周期职责。

### 升级限制

本版用于 v1 分支接入验证。已有 `0.5.9` 生产实例原地升级前，需验证以下场景：

- 旧刷新日志保留 `rollback_failed` 等未完成状态时，容器启动可能被 `RECOVERY_REQUIRED` 阻止。
- 旧 CLI 依赖 `OPENCLAW_CONFIG_PATH` 或 `OPENCLAW_STATE_DIR` 选择环境时，底座子进程可能转向默认环境。
- 加装 Agent 在写入配置后失败时，回滚可能保留本次操作写入的工具设置。

Git tag 和 CLI 版本为 `1.0.001`。Python 打包按 PEP 440 将版本规范化为 `1.0.1`。

## 0.5.11 - 2026-11-23

- 已登录 Codex 的环境执行 `refresh-agent` 时同步账号的聊天模型目录，保留当前模型选择。目录不可用时保留已有模型并继续刷新模板。
- 未下发模板版本时，刷新按模板标识查询平台发布记录。Codex 登录后沿用登录前的 Dola 环境。同版复用缓存，查询不可用时沿用本地模板并标注结果。
- 查到不同版本但缺少 ZIP 下载地址时停止模板安装，已同步的 Codex 模型目录照常保存，并单独返回模板失败原因。

## 0.5.10 - 2026-11-22

- 内置 `nginx-delivery` 要求公开站点交付固定文件名的桌面和移动端首屏实拍预览，首屏变化时重新截图并覆盖两张预览。

## 0.5.9 - 2026-11-04

- 刷新 Agent 可接收平台下发的目标版本和新版模板 ZIP 地址，缓存版本相同时跳过下载，同步后再运行安装脚本。

## 0.5.8 - 2026-11-04

- `refresh-agent` 同步模板后重新执行 `install.sh`，支持更新网站和应用；无文件变化也可重试安装，模型单独刷新与预览不执行。安装失败返回脱敏错误并保留已同步文件和安装现场。

## 0.5.7 - 2026-11-03

- Agent 安装完成后支持运行根目录 `install.sh`，返回脱敏错误和退出码，失败保留现场；新增 `agent-install --agent` 重试和 `agents-start` 启动入口。
- 容器启动时后台恢复已安装 Agent 服务，单个启动失败不影响其他服务；镜像构建阶段延后安装，正式实例配置完成后执行。
- 保留 0.5.6 的 Host 热加载重启判断，并同时返回安装脚本执行结果。

## 0.5.6 - 2026-10-26

- 标准 Host 安装下的创建、配置和追加 Agent 根据实际配置变化与固定 OpenClaw 热加载规则判断是否仍需调用方重启；未知情况保留兜底，VPS/Fly 合同保持隔离。
- 补充重启模式、首次预装配置、幂等与顶层标志聚合测试，以及精确基座的本地离线容器验证脚本；不将异步 reload 的静态判断视为配置即时生效确认。

- 自动生成的 Agent `AGENTS.md` 在平台运行规则末尾加入进度沟通要求，明确实时可见输出和耗时任务的进展更新。
- 共享 Skill 安装和首次 seed 初始化确保环境属主可读写，保留脚本执行权限；管理员安装按环境目录属主归属，普通用户无法修复属主时明确报错。刷新自动修复受管理共享 Skill 的已有只读父目录，并避免再次写入只读文件；预览不修权限，权限修复在内容回滚后保留。刷新前检查目录写权限，原文件未变化时不再重复回滚写入。

- `refresh-agent` 默认跳过冲突文件并继续更新其他文件及模型，返回 `partial`、`skipped_conflicts`；持续记录未解决冲突，保留显式覆盖和事务回滚。

## 0.5.5 - 2026-10-18

- `refresh-agent` 同步内置共享 Skill，新增和覆盖同名文件；所有共享 Skill 保留目标目录多余文件，更新纳入原有备份与回滚，`--models-only` 不同步 Skill。
- nginx-delivery 适配不同主机的服务、配置和公开目录，静态发布按需验证配置，并补充公开页面分享海报要求，并增加 worker 访问权限与网页图片压缩提示。
- 历史向前读取先取够 limit 条，批内没有用户消息时才继续补读至用户消息，并返回 `reachedUser`；保留 1 MiB 预算及单条预览，向后读取仍按条数分页。
- 历史分页允许显式切换 `omit-thinking`，不再因过滤设置与游标不一致报错；不传时仍继承游标设置。
- `--omit-thinking` 兼容显式 `true/false` 参数，同时保留无值开关用法，方便命令 API 转发。
- 历史读取默认条数从 30 调整为 50，最大条数从 100 放宽到 200，单页消息预算从 320 KiB 提高到 1 MiB；超长单条消息和媒体分块规则不变。

## 0.5.4 - 2026-10-17

- 历史读取新增 `--omit-thinking`，可省略思考内容；分页及消息补读继承过滤设置，默认仍保留思考。
- 历史消息过滤后为空时继续读取同一段补足页面，减少重复请求，保留工具状态与媒体记录。

## 0.5.3 - 2026-10-17

- 统一命令错误详情，修复创建流程包装异常时丢失 `timed_out` 的问题。
- 提取原子文件写入工具，修复 seed 刷盘失败时遗留临时文件的问题；各流程保留自己的锁、备份和回滚策略。
- 复用渠道绑定、模板注册、附属 Agent 编排和 workspace 配置步骤，整理无参数 CLI 命令分发并移除无效参数链。
- 增加错误、文件写入、渠道和流程兼容性测试，补齐原生 Codex 媒体测试的离线 DNS mock。

## 0.5.2 - 2026-10-16

- 将完整 JSON 响应上限从 512 KiB 提高到 8 MiB，以容纳 5 MiB 媒体分块的 Base64 数据及包装字段；超限错误处理保持不变。
- 增加覆盖完整媒体响应与游标续读的回归测试，并补充调用方输出限制说明。

## 0.5.1 - 2026-10-16

- 新增 Fly 容器的 `activate-instance` 配置发布流程，提供原子写入、锁定和激活确认所需的配置哈希。
- 容器模式的 `agents-list` 支持受限的独立超时配置；其他命令和非容器模式保持原有超时。
- 增加只读会话分段历史与媒体读取能力，并将媒体分段上限调整为 5 MiB。
- 预制镜像 seed 支持与非空运行目录深度合并，保留 DockerManager 运行时配置，并通过 marker 保持幂等和中断恢复。
- seed 默认写入无秘密的 `gateway.mode=local` 与 token auth 模式，使 Gateway 可在运行时 Token 环境变量下直接启动。
- 镜像布局协议升级到 v2；构建脚本接受任意模板 zip，并强制执行真实 Gateway readiness、Agent、配置合并、Token 不落盘和 labels 验证。
- 新增一键构建、验证、推送并输出 immutable digest 的发布脚本及操作文档。

## 0.5.0 - 2026-09-01

- 新增 `add-agent` 与 `configure-instance`，将模板 Agent 预注册和订单运行时秘密配置分离；`create-instance` 保持兼容。
- `configure-instance` 只接受已预制的主 Agent 与附属 Agent，缺失时稳定失败且不会隐式调用 `openclaw agents add`。
- 新增固定 `linux/amd64` 的预制镜像构建资产，默认锁定 DockerManager 当前 OpenClaw 镜像 digest，并携带模板、OpenClaw、AgentManager 和布局协议 labels。
- 新增 `/opt/unitag/openclaw-seed` 空卷初始化机制、中断恢复和 seed 秘密扫描；模型密钥、Gateway Token 和认证资料只允许在容器运行时注入。

## 0.4.0 - 2026-08-22

- 将 3000 多行单体管理器拆分为模型、模板与 workspace、渠道、Gateway、公共核心和顶层编排模块；`InstanceManagerV2`、CLI、方法名和返回结构保持兼容。
- 新增集中式模型网关配置与 URL 构造模块，三个环境域名各保留一个定义；相关 URL 测试独立管理。
- `--ai-shop` 默认值统一为 `shop`，未传时模型目录使用 `/byProvider/shop`，模型调用地址使用 `/aigateway/shop/v1`。
- 项目 Python 版本声明调整为 `>=3.10`，与现有类型语法保持一致。
- 增加模板名称、路径边界、压缩包链接/越界/体积校验与原子目录替换，防止模板包写出目标目录或误删已有 workspace。
- 同名 agent 重跑 `create-instance` 时保留已有 Gateway Token 和仍受支持的默认模型，并明确返回 `mode: reconciled`。
- 修复 provider 已包含在模型 ID 中时生成重复模型前缀、无 PyYAML 时字符串 Skill 列表漏解析、Gateway 端口子串误判等边界问题。
- 配置写入增加临时文件清理、落盘同步和 `0600` 权限，创建流程失败时恢复操作前配置快照；执行环境补齐 system sbin PATH，关键 OpenClaw 命令设置超时。

## 0.3.3 - 2026-08-22

- 新增 `global` 模型环境，使用 `https://api.dola.io`；未传 `--model-env` 时默认使用 `global`，原有 `test`、`cn` 地址保持不变。

## 0.3.2 - 2026-08-18

- 新增内置公共 Skill `nginx-delivery`，并将精简运行规则同步到创建及批量追加的全部 agent workspace；旧图片规则区块会自动迁移。
- 兼容 npm stable OpenClaw `2026.7.1-2`，写入模型配置时仅保留 `text`、`image` 输入类型，避免 `video`、`audio` 导致模型 schema 校验失败。

## 0.3.1 - 2026-08-16

- 修复与 npm stable OpenClaw `2026.7.1-2` 的配置兼容性：图片生成模型改写到 `agents.defaults.imageGenerationModel`。
- 创建或更新模型配置时移除此前写入、会被 stable 判为未知字段的 `agents.defaults.mediaModels`。
- 模型列表读取同时识别 stable 的独立媒体模型字段和新版 `mediaModels` 结构，继续排除媒体生成模型。
- 图片路由按商店目录判断：官方 `openai` provider 包含 `gpt-image-2` 时沿用当前商店（无需 `modelCategory`），否则图片使用的 `openai` provider 回退到同环境的无商店 `/aigateway/v1`；其他 provider 仍沿用当前商店。
- 修复 `update-model` 重新拉取目录时丢失已有商店路径的问题，并避免让图片 provider 的无商店回退地址覆盖实例商店判断。

## 0.3.0 - 2026-08-16

- 创建和更新模型目录时，普通模型列表只保留 `chat` 分类，排除图片、视频和音频模型。
- 创建实例时固定配置 `openai/gpt-image-2`，支持 `--image-quality`，并通过 workspace 受管规则把图片生成质量默认设为 `low`。
- 新增统一版本来源和 `agent-manage --version` / `scripts/agentctl.py --version` 查询入口。

## 0.2.1 - 2026-05-06

- `create-instance` 和 `add-agents` 支持模板声明的 `requiredLibraries` 依赖检查/安装，以及 `common-skills` 全局 skill 同步。

## 0.2.0 - 2026-04-20

- 新增 `add-agents` 命令，支持用 JSON 数组为已启动服务批量追加 agent。
