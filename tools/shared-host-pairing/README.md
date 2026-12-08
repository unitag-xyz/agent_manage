# Shared Host: first enrollment on the July OpenClaw family

Only the maintained shared Manager, after a platform grant on the Host binding,
uses this helper. It does not apply to Fly, standalone, Chat1 or the browser.
It does not change device policy or use the Control UI identity.

For a first signed `NOT_PAIRED / not-paired` response, the Manager sends its own
public key and the native request ID to a socket-activated Host service. The
service verifies the peer against systemd's live Manager MainPID (UID 1000), the
DockerManager catalog, and the currently running labeled container by full ID.
The approval program also checks the installed OpenClaw package name and exact
version against the catalog before contacting the Gateway. Deploy the broker
and approval program together; updating only the Manager does not replace
previously installed copies of the Host pairing helper.
Inside that exact container a fixed program running as node calls the local
Gateway's device inventory and approval RPCs. Only the matching first request
for the backend operator and the expected scopes is eligible. No host paths,
endpoints, commands or tokens are accepted from the caller. The device private
key never leaves Manager. A successful approval is not a session: Manager must
sign a fresh challenge, verify the registered version and config, and obtain a
valid hello. Subsequent connections need no helper.

## Installation order (not an automatic deployment)

1. On the Host, install `approve.mjs` and `broker.py` in
   `/usr/local/lib/unitag-chat-pair/`, root-owned, non-writable by the Manager.
   Install the two systemd unit files in `/etc/systemd/system/`. Confirm Docker
   is at `/usr/bin/docker`, cgroup/service namespace is the host's, and the
   Manager launcher execs Python as the main process of `unitag-agent-manager.service`.
2. Run `systemctl daemon-reload` and `systemctl enable --now unitag-chat-pair.socket`.
   Verify socket mode 0660 and group `unitag-gateway`. No Manager or container
   restart is needed for this step. Do not expose this socket in a tenant.
3. Deploy the Host Gateway build that distinguishes post-grant runtime failures
   (1011) from invalid platform authorization (4401). Then update AgentManager
   on a single Host first. Test a fresh platform ticket, hello and read-only
   sidebar, and separately confirm ticket replay fails. No Edge or UI release.
4. Preserve `/var/lib/unitag-chat-pair` across upgrades and restarts. The helper
   reserves one exact request/key per container generation before dispatch, so
   native revocation cannot silently trigger fresh approval. If dispatch outcome
   is unknown, inspect native pairing inventory and the receipt as an operator;
   do not delete receipts to force retries. A new generation has its own receipt.
   Older devices without a receipt have no host-side revocation history.
5. Rollback: restore the previous Manager release using the maintenance process,
   then disable the socket if needed. Do not delete devices, receipt files or
   container data. Keep the independent Gateway error classification.

Local native interop: `python tools/host_pairing_smoke.py` (two local images;
no published ports or model calls). The socket-activation/peer check still
requires staging on a real systemd Host before production rollout.
