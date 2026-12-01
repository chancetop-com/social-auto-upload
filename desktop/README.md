# Install and upgrade a desktop release (0-packaging source-pull + uv)

Managed desktops require Git, `uv`, read-only access to the `social-auto-upload` GitHub repository (via a read-only Deploy Key `SAU_GIT_SSH_KEY` or Fine-grained PAT `SAU_GITHUB_TOKEN`; when `SAU_REPO_URL` is unset and only `SAU_GITHUB_TOKEN` is set, the repository URL defaults to HTTPS), and PyPI/mirror access when third-party dependencies in `desktop/requirements.lock` change. Pure business-code commits hit the local `uv` cache and stage in seconds.

To refresh the dependency lock deliberately, export the standalone CLI's pins with `uv export --frozen --no-dev --no-emit-project --no-hashes --output-file cli-constraints.txt` and run `uv pip compile --no-config --python-version 3.11 --universal --generate-hashes --no-header --no-annotate -c cli-constraints.txt pyproject.toml cli-service/pyproject.toml -o desktop/requirements.lock`.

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

Set `SAU_CLIENT_ID` (shared client UUID) and `SAU_CLIENT_SECRET` (shared Base64 signing key) on `cli-service`. Each desktop automatically generates a unique `state/machine-id` UUID and exchanges it at `POST /session` for a non-expiring `x-session-token` stored in `state/session-token`. On every start the worker sends the stored token with `{device_id, version}` so the Gateway refreshes it, replacing the local copy if the Gateway issues a new one. To rotate the shared key, update `GATEWAY_AUTH_SECRET_KEY` and run `cli-service restart` with the new key. The gateway checks signed requests against its clock, so enable automatic time synchronization. Select `SAU_PROVIDERS=bitbrowser`, `adspower`, or `bitbrowser,adspower`. The installer infers selected providers from the supplied keys when this variable is absent and defaults to BitBrowser on a new machine. Set each selected provider's `BITBROWSER_API_KEY` or `ADSPOWER_API_KEY`, or enter the missing key at the local non-echoing prompt. The corresponding `*_API_BASE` variables select a loopback URL. Use `WORKER_MAX_CONCURRENCY` to override the default capacity of one. `SAU_GATEWAY_URL` defaults to `https://publish-task-gateway-web-api.connexup-dev.net`. An explicit gateway URL, selected providers, local keys and capacity are saved in the private install state and reused across bootstrap. The service environment takes precedence on startup.

For an explicitly authorized development profile, set `SAU_DEV_CHROME_ALIASES` to the exact comma-separated test account aliases used by Postiz. Bootstrap saves the aliases for the next login. A fresh Chrome-only installation can omit managed provider keys. On an existing installation, set `SAU_PROVIDERS` to an empty string to explicitly deselect previously configured managed providers. Set `SAU_DEV_CHROME_ALIASES` to an empty string to retire the aliases.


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

Omit the installation-root argument for `~/Library/Application Support/social-auto-upload` or `%LOCALAPPDATA%\social-auto-upload`. Both commands accept a root containing spaces. The stable launcher runs `program/runtime/bin/python` or `program\runtime\Scripts\python.exe` and invokes the installed CLI module by its private interpreter. The application writes CLI data under `state/cli`. It keeps operator-installed CLI executables and their data separate. Repeating `--approved` bootstrap for a modern installation reuses its worker, while legacy pre-session-token installs (or explicit `--migrate` / `-Migrate`) drain the old worker, preserve `state/`, exchange `x-session-token`, and switch atomically. A user-level OS lock prevents claiming from two install roots. Non-migrating pinned bootstrap rejects an occupied root containing a different revision. The managed upgrade flow owns routine release switches.

A successful bootstrap prints its install root and supervisor PID. See the [Windows](windows.zh-CN.md) and [macOS](macos.zh-CN.md) operator guides for login setup and maintenance. The self-check prints the Gateway occurrence, the selected profile and the receipt. A valid session reports `cloudConnected=true`, `profileVisible=true`, `cliInvoked=true` and `platformLogin="valid"`. An unavailable Local API prints the selected provider name on standard error. A hidden profile reports no CLI invocation. A login challenge reports `platformLogin="login-required"`. The self-check has no publish step.

## Installed control interface

Use the stable launcher under the install root (`cli-service.cmd` on Windows). Run `status` for JSON containing `revision`, `release`, `running`, `enabled`, `claimReady`, `activeCount`, `capacity`, `sessionId`, `lastExit` and `nextAttempt`. Exit and retry timestamps are Unix seconds. `pid` identifies the supervisor and `workerPid` its current claiming process.

For a managed switch, wait for `stop` to exit successfully before replacing the program. An outstanding poll can already own a claim. The worker withdraws advertised slots, finishes that work, attempts its result and waits for any identifiable surviving command. After validating the new program, `start` resumes an enabled install. A normal stop preserves login registration. `disable` persists across login and reboot; `enable` registers and starts immediately. `restart --force` targets this installation's processes and leaves an unconfirmed occurrence with its original Gateway deadline.

## Local verification

Run `PYTHONPATH=cli-service python -m pytest -q desktop/tests cli-service/tests`. Set `SAU_TEST_PWSH` to a portable PowerShell executable if PowerShell is outside PATH. The Windows fixtures run the actual PowerShell Git/uv staging and root selection with synthetic Windows files. A Windows native runtime and interactive user session are required for a field install.

On an ARM64 or Intel Mac, set `SAU_TEST_DESKTOP_REVISION` to a 40-character commit SHA and run the Gateway process fixture from [the Gateway README](../gateway/README.md). With `SAU_TEST_PAIRED_CHECK=1`, `python -m pytest -q gateway/tests/test_paired_check.py` exercises two temporary browser users, default and space-containing roots, two installations per root, the actual private CLI, capacity and receipts through PostgreSQL, a local TLS Gateway and an offline provider/browser fixture. The fixture builds the selected revision with the same Git/uv bootstrap used in production. It stubs login registration and browser-app launch at the native command boundary. Its separate account lookup for the browser-sharing lock points to the synthetic user.
