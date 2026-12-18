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

```sh
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
# or pin an explicit 40-char commit SHA:
./desktop/bootstrap.sh "$REVISION" "$INSTALL_ROOT"
```

```powershell
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
# or pin an explicit 40-char commit SHA:
& .\desktop\bootstrap.ps1 -Revision $Revision -InstallRoot $InstallRoot
```

The stable launcher runs `program/runtime/bin/python` (macOS) or `program\runtime\Scripts\python.exe` (Windows) inside an isolated `uv` virtual environment and invokes `sau_worker.desktop`. Git credentials (`SAU_GITHUB_TOKEN`, `SAU_GIT_SSH_KEY`, `SAU_REPO_URL`) are stripped before launching browser/CLI child processes.

## Bootstrap and check

Set `SAU_CLIENT_ID` (shared client UUID) and `SAU_CLIENT_SECRET` (shared Base64 signing key) on `cli-service`. Each desktop automatically generates a unique `state/machine-id` UUID and exchanges it at `POST /session` for a non-expiring `x-session-token` stored in `state/session-token`. On every start the worker sends the stored token with `{device_id, version}` so the Gateway refreshes it, replacing the local copy if the Gateway issues a new one. To rotate the shared key, update `GATEWAY_AUTH_SECRET_KEY` and run `cli-service restart` with the new key. The gateway checks signed requests against its clock, so enable automatic time synchronization. Select `SAU_PROVIDERS=bitbrowser`, `adspower`, or `bitbrowser,adspower`. The installer infers selected providers from the supplied keys when this variable is absent and defaults to BitBrowser on a new machine. Set each selected provider's `BITBROWSER_API_KEY` or `ADSPOWER_API_KEY` in the process environment or `<install root>/state/.env`; the installer only reads configuration and never writes it, so a missing key fails bootstrap with the variable name and the expected file. The corresponding `*_API_BASE` variables select a loopback URL. Use `WORKER_MAX_CONCURRENCY` to override the default capacity of one. `SAU_GATEWAY_URL` defaults to `https://publish-task-gateway-web-api.connexup-dev.net`. Configuration is read from `state/.env` and the process environment on every start, and the process environment takes precedence.

For an explicitly authorized development profile, set `SAU_DEV_CHROME_ALIASES` to the exact comma-separated test account aliases used by Postiz. Set it in the process environment or `<install root>/state/.env`; it is read on every start. A fresh Chrome-only installation can omit managed provider keys. On an existing installation, set `SAU_PROVIDERS` to an empty string to explicitly deselect previously configured managed providers. Set `SAU_DEV_CHROME_ALIASES` to an empty string to retire the aliases.


```sh
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
# migrate an existing pre-session-token installation while preserving state/:
./desktop/bootstrap.sh --migrate --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" check --provider bitbrowser --profile-id "$WINDOW_ID" --platform tiktok
```

```powershell
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
# migrate an existing pre-session-token installation while preserving state\:
& .\desktop\bootstrap.ps1 -Approved -Migrate -InstallRoot $InstallRoot
& (Join-Path $InstallRoot 'cli-service.cmd') check --provider bitbrowser --profile-id $WindowId --platform tiktok
```

Omit the installation-root argument for `~/Library/Application Support/social-auto-upload` or `%LOCALAPPDATA%\social-auto-upload`. Both commands accept a root containing spaces. The stable launcher runs `program/runtime/bin/python` or `program\runtime\Scripts\python.exe` and invokes the installed CLI module by its private interpreter. The application writes CLI data under `state/cli`. It keeps operator-installed CLI executables and their data separate. Repeating `--approved` bootstrap for a modern installation reuses its worker, while legacy pre-session-token installs (or explicit `--migrate` / `-Migrate`) drain the old worker, preserve `state/`, exchange `x-session-token`, and switch atomically. Non-migrating pinned bootstrap rejects an occupied root containing a different revision. The managed upgrade flow owns routine release switches.

For QA and UAT on the same desktop, install each worker in its own root and manage it with that root’s launcher. Each root runs one claiming worker. Set `SAU_GATEWAY_URL` for each installation. Two roots can also connect to the same Gateway.

Every macOS installation runs a signed app from its own `launcher/` directory. Its logs, state and default uv downloads stay under the selected root. macOS keeps the login registration in the user’s LaunchAgents directory. On removable volumes grant the app access when prompted. See the [macOS login instructions](macos.zh-CN.md#macos-启动应用与可移动卷) for migration, permission recovery and login verification.

Bind QA and UAT to separate browser profiles and test accounts. When both workers use the same browser provider credentials and Local API, they report the same visible profiles. Each Gateway tracks profile leases in its own database, so two environments can assign work to the same profile if both bind it.

A successful bootstrap prints its install root and supervisor PID. See the [Windows](windows.zh-CN.md) and [macOS](macos.zh-CN.md) operator guides for login setup and maintenance. The self-check prints the Gateway occurrence, the selected profile and the receipt. A valid session reports `cloudConnected=true`, `profileVisible=true`, `cliInvoked=true` and `platformLogin="valid"`. An unavailable Local API prints the selected provider name on standard error. A hidden profile reports no CLI invocation. A login challenge reports `platformLogin="login-required"`. The self-check has no publish step.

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
# session: --session-file, $POSTIZ_SESSION_FILE, or $POSTIZ_SESSION (the JWT)
python3 desktop/bindings.py bind --org "$ORG" --merchant "$MERCHANT" \
 --profile "$WINDOW_ID" --name "品牌运营" --enable-org # prompts for platforms
python3 desktop/bindings.py bind --org "$ORG" --merchant "$MERCHANT" \
 --profile "$WINDOW_ID" --name "品牌运营" --platforms tiktok,instagram
python3 desktop/bindings.py unbind --org "$ORG" --binding-id "$BINDING_ID"
python3 desktop/bindings.py disable --org "$ORG" --merchant "$MERCHANT"
```

The prompt lists `tiktok`, `instagram`, `rednote` and `xiaohongshu`; indices and names are both accepted. A repeated `bind` only renames the binding, a platform omitted from `--platforms` is retired, and `unbind` retires every channel of the binding at once. Occurrences that have not started fail with a revocation reason; an upload already started runs to completion. Use `--dry-run` to print the requests without sending them.

## Local verification

Run `PYTHONPATH=cli-service python -m pytest -q desktop/tests cli-service/tests`. Set `SAU_TEST_PWSH` to a portable PowerShell executable if PowerShell is outside PATH. The Windows fixtures run the actual PowerShell Git/uv staging and root selection with synthetic Windows files. A Windows native runtime and interactive user session are required for a field install.

On an ARM64 or Intel Mac, set `SAU_TEST_DESKTOP_REVISION` to a 40-character commit SHA and run the Gateway process fixture from [the Gateway README](../gateway/README.md). With `SAU_TEST_PAIRED_CHECK=1`, `python -m pytest -q gateway/tests/test_paired_check.py` exercises two temporary browser users, default and space-containing roots, two installations per root, the actual private CLI, capacity and receipts through PostgreSQL, a local TLS Gateway and an offline provider/browser fixture. The fixture builds the selected revision with the same Git/uv bootstrap used in production. It stubs login registration and browser-app launch at the native command boundary. Its separate account lookup for the browser-sharing lock points to the synthetic user.
