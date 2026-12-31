# Gateway and desktop publishing

Build the Gateway from this directory and the desktop service from `cli-service/`. Both have a Python wheel and a console entry point. Install the CLI from the repository root into the worker’s private Python environment. The Gateway uses FastAPI, SQLAlchemy, Alembic, psycopg, PostgreSQL and Redis Pub/Sub. The desktop initiates HTTPS requests and uses the two providers’ loopback Local APIs.

## Start the services

Set `GATEWAY_DATABASE_URL` to the Gateway account’s PostgreSQL database and `POSTIZ_INTERNAL_URL` to the private callback base, such as `http://postiz:3001/api`. In FBR DEV and UAT, the [gateway Jenkins job](k8s/README.md) runs `publish-task-gateway-web-api migrate` as the existing `gateway_app` owner before deployment. Use the same explicit command against a prepared disposable database for local development. `serve` only starts the listeners. Prepare PostgreSQL and Redis before release. Pods start the service directly without creating databases or migrating tables. The public listener on port 8080 serves desktop requests and the private listener on 8081 serves Postiz and release operators. Restrict the private port to authorized workloads and operator port-forwards. Both listeners support `GET /health-check`, which checks the auth secret configuration and the migrated database.

Set `GATEWAY_AUTH_SECRET_KEY` to a standard Base64-encoded random 32-byte key (and optionally `GATEWAY_AUTH_CLIENT_ID` for the shared client ID, matching `kiosk-app-api` where HMAC signatures are verified with the shared secret without enforcing `x-client-id` on the server). Each desktop exchanges its local UUID (`deviceId`) at `POST /session` for a non-expiring `x-session-token` stored in the `sessions` table and cached in Redis for `GATEWAY_SESSION_CACHE_SECONDS` (default 1800, like kiosk). A known token is refreshed in place and may move to another `device_id`; an unknown token gets a new one. There is no per-device revocation in this mode, so excluding a compromised host whose operator could wipe local `state/machine-id` requires rotating `GATEWAY_AUTH_SECRET_KEY` and updating every desktop.

Set `GATEWAY_REDIS_CHANNEL=postiz:publish-task-gateway-web-api:publish-task` in both DEV and UAT. A Redis-enabled Gateway refuses a missing, unprefixed or double-prefixed channel. Both manifests explicitly set `GATEWAY_REDIS_URL=redis://redis:6379/0`. The startup check waits for `redis 6379`. Each namespace has its own FBR business Redis instance shared with Web. DEV resolves to `redis.dev.svc.cluster.local`, UAT to `redis.uat.svc.cluster.local`. Verify the approved connection settings and ready endpoints before switching. Drain both applications before changing instances in DEV, even if the channel name already matches. Stop if both environments point to the same server because Redis Pub/Sub spans logical databases.

Remove any legacy `GATEWAY_SESSION_CACHE_PREFIX` setting. It is ignored. Session keys always use the full channel plus `:session:<id>`. Set `GATEWAY_SESSION_CACHE_SECONDS=0` to disable caching. PostgreSQL retains sessions, tasks, claims and receipts, including when a wake-up is missed. After each commit the Gateway wakes local polls before publishing to peers. Omit `GATEWAY_REDIS_URL` only for local single-process operation.

For local isolation checks, set `GATEWAY_TEST_DATABASE_URL` to disposable PostgreSQL and `GATEWAY_TEST_REDIS_URL` and `GATEWAY_TEST_REDIS_OTHER_URL` to two disposable `redis://127.0.0.1:<port>/0` instances. Run `pytest gateway/tests/test_redis_namespace.py gateway/tests/test_recovery.py` from the repository root. Never use shared services for these tests.

The Gateway sends directed notifications by default. Each poll checks PostgreSQL on entry, then waits without holding a database connection. A matching event triggers another claim attempt. A healthy idle poll returns an empty response at timeout without a final query. The next request checks for missed work. PostgreSQL makes the final claim decision.

| Setting | Default | Effect |
| --- | --- | --- |
| `GATEWAY_TARGETED_WAKEUPS` | `1` | Send routing hints. Set to `0` to send the legacy `ready` broadcast. Receivers accept both formats. |
| `GATEWAY_HEALTHY_RECHECKS` | `0` | Set to `1` to restore per-request checks during healthy operation. This overrides shared checks. |
| `GATEWAY_SHARED_RECHECKS` | `1` | Check approaching deadlines once per instance with waiting polls and schedule targeted wakeups for known lease expirations. |
| `GATEWAY_RECHECK_SECONDS` | `5` | Interval for shared checks, per-request fallback and Redis outages. Must be positive and at most 30 seconds. |

The shared check first asks if work is due within 35 seconds. Only then does it match waiting sessions, available capacity, capabilities and leases. Each scan returns up to 128 publication routes and 128 preparation routes. A larger backlog, lock contention or very short deadline can still cause a miss. Disabling both check modes missed short deadlines in [local tests](../.scratch/gateway-worker-dispatch/review.md).

When Redis is configured but its subscription is unavailable, the Gateway suspends shared scans and staggers per-request checks over the first interval. It repeats them at the configured interval. The listener retries with full jitter up to 1, 2, 4, 8, 16 and then 30 seconds. Once Redis confirms the subscription, the Gateway schedules catch-up checks in batches and resumes normal operation. It logs the outage duration and number of pending polls through `sau_gateway.wakeups`.

For a rolling upgrade from a Gateway that only understands `ready`, explicitly set `GATEWAY_TARGETED_WAKEUPS=0` and `GATEWAY_HEALTHY_RECHECKS=1` during the mixed-version phase. Remove the broadcast override after all receivers support routing hints. Restore shared checks after verifying claim and preparation deadlines. Changes take effect at process startup.

Drain one Gateway at a time and route new requests to its healthy peer. A draining instance rejects new claims and starts with 503 while completing committed responses. Idle polls retire in up to 50 batches spaced 100 ms apart, subject to each original timeout. Desktops immediately renew an empty poll. A stopping desktop reports `freeSlots=0` with the optional `draining=true` flag. A compatible Gateway ends its empty poll on the next notified check and keeps capacity withdrawn through lease completion and late receipts. Older Gateways ignore this flag, so allow the outstanding poll to finish before retiring them.

For a rollback within the older dispatch protocol, restore broadcast and per-request checks and verify both instances. To leave V3, follow the [presence rollback procedure](#local-v3-cutover-and-rollback) first. Keep a rollback build that recognizes Alembic revision `0004_live_session_commands`. Older builds containing only migrations through 0003 cannot start against 0004. See the [local rolling restart and rollback exercise](../.scratch/gateway-worker-dispatch/rollout.md).

Set `SAU_CLIENT_ID` (shared client UUID) and `SAU_CLIENT_SECRET` (shared Base64 signing key) on `cli-service`. Each desktop automatically generates and persists its own `state/machine-id` UUID and caches its Gateway-issued `x-session-token` in `state/session-token`. `SAU_GATEWAY_URL` defaults to `https://publish-task-gateway-web-api.connexup-dev.net`. For local verification, set an explicit loopback URL. A private HTTPS fixture CA can be supplied via `SAU_GATEWAY_CA_FILE`. The worker’s default CLI argument vector starts with its absolute interpreter and `-I -X utf8 -m sau_cli`. Alternatively, pin `SAU_CLI_PYTHON` to a private absolute interpreter or `SAU_CLI_PATH` to its installed absolute `sau` entry. Paths containing spaces are supported. Set `SAU_HOME` for writable CLI data. `sau --version` must report the worker package version for it to advertise capabilities.

The worker discovers providers with a configured `BITBROWSER_API_KEY` or `ADSPOWER_API_KEY`. Set `SAU_PROVIDERS=bitbrowser,adspower` to choose providers explicitly. Use `BITBROWSER_API_BASE` and `ADSPOWER_API_BASE` for local port overrides. Enumeration starts at page 0 for BitBrowser and page 1 for AdsPower. Only profile IDs and names go into Gateway reports. The selected check receives its own provider configuration. [BitBrowser Local API](https://doc.bitbrowser.net/api-docs/browser-profiles) · [AdsPower Local API](https://localapi-doc-en.adspower.com/docs/Query-Profile-V2)

`cli-service run` advertises current inventory and waits for work. `WORKER_MAX_CONCURRENCY` defaults to 1. To check a specific local identity, run the following command in the installed desktop environment.

```sh
cli-service check --provider bitbrowser --profile-id WINDOW_ID --platform tiktok
```

The command starts a dedicated in-memory session, queues a session-specific check, claims it and prints the acknowledged Gateway record. Its process exit code is zero for a valid login. A missing profile produces `profileVisible=false`, `cliInvoked=false` and `platformLogin="unknown"`. A sign-in or verification challenge can produce `profileVisible=true`, `cliInvoked=true`, `exitCode=10` and `platformLogin="login-or-verification-required"`. An explicitly identified verification challenge yields `platformLogin="verification-required"`. A failed Gateway request prints connectivity and acknowledgement evidence. Self-checks only invoke the paired CLI’s version and platform check actions.

## HTTP contract

Desktop requests use the Kiosk / Location Hub headers `x-timestamp` (epoch milliseconds), `x-hmac`, optional `x-client-id`, and (except `POST /session`) `x-session-token`. Sign the method, hostname, raw path and timestamp on separate lines. If present, append a line of sorted query parameters and a line with the exact UTF-8 request body. Use the first value for each query name, sort decoded names in Java string order, leave names as-is and encode nonblank values with `encodeURIComponent`. Compute HMAC-SHA256 with `GATEWAY_AUTH_SECRET_KEY` and send the standard Base64 result. The Gateway accepts timestamps within five minutes and binds each reported session to the `deviceId` associated with `x-session-token`.

| Scope | Method and path | Request and response |
| --- | --- | --- |
| Desktop | `POST /session` | Exchange `{device_id, version, token?}` (HMAC-signed) for `201 {"token"}` persisted in `sessions`. A known token is refreshed, including onto a different `device_id`. |
| Desktop | `POST /session/report` | Replace the full snapshot. Returns `sessionId`, database-generated `lastContactAt`, the accepted `reportSequence` when supplied, `heartbeatEnabled` and any upgrade hint. |
| Desktop | `POST /session/heartbeat` | Send `{sessionId,snapshotVersion,heartbeatSeq}` after an enabled ordered report. The response echoes all three fields and includes `upgradePending`. HTTP 409 requires a fresh full report. |
| Desktop | `POST /session/release/discover` | The Supervisor verifies a local assignment by machine, target and revision. Send the active `batchId` to renew. A discovery without it cannot renew the batch. |
| Desktop | `POST /session/release/progress` | Send the machine, release and batch IDs with the new phase and validation evidence. |
| Desktop | `POST /session/{sessionId}/self-check` | Select `{provider,profileId,platform}` for a dedicated self-check session. Repeating the same target in the same session returns the original occurrence, even after a Gateway restart. Start a new session to run a fresh check. |
| Desktop | `POST /publish-task/claim` | Send `{sessionId,waitSeconds}` with a 0–30 second wait. Returns `{"task":null}` or a committed task. An upgrade hint adds `upgradePending:true` and `batchId` to an empty reply. Only discovery can confirm it. |
| Desktop | `POST /publish-task/start` | Send `{workflowId,sessionId,preparedMedia,mediaFailed}` after collecting the claimed manifest. `{prepare: updatedTask}` requests fresh media. Only `{task: latestAuthorizedTask}` grants the single publish invocation. |
| Desktop | `POST /publish-task/result` | Send `{sessionId,workflowId,receipt}`. An original claimant gets the stored occurrence after commit. An unrelated session gets 409. |
| Internal | `POST /internal/occurrences` | Send the task below. The workflow ID identifies the original occurrence on repeated delivery. |
| Internal | `GET /internal/occurrences/{workflowId}` | Return the occurrence, including its original claimant and receipt. URL-encode the workflow ID. |
| Internal | `POST /internal/occurrences/revoke` | Send `workflowId`, `organizationId` and `postId` after revoking an unstarted occurrence. Repeated delivery returns the stored record. An upload already in progress keeps its actual result. |
| Internal | `GET /internal/sessions/{sessionId}` | Return the latest full report, its database time `reportedAt`, the last known `lastContactAt` and `online`. Check `online` before interpreting the timestamp. |
| Internal | `POST /internal/sessions/{sessionId}/revoke` | Revoke an installed Worker's binding. Unknown sessions, self-check sessions and Workers without installation data return 404. Success and retries return 200 with `{"revoked":true}` and leave any replacement binding intact. New claims from the revoked session return 409. Valid receipts for its earlier claims remain accepted. New upgrade assignments require a full report from a new Worker session. Supervisor discovery alone cannot restore a revoked binding. |
| Internal | `GET /internal/browser-windows` | Return `{count, windows}` where each window is `{provider, profileId, name}`: the most recently confirmed snapshot per provider and profile ID from worker sessions inside the online window. Self-check sessions and unavailable providers are excluded; a busy worker still contributes. |

A normal session uses `mode="worker"`. The operator command uses `mode="self-check"`. Reconnection preserves the process’s UUID. A new process creates a different one. A report contains `sessionId`, `mode`, `release`, `cliRelease`, `preparedStarts`, `capacity`, `freeSlots`, `capabilities` and `providers`. Each capability is a `{platform,action}` pair. Each provider is `{provider,available,profiles:[{profileId,name}]}`. An unavailable provider has an empty list. The four check platforms are `rednote`, `xiaohongshu`, `tiktok` and `instagram`.

Workers can send a positive integer `reportSequence` that increases with each report in the same session. Once the Gateway accepts a numbered report, it rejects lower, duplicate or missing sequence numbers for that session with HTTP 409. A delayed heartbeat cannot overwrite a newer inventory or capacity update. Older workers can continue to send unnumbered reports in their own sessions. The sequence lives in the existing JSON report and requires no schema migration.

While reconnecting, a worker omits unconfirmed providers from its inventory. The optional `recheckingStarts` list identifies workflows already requesting authorization. It preserves the window check made at reservation only while the corresponding provider is absent during that request. It cannot qualify a new claim or reservation, override a confirmed removal, or replace the identity, lease and capability checks. The worker waits for the target window to be confirmed before invoking the CLI.

A desktop that omits `preparedStarts` or reports `false` is eligible for matching checks. Publishing requires `preparedStarts=true` on the claiming worker.

```json
{
  "workflowId": "operator-check-314",
  "requiredCapability": "tiktok.check",
  "provider": "bitbrowser",
  "profileId": "prepared-window-id",
  "platform": "tiktok",
  "action": "check"
}
```

The occurrence response wraps that task in `{workflowId,state,sessionId,task,receipt}`. Check states are `pending`, `claimed`, `succeeded` and `failed`. A successful check receipt is `{"cloudConnected":true,"cliInvoked":true,"profileVisible":true,"platformLogin":"valid","exitCode":0}`. An unobserved exit code is null. Only the first result updates a claimed occurrence. Lost claim and result acknowledgements can be inspected using the internal lookup.

## Scheduled TikTok video

For a publish occurrence, use the same target and workflow ID fields as the check example. Set `platform="tiktok"`, `action="upload-video"` and `requiredCapability="tiktok.upload-video"`. Include these fields in the same object.

```json
{
  "organizationId": "shop",
  "bindingId": "binding-1",
  "postId": "post-1",
  "channelId": "channel-1",
  "caption": "The entire TikTok caption, including #topics",
  "settings": {},
  "media": [
    {"id": "video-1", "url": "https://media.example/video.mp4", "role": "video"},
    {"id": "cover-2", "url": "https://media.example/cover.jpg", "role": "cover"}
  ],
  "earliestPublishAt": "2027-01-01T10:00:00Z",
  "noPublish": false
}
```

Use one video and an optional cover. This release implements basic videos with empty author settings. A UTC second-precision instant becomes the CLI's `--not-before` argument. Send `null` for an immediate post. The worker passes the current media URLs and the complete caption to its absolute paired executable. Its CLI task ID is the lower-case hexadecimal SHA-256 of the UTF-8 workflow ID.

Postiz sends an absolute `claimDeadlineAt`, saved with the scheduled occurrence using `BROWSER_CLAIM_TIMEOUT_SECONDS` (default 1800). For older senders the Gateway derives the deadline from `earliestPublishAt` or, for immediate work, the first enqueue time, plus `GATEWAY_CLAIM_TIMEOUT_SECONDS` (default 1800). A pending occurrence expires to `timed_out` at that instant. A committed claim has an immutable `resultDeadlineAt` equal to the later of claim time and earliest click plus `GATEWAY_RESULT_TIMEOUT_SECONDS` (default 1800). Redelivery returns the original deadlines.

Publishing requires a session with `preparedStarts=true`, a paired CLI release, and the matching platform action. A claim reserves the session slot and profile/platform pair. At the upload wake the worker runs `sau media predownload --wait` on its own machine, including when optional early preparation ran elsewhere. It sends `preparedMedia` (the ordered IDs, roles and versioned URLs) and `mediaFailed` with the occurrence and session IDs to `/publish-task/start`. The Gateway calls the internal Postiz `authorize-start` endpoint with those fields, the occurrence reference and result deadline. Postiz checks the binding, schedule and current media in the transaction that locks the post. Changed media returns HTTP 412 to the Gateway, which returns an editable `{prepare: task}` manifest to its original desktop. A matching ready manifest returns `{task}` and authorizes one cache-only publish invocation. A lost grant cannot be replayed. A failed transfer for a current manifest, a revoked binding or a stale occurrence produces a definitive failure before upload. An interrupted authorization remains claimed for reconciliation.

A publish receipt contains `outcome`, `cliInvoked` and `exitCode`. Final outcomes are `published`, `prepared`, `failed` and `unknown`. A `processing` event keeps the occurrence started. The first result deadline remains visible after resolution. A lookup after that deadline marks a claimed or started publication without a definitive receipt as unknown. A late receipt from the original started session can settle it. The execution record retains accepted evidence in `receiptHistory`. The Gateway stores `published` as state `succeeded` and uses the outcome name for the other states. A successful preparation requires `noPublish=true`. The receipt retains no raw CLI output, caption, signed URL or unverified platform post ID.

For a development Chrome test account, enable and select its explicit local Chrome binding in Postiz. Set `SAU_DEV_CHROME_ALIASES` on the desktop to a comma-separated list of the approved local account aliases. The sender must specify `provider="local-chrome"` and `profileId` equal to a listed alias. The desktop invokes `--account=ALIAS --local-browser=chrome` with managed credentials removed. Use `noPublish=true` for a preparation run and an independently scheduled occurrence for formal publishing.

## Reproduce the local fixture

Use Python 3.11, uv, OpenSSL, a disposable PostgreSQL database and the Patchright Chromium matching the CLI. Run these commands from the repository root in an activated test environment. Export `GATEWAY_TEST_DATABASE_URL` for an account that can create schemas in that database.

```sh
uv pip install . ./gateway ./cli-service pytest pytest-asyncio
python -m patchright install chromium
python -m pytest -q cli-service/tests
python -m pytest -q tests/test_cli_distribution.py::test_installed_entry_starts_outside_checkout
SAU_TEST_PAIRED_CHECK=1 python -m pytest -q gateway/tests
```

The POSIX process fixture builds independent wheels, installs into directories containing spaces, migrates a random schema, starts a TLS-verified loopback Gateway and registers a new simulated OS account with each CLI fixture. A disposable Chromium maps the TikTok hostname to a local fixture page. The tests cover a valid login, a login redirect and a missing profile, and read the durable receipt through the internal API. The lighter worker tests exercise both paginated provider responses, changed inventory, availability and reconnects.

For the replacement drill, supply a disposable loopback PostgreSQL database (`GATEWAY_TEST_DATABASE_URL`) and Redis (`GATEWAY_TEST_REDIS_URL`). Run `python -m pytest -q gateway/tests/test_gateway_replacement.py` from a checkout containing Git commit `47d6cf5c9b7223d7d46155402a7e4105cf5c5740`. The test exports that verified Gateway package locally and checks which code the retiring process actually imported. A shallow checkout without the commit cannot pass this test. The current version must reject new claims during drain with HTTP 503. The older version can also finish the poll without assigning work. Both cases exercise renewal and a lost result acknowledgement against the same compatible database. This drill leaves the initial DEV maintenance cutover procedure unchanged.

## Linux Gateway image

From the paired SAU source checkout, build the Gateway candidate with `./gateway/k8s/build-local.sh --platform linux/amd64`. The non-root container entrypoint accepts `migrate` or `serve` (default), serves both ports (8080 and 8081) from one process, and accepts SIGTERM. Idle claims return an empty response during drain. The default 30-second Pod termination grace period includes a 20-second HTTP shutdown budget and time for cleanup.

See [the gateway release guide](k8s/README.md) for local builds, independent DEV and UAT jobs and verified manual recovery. The Jenkins build uses a [fixed Dockerfile](k8s/jenkins/Dockerfile) and installs locked wheels offline. Each job publishes a short Git tag and `latest`, runs the migration, then requests the short tag for the main container. Only port 8080 is probed for readiness. Check port 8081 separately on the private network.

```sh
./gateway/k8s/build-local.sh                       # local candidate image + provenance
./gateway/k8s/publish-and-deploy.sh --namespace dev --dry-run
./gateway/k8s/publish-and-deploy.sh --namespace uat --dry-run
```

The built-image test requires Docker Desktop, OpenSSL, the Gateway test dependencies and a disposable PostgreSQL administrator that can create databases and roles. Set `GATEWAY_TEST_DATABASE_URL` to that admin's local URL. `GATEWAY_TEST_PG_HOST` and `GATEWAY_TEST_PG_PORT` can override the PostgreSQL address visible inside Docker (defaults to `host.docker.internal` and the admin URL port). Run `GATEWAY_TEST_IMAGE="publish-task-gateway-candidate:$(git rev-parse HEAD)" python -m pytest -q gateway/tests/test_linux_image.py`. The test migrates a fresh database twice as its non-superuser owner, probes readiness, sends desktop requests through a temporary loopback TLS terminator, disconnects and stops active long polls, restarts the container, and checks the durable self-check receipt.

### Profile lease protocol

Claims for the same provider and profile ID share one physical lease across merchant bindings. The Gateway returns the occurrence's `leaseGrantId`, database timestamps `claimedAt` and `leaseExpiresAt`, and `renewAfterSeconds`. The optional response header `X-SAU-Claim-Wait-Ms` reports whole milliseconds spent waiting before the successful claim check. It excludes the check itself and delivery to the Worker. Each command occupies one desktop slot and one platform on this grant. The holder can run another platform on the same profile when it has capacity.

Sign each request and send the original `sessionId`, `workflowId` and `leaseGrantId` to these endpoints.

| Request | Effect |
| --- | --- |
| `POST /publish-task/profile-lease/renew` | Extend an active command's live grant from PostgreSQL's current time. The worker renews while its CLI is waiting for a scheduled publish. |
| `POST /publish-task/profile-lease/complete` | End this command and free its slot and platform. Returns `{"idle":true}` if it was the last member. |
| `POST /publish-task/profile-lease/release` | Include `"windowClosed":true` after observing closure for the idle grant. A subsequent claim or completion fences old closure messages. |

The dev ingress routes `/` on the public host to port 8080.

Configure `GATEWAY_PROFILE_RENEW_SECONDS` (default 300) and `GATEWAY_PROFILE_LEASE_SECONDS` (default 900). Both are positive integer seconds, with renewal strictly shorter than validity. If the window state cannot be confirmed, the idle grant expires. After expiry, the next eligible session can claim another pending occurrence. Each original claim keeps its claimant, result history and deadline.

### Desktop media preparation and retention

Postiz may send an expiring media manifest to `POST /internal/preparations`. An eligible desktop that includes `acceptPreparation: true` in its claim request can receive `operation: prepare`. The desktop invokes `sau media predownload` with the occurrence's SHA-256 task ID and ordered URLs. An offer can expire or be lost. At pickup the executing desktop downloads missing bytes and compares the current manifest before requesting the one publish grant. The worker schedules the existing lock-aware `sau media cleanup` at the next 03:00 local time. Managed downloads and publishes retain active files; seven idle days make them eligible for deletion.

The paired CLI accepts positive numbers of seconds in `SAU_DOWNLOAD_CONNECT_SECONDS` (10), `SAU_DOWNLOAD_IDLE_READ_SECONDS` (30), `SAU_DOWNLOAD_ENQUEUE_SECONDS` (10), and `SAU_BROWSER_PUBLISH_SECONDS` (900). The enqueue budget covers acceptance by the local media queue. File completion can take as long as data continues arriving. Intentional waiting for the earliest click extends the browser budget.

## Managed desktop releases

Register the paired `sau` and `social-media-worker` from the current, trusted `chancetop-com/social-auto-upload` checkout. A desktop release uses its own full source commit. None of the four Jenkins jobs registers, installs or upgrades a desktop. A gateway image change keeps the installation pins, batch history and receipts in that environment's PostgreSQL database. The [gateway job](k8s/README.md) runs Alembic as `gateway_app` before the image change. `serve` never migrates. A desktop release needs neither an image change nor a database command.

### Register one target

Use a release workstation with Bash, Git, Python 3, jq, curl, kubectl, lsof and permission to forward the private Service port. Confirm the checkout, reviewed reference, environment credentials and cluster alias. Both examples use the shared FBR cluster name. Run just one block, verify the printed SHA before registering and ensure the desktop can fetch it from the official repository. Keep the current tool checkout when selecting an older commit via `--ref`. Use the updated gateway and registration tool together. A previous gateway has no namespaced registration API.

**DEV** · Desktop `SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-dev.net`

```bash
DEV_SHA=$(git rev-parse --verify --end-of-options "${DEV_DESKTOP_REF:?}^{commit}")
printf '%s\n' "$DEV_SHA"
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace dev --ref "$DEV_SHA" --watch
```

**UAT** · Desktop `SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-uat.net`

```bash
UAT_SHA=$(git rev-parse --verify --end-of-options "${UAT_DESKTOP_REF:?}^{commit}")
printf '%s\n' "$UAT_SHA"
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace uat --ref "$UAT_SHA" --close-forward
```

For the first desktop, use `--close-forward`, save the receipt and install the first machine before observing. With zero machines, `onlineReady` stays false. Use `--watch` for subsequent rollouts.

Specify both context and namespace. The gateway takes `GATEWAY_RELEASE_NAMESPACE` from Pod `metadata.namespace`. The tool checks `GET /internal/release-target` before registration and uses `/internal/namespaces/{namespace}/releases` for registration and observation. Each request checks the namespace again. The payload contains `revision` and `version`. A missing or wrong identity stops registration and observation. Only standalone gateways with no namespace setting accept unscoped registration or status requests. `--watch` opens loopback port 18081 for DEV or 18082 for UAT to `service/publish-task-gateway-web-api:8081`, checks readiness, verifies the registration socket belongs to its kubectl process, registers, then observes until ready, paused or superseded. `--close-forward` opens the tunnel for registration alone. They are mutually exclusive. The wrapper closes its own tunnel on exit, failure or Ctrl+C. Interrupting observation does not cancel an upgrade. Stop on a busy port or wrong owner. Choose a free `--port` after confirming the target.

A plain invocation or `--reuse-forward` uses a caller-owned listener. They check the namespace and never stop the tunnel. The namespace alone cannot prove cluster identity. Verify the process, context, namespace, service and port yourself before use. Avoid these modes for registration if in doubt.

Record the full 40-character `revision`, `version`, returned `releaseId`, context and namespace. Each registration appends those fields to `registrations.jsonl` under `.release-evidence/` for DEV or `.release-evidence/uat/` for UAT. Use separate, private directories when overriding `--evidence`. The latest response and shell handle are `worker-release.json` and `release.env`. A saved URL cannot restore a closed tunnel. Keep credentials, raw logs, identities and browser details out of shared evidence. A retry with the exact same SHA and version returns the existing ID. A different version for that SHA returns HTTP 409.

### Observe, pause and recover

After a watch ends, start **one** foreground forward in a separate terminal. Confirm the bind succeeds. Match its port below, use the saved release ID and the running worker's `sessionId`, then Ctrl+C the foreground forward. These are read-only lookups.

```bash
# DEV
kubectl --context FBRDevAKSCluster --namespace dev port-forward --address 127.0.0.1 service/publish-task-gateway-web-api 18081:8081
# UAT
kubectl --context FBRDevAKSCluster --namespace uat port-forward --address 127.0.0.1 service/publish-task-gateway-web-api 18082:8081
```

```bash
# Set SAU_RELEASE_NAMESPACE=dev and FORWARD_PORT=18081, or uat and 18082.
export SAU_RELEASE_GATEWAY_URL="http://127.0.0.1:${FORWARD_PORT:?}"
python3 desktop/release.py status --namespace "${SAU_RELEASE_NAMESPACE:?}" --release-id "${RELEASE_ID:?}"
curl --noproxy '*' -fsS "$SAU_RELEASE_GATEWAY_URL/internal/sessions/${WORKER_SESSION_ID:?}" |
  jq '{mode,online,reportedAt,lastContactAt,release,cliRelease,preparedStarts,installation}'
```

1. Use the [desktop guides](../desktop/README.md) for independent roots, persistent configuration and the isolated profile check. A clean first installation can validate the first target. The gateway serializes assignments, preferring idle machines. The supervisor drains work, stages the pinned Git tree with the hashed dependency lock, verifies both packages, switches and validates a new worker session. Track each batch through `assigned`, `draining`, `staging`, `switched` and `ready`. Check `validationDeadline` and `replacementFor` if a node disconnects. The default disconnect window is 300 seconds.
2. Match `gatewayOrigin`, both versions, `revision`, `target` and worker session with the actual installation, gateway report and selected environment. Check provider and profile IDs locally in the report before binding. For a configured check, require a valid receipt for `checkWorkflowId`. With no configured or saved target, a worker can report `releaseCheckConfigured=false` and reach ready with `checkSkipped=true` and no workflow ID. Run the separate non-posting check in that case.
3. Require `presenceStatus=ready`, both online flags true and `workerConfirmed=true` for the target pair. Stop expansion on unknown or rebuilding presence, an expired heartbeat, an unexpected target, missing receipt, `pauseReason` or `superseded=true`. The online window defaults to 90 seconds. Wait for fresh reports and check the active session. A supervisor alone cannot prove worker readiness. Verify `onlineReady=true` and recheck offline machines when they return. For manual staging, drain and `disable` later installations before registration, then `enable` the next group only after these checks. There is no pause button in the watcher.
4. A confirmed defect pauses that revision. The release host can restore the previous pair when activation fails. After a confirmed switch, the previous directory may already be gone. Reposting an old superseded SHA only retrieves its old ID. To recover a verified, compatible pair, restore its desktop code, manifests and dependency lock in a **new reviewed commit**, register that full SHA in this environment and record its **new release ID**. Repeat the staged verification including a fresh session and check receipt. Stop if the previous software cannot resume current work, read local state or speak the gateway protocol. Reconcile uncertain outcomes by the original workflow ID without resubmitting.

### Release presence and recovery

Revision `0006_presence_epoch` records the current presence generation in the rollout schedule. A new binding or a return from offline also records a publication time on the installation row. A dispatcher that reads Redis before publication keeps the schedule pending. Redis mode stops updating the legacy contact columns on regular reports and discovery. The database-only local mode retains its own contact clocks.

Revision `0007_retire_bindings` records pending Redis invalidations in the same transaction as session replacement or revocation. A partial index lets startup and the shared schedule read detect interrupted invalidations. The Gateway clears a pending flag only after Redis accepts the retirement or sees a newer generation. After revocation, start a new Worker session and wait for its full report before expecting another assignment. A signed Supervisor discovery without the revoked session still leaves the installation blocked. A never-paired first installation can still discover its initial assignment.

Presence keys use `postiz:gateway:{digest}:presence:<type>`. The digest comes from `GATEWAY_REDIS_CHANNEL` by default. An explicit `GATEWAY_PRESENCE_NAMESPACE` changes only the digest and can keep a local test index stable while changing its notification channel. All Gateways sharing the same database must use the same namespace. Release inventory exposes `presenceStatus` (`ready`, `unknown`, or `rebuilding`). Each node exposes `online`, `lastContactAt`, `workerSessionId`, `workerOnline` and `workerLastContactAt`. A null online flag means evidence is insufficient. The two clocks advance independently on Supervisor discovery and Worker claims. Only a fresh report or accepted conditional heartbeat sets `workerConfirmed` for rollout. Polls and slot returns count as contact only. A paired installation needs a fresh confirmation and reliable presence for a new assignment and `onlineReady`. Revoked bindings stay blocked until a new Worker session reports. A past ready batch still needs a current Worker and CLI on the registered version, `preparedStarts=true` and check, upload-video and upload-note capabilities on the same platform. A degraded restart clears readiness until the pair recovers.

Redis needs access to server and statistics information for restart and eviction detection. Contact writes check index counts atomically. Fleet reads compare paged membership, contact stamps and snapshot confirmations. A lost index, a changed Redis process, an eviction or multiple missing bindings closes admission for new upgrade batches. The Gateway observes a complete online window from creation of the replacement index and checks current registrations before resuming. A second loss resets that window. Existing authorized batches still need PostgreSQL and fresh paired Worker evidence. Recovery accepts at most eight concurrent full reports per Gateway, one per device, and returns 503 with Retry-After for excess reports.

If only one Gateway loses Redis while committing a replacement, PostgreSQL immediately denies the previous session new grants. A still-connected peer may acknowledge a cached heartbeat until its next successful shared schedule refresh (normally due after ten seconds and triggered by a request). The refresh checks the durable generation before renewing contact. Inventory, window lists and authorization check the current database binding independently. A heartbeat acknowledgment never grants work or permission to install.

### Local V3 cutover and rollback

This historical schema drill is confined to disposable local fixtures. DEV and UAT desktop recovery uses the paired release procedure above and leaves the gateway schema unchanged.

Use disposable loopback services, signed synthetic clients, local pinned releases and the recording CLI in the [recovery drill](../.scratch/gateway-release-presence/recovery.md). Keep the old Gateway and desktop sources available offline. Stop introducing releases and new work during each database handoff. Record the active batch, validation deadline, claimant, grant, result deadline and latest acknowledged receipt. Leave time to renew existing leases. If the gap would exceed a confirmed grant, finish or stop the command first.

1. Drain and stop the old Gateways. Use the V3 binary to run `publish-task-gateway-web-api migrate`. Revision 0005 creates one global active slot. If it finds conflicting active batches, halt and reconcile them on the old version before retrying. Check that all historical and active batch IDs, phases and deadlines survived.
2. Start both V3 Gateways with the same **fresh** presence namespace and isolated auth prefix and channel. Keep the previous desktop release initially. Verify the original active assignment through signed discovery and the full report hint on the other Gateway. Do not mix Gateway versions against this schema.
3. Let genuine reports populate both online indexes. For an existing fleet allow at least one full online window. Compare `GET /internal/releases/{releaseId}` against the expected installations, current Worker IDs, session details and `GET /internal/browser-windows`. Hold expansion until `presenceStatus=ready` and those observations agree. Do not import inactive SQL contact timestamps. Repeated loss restarts the observation period.
4. Register the synthetic V3 revision through the private release endpoint. A returning old installation uses its original discovery loop until selected. Verify its paired replacement session, target, revision and validation evidence, then check steady heartbeat traffic and the absence of independent discovery on healthy idle machines. Resume the remaining workload only after the checks below.

For rollback, finish new-protocol validation first or return the Supervisor to the matching old version after safely draining its children. The 0004 Gateway rejects an explicit discovery `batchId`. Only carry an active batch across this boundary if its pinned release, phase and Supervisor are compatible with 0004. Preserve its ID and remaining time. Resolve pending scheduling work before discarding the V3 schedule.

Obtain current, signed **full reports** from continuing Workers and verify snapshot times while V3 still serves their requests. Stop both Gateways, then use the V3 binary to run `publish-task-gateway-web-api downgrade --revision 0004_live_session_commands`. Downgrade from Redis mode rebuilds the legacy contact clocks in the migration transaction using the last accepted full reports. In database-only mode, continuing sessions keep their last contact time. In both modes replaced and revoked Workers stay offline. A standalone Supervisor must rediscover. Recheck operator inventory, claimant, lease and batch with the old Gateway before resuming. An unchanged claim or an unknown outcome must never trigger another publish. Reconcile the original receipt with the original owner. When recreating the schedule, the generation update uses the PostgreSQL transaction ID so a retained Redis index from the same cluster cannot be mistaken for a fresh one. Allocate a new presence namespace when restoring to another cluster or from a database backup.

PostgreSQL connection failures and pool timeouts return 503 with `Retry-After`. Respect the delay. A lost connection can follow a committed transaction. Look up the original occurrence or release before retrying and retain its identity, deadline and receipts. A successful heartbeat alone never permits another start or extends a grant.

### When to pause the drill

Use aggregate request counts by route and response code, release and session views, the PostgreSQL schedule and pool observations, and Redis statistics. Keep credentials, headers and payloads out of logs.

| Pause expansion when | Check first |
| --- | --- |
| Healthy idle V3 desktops repeatedly discover revisions, or the ratio of forced full reports to scheduled confirmations stays elevated after recovery | Separate startup, active batches, old clients and real inventory changes. Inspect 409, 429 and 503 responses, authentication misses, current binding and snapshot sequences. |
| Installations and Workers diverge unexpectedly for a full window, or a device appears ready during an incomplete rebuild | Compare both online flags and the current session. Distinguish Supervisor-only activity, full capacity and drain. Inspect namespace, Redis restarts, rising `evicted_keys`, command failures and recurring rebuilds. |
| A qualified pending assignment stalls past the next valid heartbeat after summary expiry, a validation deadline lapses, or assignments overlap | Track the first observation of `pending` and changes to `sequence` in `desktop_release_schedule`. Check pause state, batch IDs, replacements, deadlines, subscriber recovery and explicit Supervisor renewals. Summary expiry defaults to 10 s and heartbeats to 30 s. |
| Pool queueing persists, leases cannot renew, or a previously eligible short-deadline task expires | Check pool occupancy during idle polls, lock waits, subscription loss, auth misses and report bursts. Verify the 5 s shared check with waiters, the 35 s horizon, capacity, Profile contention and the original database deadlines. Stop on unconfirmed lease expiry and preserve any late receipt. |
