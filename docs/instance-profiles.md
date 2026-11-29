# Host instance profiles

This is an independent Host-level SQLite store for optional display metadata.
It does not change Chat1/Chat2 ledgers or the platform's existing instance
name and icon. Its only table is `instance_profiles`, keyed by the stable
business instance identifier. Same-Host rebuilds do not need a data copy.
Cross-Host movement does not copy profile rows. Include the independent store
in Host backups. Permanent removal revokes the scoped socket, but profile row
retention and cross-Host transfer are not automated.

## AgentManager contract

The shared Manager's existing private Unix socket exposes:

| Request | Body | Result |
| --- | --- | --- |
| `GET /v1/internal/instance-profiles/{instance}` | None | Profile or null |
| `PATCH /v1/internal/instance-profiles/{instance}` | A profile patch | Updated profile |
| `POST /v1/internal/instance-profiles/batch` | `{"instanceIdentifies":["alpha","bravo"]}` | Map from each requested identifier to profile or null |

The Host-only routes require Linux root peer credentials on the private Unix
socket and must not be exposed directly to tenant containers. The Host
caller still needs to validate targets against its managed placement.
Responses use `{"ok":true,"result":...}`. A profile contains `friendlyName`,
`iconUrl`, `description` and `updatedAtUtc`. A patch changes only the named
fields, accepts null to clear a field, and accepts absolute HTTP(S) icon URLs
without credentials. No URL is fetched. A batch accepts at most 100 IDs.

The CLI `instance-profile get` and `instance-profile update --friendly-name ...` use
`/run/unitag-instance-profile/profile.sock` (no ID or path flags). The
instance-scoped handler takes its target from the listener's trusted Host
binding, never a request value. `--clear friendlyName`, `--clear iconUrl`, and
`--clear description` clear a field.

## VPSManagement

| Request | Body |
| --- | --- |
| `GET /api/frontend/instance/{identify}/runtimeProfile` | None |
| `PUT /api/frontend/instance/{identify}/runtimeProfile` | Profile patch |
| `POST /api/frontend/instance/{identify}/runtimeProfile/refresh` | None |
| `POST /api/frontend/instance/runtimeProfiles/batch` | `{"instanceIdentifies":["alpha","bravo"]}` |

All operations require ownership. For a batch VPSManagement resolves signed Edge
placements, groups by Host, and makes one profile query per Host. Edge
rechecks the placement and control-plane identity for every requested ID.
Results are in request order; each item has `instanceIdentify`, `status`
(`available`, `unset`, `unavailable`, or `noHostPlacement`), and `profile`.
This API is distinct from the old platform profile API.

Refresh synchronously reconciles the current Host snapshot into the platform
database. It rechecks placement before applying and uses the same revision
guard as events. The response contains the platform values and `applied`
(false when that revision or a newer revision is already present).

The first platform read or update initializes each Host profile from the
existing platform data. The container cannot update its profile before that
initialization. An initial seed does not emit a profile change and repeating it
does not overwrite newer Host edits. The legacy Host rename API uses the
same write path. Fly and VPS retain their previous write paths.

Subsequent changes persist a pending revision together with the profile,
coalescing to the latest snapshot during outages. DockerManager submits the
snapshot through the existing signed Edge event route and acknowledges the
exact revision only after Edge has durably accepted it. Edge stamps the
verified Host placement, and VPSManagement checks the current placement and
applies the update only if it is newer.

## Host setup

Use the updated shared Manager and DockerManager systemd units and apply the
Host Chat tmpfiles rules before starting them. Set the optional DockerManager
`InstanceProfileSocketGroupId` to the Host's `unitag-gateway` GID to enable
the tenant-facing socket mount. Never add untrusted shell users to that group.
The DockerManager-to-Manager path uses the standard shared Manager socket
`/run/unitag-agent-manager/manager.sock`.

New containers and explicit rebuild candidates get only their directory
mounted read-only. Existing containers without the mount can still be read
and updated by VPSManagement without restarting. Their local CLI reports
NOT_READY until a normal rebuild adds the mount. Fly and standalone VPS are
not part of this Host rollout.
