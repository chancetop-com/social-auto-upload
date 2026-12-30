# Install and upgrade a desktop release (0-packaging source-pull + uv)

Managed desktops require Git, `uv`, read-only access to the `social-auto-upload` GitHub repository (via a read-only Deploy Key `SAU_GIT_SSH_KEY` or Fine-grained PAT `SAU_GITHUB_TOKEN`; when `SAU_REPO_URL` is unset and only `SAU_GITHUB_TOKEN` is set, the repository URL defaults to HTTPS), and PyPI/mirror access when third-party dependencies in `desktop/requirements.lock` change. Pure business-code commits hit the local `uv` cache and stage in seconds.

To refresh the dependency lock deliberately, export the standalone CLI's pins with `uv export --frozen --no-dev --no-emit-project --no-hashes --output-file cli-constraints.txt` and run `uv pip compile --no-config --python-version 3.11 --universal --generate-hashes --no-header --no-annotate -c cli-constraints.txt pyproject.toml cli-service/pyproject.toml -o desktop/requirements.lock`.

## Prerequisites: Git and uv

Operators install two tools, `git` and `uv`. On macOS, bootstrap and managed rollouts require a uv-managed interpreter in the selected Python directory (by default `state/uv-python`). On Windows the bootstrap runs `uv venv --python "${SAU_PYTHON_VERSION:-3.11}"`, and `uv` downloads a managed CPython into its own directory when no matching interpreter is present. Both projects declare `requires-python = ">=3.10,<3.13"`.

macOS:

```sh
xcode-select --install # if git is missing
curl -LsSf https://astral.sh/uv/install.sh | sh # or: brew install uv
git --version && uv --version
```

Windows (x64 only; `bootstrap.ps1` rejects a non-AMD64 CPU):

```powershell
winget install --id Git.Git -e
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex" # or: winget install --id=astral-sh.uv -e
git --version; uv --version # in a freshly opened shell
```

Neither PATH edit is required. The bootstraps resolve `uv` from `SAU_UV_BIN`, then `PATH`, then `~/.local/bin/uv` (`%USERPROFILE%\.local\bin\uv.exe` on Windows), `/opt/homebrew/bin/uv` and `/usr/local/bin/uv`; set `SAU_UV_BIN` for any other location. A freshly installed `uv` only reaches a newly opened terminal window.

macOS loads the installation’s settings with the system Perl before invoking uv. Windows uses `uv run --no-project --script bootstrap_env.py` to load them. A fresh install downloads Python from GitHub and dependencies from PyPI or the configured `SAU_PIP_INDEX_URL`. To preinstall macOS Python for offline use, set `UV_PYTHON_INSTALL_DIR` to the same directory the installation will use and run `uv python install --no-bin 3.11`.

## DEV and UAT releases

The desktop consists of one matched `sau` and `social-media-worker` pair. Register it separately from the four Web and gateway Jenkins jobs. A gateway image rollout preserves registration and the installed revision. Use the [registration and observation procedure](../gateway/README.md#managed-desktop-releases) from the repository root on the authorized release workstation. Use Bash with lsof and a verified cluster context. Supply the reviewed full 40-character SHA. Run only the command for this release.

```bash
# DEV
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace dev --ref "${DEV_SHA:?}" --watch
# UAT
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace uat --ref "${UAT_SHA:?}" --close-forward
```

For a first installation register with `--close-forward` before bootstrap. With no online installation, `--watch` cannot finish normally. The current tool checks the gateway Pod namespace before registration and on each scoped request. Verify the cluster and selected forward separately. Save `revision`, `version`, `releaseId`, context and namespace from the matching `registrations.jsonl`. DEV uses `.release-evidence/` and port 18081. UAT uses `.release-evidence/uat/` and port 18082. Only `--watch` or `--close-forward` creates a verified tunnel to port 8081 and closes it on exit. A caller-owned tunnel needs independent destination verification.

## Bootstrap and check

Use [macOS](macos.zh-CN.md) or [Windows](windows.zh-CN.md) instructions for the interactive browser user. Each environment needs its own root, private configuration, machine identity, account and browser profiles. Keep existing roots for already-installed desktops. Never copy state between roots. In each root provision the persistent settings privately under `state/.env` before the first start. The installation reads that file and the environment, with process settings taking precedence. It does not prompt for missing keys or write settings. The native login job does not inherit the terminal's complete environment. A missing gateway setting can fall back to DEV. **Set the exact URL in both the installation configuration and the bootstrap terminal.**

- Supply the matching `SAU_CLIENT_ID` and `SAU_CLIENT_SECRET` references and enable clock synchronization. Each installation generates a device UUID and exchanges it at `POST /session` for its own token. Preserve the private state directory during upgrades.
- Select `SAU_PROVIDERS=bitbrowser`, `adspower` or both separated by a comma. Provision the matching `BITBROWSER_API_KEY` or `ADSPOWER_API_KEY`. Their `*_API_BASE` settings accept loopback endpoints. The default capacity is one, adjustable via `WORKER_MAX_CONCURRENCY`.
- Select an authorized isolated window for `SAU_RELEASE_CHECK_PROVIDER`, `SAU_RELEASE_CHECK_PROFILE` and `SAU_RELEASE_CHECK_PLATFORM`. Confirm the target merchant, provider, profile ID and platform separately in its own Postiz workspace. Gateways do not share lease data. Two workers with access to the same Local API may see the same profiles. Never bind one window in both environments.
- On an explicitly authorized development installation, `SAU_DEV_CHROME_ALIASES` accepts exact comma-separated test aliases. An empty `SAU_PROVIDERS` disables managed providers. An empty alias list retires the development aliases.

### DEV

```sh
export SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-dev.net
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-dev"
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" status
"$INSTALL_ROOT/cli-service" check --provider bitbrowser --profile-id "${DEV_WINDOW_ID:?}" --platform tiktok
```

```powershell
$env:SAU_GATEWAY_URL = 'https://publish-task-gateway-web-api.connexup-dev.net'
$InstallRoot = Join-Path $env:LOCALAPPDATA 'social-auto-upload-dev'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
$Ctl = Join-Path $InstallRoot 'cli-service.cmd'
& $Ctl status
& $Ctl check --provider bitbrowser --profile-id $DevWindowId --platform tiktok
```

### UAT

```sh
export SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-uat.net
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-uat"
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" status
"$INSTALL_ROOT/cli-service" check --provider bitbrowser --profile-id "${UAT_WINDOW_ID:?}" --platform tiktok
```

```powershell
$env:SAU_GATEWAY_URL = 'https://publish-task-gateway-web-api.connexup-uat.net'
$InstallRoot = Join-Path $env:LOCALAPPDATA 'social-auto-upload-uat'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
$Ctl = Join-Path $InstallRoot 'cli-service.cmd'
& $Ctl status
& $Ctl check --provider bitbrowser --profile-id $UatWindowId --platform tiktok
```

### Verify and restore

The stable launcher runs the installed interpreter in `program/runtime/bin/python` or `program\runtime\Scripts\python.exe`. CLI data stays under `state/cli`. For a separate clean-root pinned check use `./desktop/bootstrap.sh "$REVISION" "$INSTALL_ROOT"` or `& .\desktop\bootstrap.ps1 -Revision $Revision -InstallRoot $InstallRoot`. Normal pinned installation refuses to overwrite a different revision. A modern occupied root reuses its worker on approved bootstrap. Legacy installations may require `--migrate --approved` or `-Migrate -Approved`. Preserve state and use managed batches for normal upgrades.

Compare `status` with the [private gateway lookup](../gateway/README.md#observe-pause-and-recover). The live process reports `gatewayOrigin`, the probed `cliRelease` and `sessionId`. Verify the origin, full `revision`, paired versions, matching `mode=worker` session, fresh contact and visible provider/profile at that exact gateway. Check again after login. The self-check uses a separate session, performs no upload or publish and must return `cloudConnected=true`, `profileVisible=true`, `cliInvoked=true` and `platformLogin="valid"`. Investigate Local API availability, visibility and login challenges before continuing.

The gateway assigns one machine at a time. Drain and `disable` later groups before registering if a manual hold is needed. Check `presenceStatus=ready`, `online=true`, `workerOnline=true`, `workerConfirmed=true` from a fresh report or accepted heartbeat, new worker session and the ready batch's check receipt before `enable` on the next group. A stale heartbeat, rebuilding index, missing receipt, `pauseReason` or unexpected destination requires a pause. A watcher exit cannot prove all machines are ready. For `checkSkipped=true` run and verify the separate check.

An activation failure can restore the previous local pair. After confirmation, recover a verified compatible prior pair using a **new reviewed commit** with its earlier desktop tree and dependency lock. Register that new SHA in the same environment and save the new `releaseId`. An old superseded SHA only retrieves the original record. Recheck the target, installed pair, fresh session and check receipt. If compatibility is unknown, preserve the installation and stop. Reconcile outstanding receipts by original workflow ID without resubmitting.

## Worker polling

The worker reports as soon as it has an initial snapshot. Regular heartbeats use a
fixed slot in each UTC interval, based on the installation's machine ID. Outside an
installation the worker uses its configured device ID or a temporary ID for the
life of the process. Changes and reconnects send fresh reports without shifting
that slot. A matching report accepted within the last second can cover one nearby
heartbeat if the next report will still fall within the 60-second local validity
window. A wake from sleep sends one current snapshot for missed intervals.

All six settings are optional and use positive whole seconds. For persistent settings,
edit `<install root>/state/.env` and restart the worker. An environment override on
`start`, `enable` or `restart` takes precedence for the supervisor that command launches.
Only the six timing settings are forwarded to the native login job. A later login or
restart without those overrides uses the normal service environment and file again.
Use `restart` to change a running supervisor.

| Setting | Default (s) | Purpose |
| --- | ---: | --- |
| `WORKER_CLAIM_WAIT_SECONDS` | 25–30 | Each normal claim picks a random whole-second wait in this range. Set 1–30 to use a fixed wait. Self-checks always use 5 seconds. |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | 30 | Confirm the current snapshot every 1–59 seconds. Keep below the Gateway online window (default 90 seconds). |
| `WORKER_PROFILE_SYNC_INTERVAL_SECONDS` | 60 | Refresh each healthy provider's window list. New or removed profiles may take one interval to appear. |
| `WORKER_RETRY_INITIAL_SECONDS` | 2 | Initial retry ceiling after a failed poll or probe. |
| `WORKER_RETRY_MAX_SECONDS` | 60 | Maximum local retry ceiling for Gateway reporting and claiming. |
| `WORKER_PROVIDER_RETRY_MAX_SECONDS` | 30 | Maximum delay for each unavailable browser provider and the paired CLI version check. |

The Worker starts with a full report. After the Gateway acknowledges its sequence
and enables heartbeats, an unchanged, fresh snapshot with no pending capacity
changes uses `/session/heartbeat`. HTTP 409 triggers a full report of the latest
state. Changes, reconnection and preflight checks also send full reports.

Both retry limits must be at least the initial ceiling. Consecutive failures double the
ceiling up to the limit. Browser probes and CLI pairing wait a random 80–100% of their
ceiling. A healthy provider with zero profiles follows the normal sync interval.

For temporary claim failures the worker draws a uniform delay from zero to the current
ceiling (2, 4, 8, 16, 32, then 60 seconds by default). Retries continue at the capped
ceiling until a valid claim response, including an empty one, resets this sequence.
A malformed lease stays on the claim retry schedule. A recovery report must
receive its matching session ID or sequence, with all supplied echoes matching.
On HTTP 429 or 503 a valid `Retry-After` in seconds or HTTP date sets a minimum wait
even beyond the local ceiling. The worker adds 0.1–1 second of jitter to the longer wait.

After a claim returns HTTP 401 the worker tries to authenticate once. Another 401, or
HTTP 400, 403 or 422, pauses identical claims and writes the status to `state/worker.log`.
Check the Gateway URL, credentials and claim settings. Restart after correcting the
installed configuration. Pending commands can still renew leases and return receipts.

The Supervisor uses the same retry ceilings for release discovery and progress.
An HTTP 429 or 503 with `Retry-After` delays both requests even if a new upgrade
hint arrives. On HTTP 401 the Supervisor exchanges its token once. A second 401,
or a 400, 403 or 422, pauses release requests until corrective restart.

The worker keeps one claim open while it has capacity. An empty response starts
the next claim immediately. During stop or upgrade, the worker withdraws capacity
and waits for the outstanding response, which may carry a committed task.
The HTTP timeout remains 40 seconds.

The Worker measures lease time from the start of the claim request using the
difference between the Gateway’s `claimedAt` and the latest confirmed expiry.
The Gateway credits time spent waiting before the successful check. The
transaction and response still consume lease time. With an older Gateway,
the Worker can derive a conservative wait from its previous acknowledged
report and the server's `lastContactAt`. If both timing hints are missing,
the whole request counts against the lease. A backward wall clock adjustment
cannot extend a grant. A forward jump can end it early.
A leased CLI also enforces this deadline independently if the Worker exits,
including when launched via `SAU_CLI_PATH` or outside an installation. An
interrupted publish remains subject to the original receipt and reconciliation rules.

Each provider refreshes independently. A claim failure backs off the next claim while
heartbeats and provider timers continue. On reconnect the worker rechecks previously
available providers before advertising their profiles again. Offline providers keep
their retry deadlines. Availability and capacity changes trigger a session update.
After each media download, including a revised manifest, the worker rechecks the target
provider and sends the updated inventory before requesting permission to start.
When the Gateway acknowledges `reportSequence`, this report takes priority over
a pending periodic heartbeat. Older Gateways receive reports serially. Upgrade
all Gateway instances before rolling out the worker. An already claimed
task waits for its own provider if a reconnect check is in progress. Polling
recovery never replays a publication.

## Installed control interface

Use the stable launcher under the install root (`cli-service.cmd` on Windows). Run `status` for JSON containing `revision`, `release`, `running`, `enabled`, `claimReady`, `activeCount`, `capacity`, `sessionId`, `lastExit` and `nextAttempt`. Exit and retry timestamps are Unix seconds. `pid` identifies the supervisor and `workerPid` its current claiming process.

For a managed switch, wait for `stop` to exit successfully before replacing the program. An outstanding poll can already own a claim. The worker withdraws advertised slots, finishes that work, attempts its result and waits for any identifiable surviving command. After validating the new program, `start` resumes an enabled install. A normal stop preserves login registration. `disable` persists across login and reboot; `enable` registers and starts immediately. `restart --force` targets this installation's processes and leaves an unconfirmed occurrence with its original Gateway deadline.

## Bind or unbind a browser profile (operator)

`desktop/bindings.py` calls the Postiz admin routes that create and retire browser profile bindings. Only a platform-operator (`isSuperAdmin`) session is accepted, and the organization must be enabled for the merchant first. `--profile` is the provider profile ID the desktop already reports through `POST /session/report`; compare `cli-service status` with the Gateway `GET /internal/sessions/{sessionId}` report, because the admin API accepts an unknown profile and nothing would ever claim it.

```sh
# Set POSTIZ_ORIGIN to https://postiz.connexup-dev.net or https://postiz.connexup-uat.net for this installation.
# session: --session-file, $POSTIZ_SESSION_FILE, or $POSTIZ_SESSION (the JWT)
python3 desktop/bindings.py bind --url "${POSTIZ_ORIGIN:?}" --org "$ORG" --merchant "$MERCHANT" \
 --profile "$WINDOW_ID" --name "品牌运营" --enable-org # prompts for platforms
python3 desktop/bindings.py bind --url "${POSTIZ_ORIGIN:?}" --org "$ORG" --merchant "$MERCHANT" \
 --profile "$WINDOW_ID" --name "品牌运营" --platforms tiktok,instagram
python3 desktop/bindings.py unbind --url "${POSTIZ_ORIGIN:?}" --org "$ORG" --binding-id "$BINDING_ID"
python3 desktop/bindings.py disable --url "${POSTIZ_ORIGIN:?}" --org "$ORG" --merchant "$MERCHANT"
```

The command checks the returned organization, provider, profile and active state. If any differ, stop and reconcile the target and binding before retrying. The API may already have applied the request.

The prompt lists `tiktok`, `instagram`, `rednote` and `xiaohongshu`. Indices and names are both accepted. A repeated `bind` only renames the binding, a platform omitted from `--platforms` is retired, and `unbind` retires every channel of the binding at once. Occurrences that have not started fail with a revocation reason. An upload already started runs to completion. Use `--dry-run` to print the requests without sending them.

## Local verification

Run the desktop drills on macOS only. Use isolated loopback PostgreSQL and Redis in each environment. Set `GATEWAY_TEST_DATABASE_URL` and `GATEWAY_TEST_REDIS_URL` for the DEV fixture, and `GATEWAY_TEST_UAT_DATABASE_URL` and `GATEWAY_TEST_UAT_REDIS_URL` for the distinct UAT fixture. With the gateway and worker test dependencies installed, run the following from the repository root.

```sh
PYTHONPATH=cli-service:gateway:. python3 -m pytest -q -rs desktop/tests/test_register_release.py desktop/tests/test_bindings.py
PYTHONPATH=cli-service:gateway:. python3 -m pytest -q -rs gateway/tests/test_desktop_environments.py gateway/tests/test_release_presence.py gateway/tests/test_release_schedule.py
```

Set `REGISTER_RELEASE_SCRIPT` to the Home forwarding script to repeat the registration contract through that entry point. The dual fixture uses the real installer, supervisor, worker and gateway. It substitutes local Git, package installation, native login and browser CLI actions. Review Windows commands and paths statically. Windows execution is outside this macOS check.

On an ARM64 or Intel Mac, set `SAU_TEST_DESKTOP_REVISION` to a 40-character commit SHA and run the Gateway process fixture from [the Gateway README](../gateway/README.md). With `SAU_TEST_PAIRED_CHECK=1`, `python -m pytest -q gateway/tests/test_paired_check.py` exercises two temporary browser users, default and space-containing roots, two installations per root, the actual private CLI, capacity and receipts through PostgreSQL, a local TLS Gateway and an offline provider/browser fixture. The fixture builds the selected revision with the same Git/uv bootstrap used in production. It stubs login registration and browser-app launch at the native command boundary. Its separate account lookup for the browser-sharing lock points to the synthetic user.
