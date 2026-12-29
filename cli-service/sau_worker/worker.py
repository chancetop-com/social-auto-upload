import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
import os
import re
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

from . import __version__
from .auth import GatewayAuth
from .children import Children, Deadline
from .gateway_retry import GATEWAY_TIMEOUT, GatewayRetry
from .heartbeat import Heartbeat
from .state import lock, read, write
from .rollout import installation
from .instagram_events import instagram_command
from .publish import receipt as publish_receipt
from .platforms import PUBLISH_CAPABILITIES, publish_args
from .leases import command_lease, current_grant, expiry, lease_valid, local_close_marker, validate_lease
from .maintenance import daily_cleanup
from .media import predownload_args
from .polling import STATUS_EXPIRY_SECONDS, Polling, Retry, wait_for_change
from .providers import DEFAULT_BASES, ProviderProbe


PLATFORMS = ("rednote", "xiaohongshu", "tiktok", "instagram")
CAPABILITIES = [{"platform": platform, "action": "check"} for platform in PLATFORMS]
DEFAULT_GATEWAY = "https://publish-task-gateway-web-api.connexup-dev.net"


async def _once(operation, *args):
    return await operation(*args)


def claim_may_have_committed(error):
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.is_server_error
    return not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def pending_batch(reply):
    if reply.get("upgradePending") is True and isinstance(reply.get("batchId"), str):
        try:
            return str(UUID(reply["batchId"]))
        except ValueError:
            return None


def endpoint(value, *, local=False):
    parts = urlsplit(value)
    loopback = parts.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment
            or parts.scheme not in {"https", "http"} or (parts.scheme == "http" and not loopback)
            or (local and not loopback)):
        raise ValueError("Use HTTPS for the Gateway and a loopback address for each Local API")
    return value.rstrip("/")


@dataclass
class Settings:
    gateway: str
    auth: GatewayAuth
    cli: tuple[str, ...]
    capacity: int
    providers: dict[str, tuple[str, str]] = field(repr=False)
    dev_aliases: tuple[str, ...] = ()
    polling: Polling = field(default_factory=Polling)

    @classmethod
    def from_env(cls, env):
        auth = GatewayAuth.from_env(env)
        cli_path = env.get("SAU_CLI_PATH")
        python = env.get("SAU_CLI_PYTHON", sys.executable)
        cli = (cli_path,) if cli_path else (python, "-I", "-X", "utf8", "-m", "sau_cli")
        if not Path(cli[0]).is_absolute():
            raise ValueError("The paired CLI path must be absolute")
        capacity = int(env.get("WORKER_MAX_CONCURRENCY", 1))
        if capacity < 1:
            raise ValueError("WORKER_MAX_CONCURRENCY must be positive")
        configured = [p for p in DEFAULT_BASES if env.get(p.upper() + "_API_KEY")]
        if "SAU_PROVIDERS" in env:
            configured = [name.strip() for name in env["SAU_PROVIDERS"].split(",") if name.strip()]
        providers = {}
        for name in configured:
            if name not in DEFAULT_BASES:
                raise ValueError("Unknown provider in SAU_PROVIDERS")
            base = endpoint(env.get(name.upper() + "_API_BASE", DEFAULT_BASES[name]), local=True)
            providers[name] = (base, env.get(name.upper() + "_API_KEY", ""))
        aliases = tuple(dict.fromkeys(alias.strip() for alias in env.get("SAU_DEV_CHROME_ALIASES", "").split(",")
                                     if alias.strip()))
        return cls(endpoint(env.get("SAU_GATEWAY_URL", DEFAULT_GATEWAY)), auth, cli, capacity,
                   providers, aliases, Polling.from_env(env))


class Worker:
    def __init__(self, settings, client, *, self_check=False):
        self.settings = settings
        self.client = client
        self.self_check = self_check
        self.session_id = str(uuid4())
        self.active = set()
        self.starting = {}
        self.cli_release = None
        self.connected = False
        self.report_lock = asyncio.Lock()
        self.report_sequence = 0
        self.snapshot_version = None
        self.heartbeat_seq = 0
        self.ordered_reports = False
        self.capacity_dirty = False
        self.last_report = None
        self.confirmed_at = None
        self.report_clock = None
        self.last_hint = None
        self.changed = asyncio.Event()
        self.claim_wakeup = asyncio.Event()
        self.claim_blocked = False
        self.continuous_polling_active = False
        self.heartbeat_request = None
        self.report_failure = None
        self.probes = {name: ProviderProbe(client, name, connection, settings.polling, self.changed)
                       for name, connection in settings.providers.items()}
        root = os.environ.get("SAU_INSTALL_ROOT")
        self.state = Path(root) / "state" if root else None
        self.installation = installation(Path(root)) if self.state else None
        if self.installation:
            settings.auth.device_id = self.installation["machineId"]
            settings.auth.state_dir = self.state
        self.heartbeat = Heartbeat(settings.auth.device_id, settings.polling.heartbeat_interval)
        self.generation = os.environ.get("SAU_WORKER_GENERATION")
        self.children = Children(self.state) if self.state else None

    @property
    def draining(self):
        if not self.generation:
            return False
        from .supervisor import ending
        return ending(self.state, self.generation) or (
            not self.self_check and self.upgrade.get("step") in ("draining", "staging", "returning"))

    @property
    def upgrade(self):
        return read(self.state / "upgrade.json") if self.installation else {}

    @property
    def free_slots(self):
        if self.draining or (not self.self_check and self.upgrade):
            return 0
        occupied = self.children.count(excluding=self.session_id) if self.children else 0
        return max(0, self.settings.capacity - len(self.active) - occupied)

    @property
    def providers(self):
        entries = [probe.entry for probe in self.probes.values() if probe.entry is not None]
        if self.settings.dev_aliases:
            entries.append({"provider": "local-chrome", "available": True,
                            "profiles": [{"profileId": alias, "name": alias}
                                         for alias in self.settings.dev_aliases]})
        return entries

    @property
    def fresh(self):
        return (self.confirmed_at is not None
                and self.confirmed_at.after(STATUS_EXPIRY_SECONDS).remaining() > 0)

    @property
    def awaiting_upgrade(self):
        return self.installation and not self.self_check and (self.state / "upgrade-hint.json").exists()

    @property
    def ready(self):
        return (self.connected and self.fresh and not self.claim_blocked and self.paired and self.free_slots > 0
                and not self.awaiting_upgrade
                and self.last_report is not None and self.last_report["cliRelease"] == self.cli_release
                and self.last_report["providers"] == self.providers
                and any(p["available"] and p["profiles"] for p in self.providers))

    def save_status(self):
        if self.generation and not self.self_check:
            # Report the running process' origin, never a path or the status caller's settings.
            address = urlsplit(self.settings.gateway)
            write(self.state / "worker.json", {"sessionId": self.session_id, "pid": os.getpid(),
                  "gatewayOrigin": f"{address.scheme}://{address.netloc}", "cliRelease": self.cli_release,
                  "claimReady": bool(self.ready), "capacity": self.settings.capacity,
                  "active": len(self.active), "updatedAt": self.confirmed_at.wall if self.confirmed_at else 0})

    async def _wait_for_drain(self):
        while not self.draining:
            await asyncio.sleep(.1)

    async def pause(self, seconds):
        until = time.monotonic() + seconds
        while not self.draining and time.monotonic() < until:
            await asyncio.sleep(min(.25, max(0, until - time.monotonic())))
        return not self.draining

    @property
    def paired(self):
        return self.cli_release == __version__

    def release_check_target(self):
        saved = read(self.state / "release-check-target.json")
        provider = os.environ.get("SAU_RELEASE_CHECK_PROVIDER") or saved.get("provider")
        profile = os.environ.get("SAU_RELEASE_CHECK_PROFILE") or saved.get("profile")
        platform = os.environ.get("SAU_RELEASE_CHECK_PLATFORM") or saved.get("platform")
        return (provider, profile, platform) if provider and profile and platform else None

    async def post(self, path, body):
        result, _ = await self._post_response(path, body)
        return result

    async def _post_response(self, path, body):
        response = await self.client.post(self.settings.gateway + path, json=body,
                                          auth=self.settings.auth, follow_redirects=False, timeout=GATEWAY_TIMEOUT)
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as exc:
            raise httpx.RemoteProtocolError("Gateway returned invalid JSON", request=response.request) from exc
        if not isinstance(body, dict):
            raise httpx.RemoteProtocolError("Gateway returned an invalid object", request=response.request)
        return body, response.headers

    def command(self, args, provider=None, timeout=120, on_processing=None):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GATEWAY_", "SAU_CLIENT_", "SAU_DESKTOP_", "SAU_BOOTSTRAP_"))
            and key not in ("SAU_GITHUB_TOKEN", "SAU_GIT_SSH_KEY", "SAU_REPO_URL", "SAU_SESSION_TOKEN", "SAU_DEVICE_ID")
        }
        env.pop("SAU_WINDOW_CLOSED_FILE", None)
        if provider == "local-chrome" and (marker := local_close_marker.get()):
            env["SAU_WINDOW_CLOSED_FILE"] = str(marker)
        env["PYTHONIOENCODING"] = "utf-8"
        # The paired CLI must not reload credentials filtered out above.
        env["PYTHON_DOTENV_DISABLED"] = "1"
        for key in ("MLX_API_TOKEN",
                    "ADSPOWER_API_KEY", "BITBROWSER_API_KEY", "ADSPOWER_API_BASE", "BITBROWSER_API_BASE"):
            env.pop(key, None)
        if provider and provider != "local-chrome":
            base, key = self.settings.providers[provider]
            env.update({provider.upper() + "_API_KEY": key, provider.upper() + "_API_BASE": base})
        env.pop("SAU_EVENT_NONCE", None)
        if on_processing:
            env["SAU_EVENT_NONCE"] = uuid4().hex
        with self.open_command(args, env) as proc:
            if on_processing:
                return instagram_command(proc, env["SAU_EVENT_NONCE"], on_processing)
            out, err = proc.communicate(timeout=timeout)
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    @contextmanager
    def open_command(self, args, env):
        if not lease_valid():
            raise OSError("Profile lease expired before CLI launch")
        grant = current_grant.get()
        if (self.children and self.settings.cli[-2:] == ("-m", "sau_cli") and args != ["--version"]
                and (not grant or self.settings.cli[0] == sys.executable)):
            with self.children.launch(self.session_id, self.settings.cli[:-2], args, env, grant=grant) as proc:
                yield proc
            return
        if grant is not None:
            # A path override or a separate CLI runtime cannot import the
            # Worker watchdog. Keep it in an independent parent of the CLI.
            children = self.children or Children(grant.directory)
            with children.launch(self.session_id, (sys.executable,), [*self.settings.cli, *args], env,
                                 grant=grant, external=True) as proc:
                yield proc
            return
        with subprocess.Popen([*self.settings.cli, *args], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as proc:
            try:
                yield proc
            except BaseException:
                proc.kill()
                proc.wait()
                raise

    async def _check_cli(self):
        try:
            proc = await asyncio.to_thread(self.command, ["--version"], timeout=15)
            match = re.fullmatch(r"sau ([A-Za-z0-9.+!-]{1,120})", proc.stdout.strip())
            self.cli_release = match.group(1) if match and proc.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            self.cli_release = None

    async def report(self):
        """Explicit full inventory for one-shot callers outside the continuous worker."""
        if not self.paired:
            await self._check_cli()
        await asyncio.gather(*(probe.refresh() for probe in self.probes.values()))
        return await self.report_session()

    def _snapshot(self):
        capabilities = CAPABILITIES if self.self_check else [*CAPABILITIES, *PUBLISH_CAPABILITIES]
        report = {
            **({"installation": self.installation} if self.installation else {}),
            "sessionId": self.session_id, "mode": "self-check" if self.self_check else "worker",
            "release": __version__, "cliRelease": self.cli_release,
            "preparedStarts": self.paired and not self.self_check,
            "capacity": self.settings.capacity, "freeSlots": self.free_slots,
            "capabilities": capabilities if self.paired else [], "providers": self.providers,
        }
        if self.draining:
            # Distinguish withdrawal from a busy worker waiting for a slot.
            # Older Gateways ignore the hint and still receive zero capacity.
            report.update(freeSlots=0, draining=True)
        if not self.self_check and self.upgrade.get("step") == "validating":
            report["releaseCheckConfigured"] = self.release_check_target() is not None
        # A provider omitted during reconnect cannot receive more work. Distinguish
        # that gap from a confirmed removal for an already reserved start.
        pending = [workflow for workflow, probe in self.starting.items() if probe.entry is None]
        if pending:
            report["recheckingStarts"] = pending
        return report

    async def report_session(self, *, target_probe=None):
        """Publish an explicit snapshot. Keep slow Local API calls outside the report lock."""
        if target_probe is not None:
            await target_probe.refresh()
        while True:
            if target_probe is not None and self.ordered_reports and self.heartbeat_request is not None:
                # The mandatory fresh report supersedes the periodic snapshot.
                # Cancel only that HTTP request, never a claim, a start, or another job.
                self.heartbeat_request.cancel()
            async with self.report_lock:
                if target_probe is None or target_probe.entry is not None:
                    return await self._report_locked()
            # A heartbeat ahead of us failed and withdrew the inventory we just read.
            await target_probe.refresh(scheduled=True)

    async def _post_scheduled(self, path, payload):
        self.heartbeat_request = asyncio.create_task(self.post(path, payload))
        try:
            # Cancelling the child alone supersedes the snapshot. Cancellation of
            # the polling loop itself still propagates through gather.
            reply, = await asyncio.gather(self.heartbeat_request, return_exceptions=True)
            if isinstance(reply, asyncio.CancelledError):
                return None
            if isinstance(reply, BaseException):
                raise reply
            return reply
        finally:
            self.heartbeat_request = None

    async def _confirm_snapshot(self):
        self.heartbeat_seq += 1
        reply = await self._post_scheduled("/session/heartbeat", {
            "sessionId": self.session_id, "snapshotVersion": self.snapshot_version,
            "heartbeatSeq": self.heartbeat_seq,
        })
        if reply is not None and (
                reply.get("sessionId") != self.session_id
                or type(reply.get("snapshotVersion")) is not int
                or reply["snapshotVersion"] != self.snapshot_version
                or type(reply.get("heartbeatSeq")) is not int
                or reply["heartbeatSeq"] != self.heartbeat_seq
                or type(reply.get("upgradePending")) is not bool
                or (reply["upgradePending"] and not pending_batch(reply))):
            raise httpx.RemoteProtocolError("Gateway did not confirm this heartbeat")
        return reply

    def _confirmed(self, report, sent_at, *, scheduled):
        # A browser change or a whole job can race the acknowledgement.
        if not self.capacity_dirty and report == self._snapshot():
            self.confirmed_at = sent_at
            self.heartbeat.last_sent = sent_at.monotonic if scheduled else None
        else:
            self.changed.set()
        self.save_status()
        self.claim_wakeup.set()

    async def _report_locked(self, *, scheduled=False):
        """Serialize complete snapshots so a late response cannot overwrite newer state."""
        report = self._snapshot()
        unchanged = self.connected and self.fresh and not self.capacity_dirty and report == self.last_report
        if scheduled and not self.heartbeat.required(unchanged):
            self.save_status()
            self.claim_wakeup.set()
            return
        sent_at = Deadline.now()
        try:
            if scheduled and unchanged and self.snapshot_version is not None:
                try:
                    reply = await self._confirm_snapshot()
                except httpx.HTTPStatusError as error:
                    if error.response.status_code != 409:
                        raise
                    # Binding lost. Rebuild from the latest state, including changes in flight.
                    report = self._snapshot()
                    sent_at = Deadline.now()
                else:
                    if reply is not None:
                        await self._handoff_upgrade(reply, sent_at)
                        self._confirmed(report, sent_at, scheduled=True)
                    return reply
            # Number only outbound requests. Keep sequence numbers out of cache comparisons.
            self.capacity_dirty = False
            self.snapshot_version = None
            self.report_sequence += 1
            payload = {**report, "reportSequence": self.report_sequence}
            if scheduled and self.ordered_reports:
                reply = await self._post_scheduled("/session/report", payload)
                if reply is None:
                    return
            else:
                reply = await self.post("/session/report", payload)
            # A legacy reply identifies the session but may omit the sequence.
            # Every supplied echo must match, and an empty object confirms nothing.
            if (not {"sessionId", "reportSequence"}.intersection(reply)
                    or reply.get("sessionId", self.session_id) != self.session_id
                    or ("reportSequence" in reply and (type(reply["reportSequence"]) is not int
                                                        or reply["reportSequence"] != self.report_sequence))):
                raise httpx.RemoteProtocolError("Gateway did not confirm this report")
            self.report_clock = (sent_at, expiry(reply["lastContactAt"])) if "lastContactAt" in reply else None
            await self._handoff_upgrade(reply, sent_at)
        except httpx.HTTPError as error:
            self.connected = False
            self.report_failure = error, report, self._gateway_identity()
            for probe in self.probes.values():
                probe.invalidate()
            self.save_status()
            if not scheduled:
                self.changed.set()
            raise
        # Pre-start reports may succeed during heartbeat backoff. Only the
        # heartbeat can admit new work after a disconnect in continuous mode.
        if not self.continuous_polling_active:
            self.connected = True
        elif scheduled and not self.connected:
            self.connected = not self.capacity_dirty and report == self._snapshot()
        self.ordered_reports = reply.get("reportSequence") == self.report_sequence
        if self.ordered_reports and reply.get("heartbeatEnabled") is True:
            self.snapshot_version = self.report_sequence
        self.last_report = report
        self._confirmed(report, sent_at, scheduled=scheduled)
        return reply

    async def _handoff_upgrade(self, reply, sent_at):
        batch = pending_batch(reply)
        if (not batch or not self.installation or self.self_check
                or reply.get("sessionId", self.session_id) != self.session_id):
            return False
        path = self.state / "upgrade-hint.json"
        hint = {"sessionId": self.session_id, "batchId": batch}
        for delay in (0, .05):
            if delay:
                await asyncio.sleep(delay)
            try:
                with lock(self.state / "upgrade-hint.lock") as acquired:
                    if not acquired:
                        continue
                    if self.last_hint is not None:
                        # Ignore older long polls and give Supervisor's rejection of
                        # this batch one heartbeat interval to propagate.
                        previous, requested = self.last_hint
                        age = sent_at.monotonic - requested
                        if age < 0 or (previous == batch and age < self.settings.polling.heartbeat_interval):
                            return False
                    if read(path) != hint:
                        write(path, hint)
                    self.last_hint = batch, sent_at.monotonic
            except OSError:
                continue
            return True
        print("Upgrade notice unavailable; waiting for a repeated assignment", file=sys.stderr, flush=True)
        return False

    async def claim(self, wait_seconds=None):
        if wait_seconds is None:
            wait_seconds = self.settings.polling.next_claim_wait()
        contact = self.report_clock
        sent = Deadline.now()
        response, headers = await self._post_response("/publish-task/claim", {
            "sessionId": self.session_id, "waitSeconds": wait_seconds, "acceptPreparation": not self.self_check,
        })
        elapsed_locally = time.monotonic() - sent.monotonic
        empty = "task" in response and response["task"] is None
        if response.get("upgradePending"):
            if await self._handoff_upgrade(response, sent):
                self.save_status()
            elif empty:
                await self.pause(1)
        if empty:
            return None
        record = response.get("task")
        task = record.get("task") if isinstance(record, dict) else None
        required = ("workflowId", "action", "platform", "requiredCapability", "provider", "profileId")
        if (not isinstance(task, dict) or task.get("workflowId") != record.get("workflowId")
                or not all(isinstance(task.get(key), str) and task[key] for key in required)):
            raise httpx.RemoteProtocolError("Gateway returned an invalid claim")
        # Older Gateways may omit this hint. Never credit more than the
        # requested wait or the locally measured request duration.
        elapsed = headers.get("X-SAU-Claim-Wait-Ms", "")
        credit = 0
        if re.fullmatch(r"[0-9]{1,5}", elapsed):
            credit = int(elapsed) / 1000
        elif not elapsed and contact and record.get("leaseGrantId"):
            # Legacy Gateways return a DB timestamp with the report. The
            # report request began before that instant, giving a conservative
            # lower bound for when the subsequent claim could have happened.
            start, reported = contact
            earliest = start.after(expiry(record.get("claimedAt")) - reported)
            credit = min(earliest.wall - sent.wall, earliest.monotonic - sent.monotonic)
        if 0 < credit <= min(wait_seconds, elapsed_locally):
            sent = sent.after(credit)
        return validate_lease(record, sent)

    async def target(self, task):
        if not lease_valid():
            return None
        provider, profile_id = task["provider"], task["profileId"]
        if provider == "local-chrome":
            if profile_id in self.settings.dev_aliases:
                return ["--account=" + profile_id, "--local-browser=chrome"]
            return None
        probe = self.probes.get(provider)
        if probe and await probe.visible(profile_id) and lease_valid():
            return ["--profile-id=" + profile_id]
        return None

    async def execute(self, task):
        provider, platform = task["provider"], task["platform"]
        target = await self.target(task)
        visible = target is not None
        evidence = {"cloudConnected": True, "cliInvoked": False, "profileVisible": visible,
                    "platformLogin": "unknown", "exitCode": None}
        if (not self.paired or not visible or platform not in PLATFORMS or task["action"] != "check"
                or task["requiredCapability"] != platform + ".check"):
            return evidence
        try:
            proc = await asyncio.to_thread(self.command, [platform, "check", *target], provider)
        except subprocess.TimeoutExpired:
            evidence["cliInvoked"] = True
            return evidence
        except OSError:
            return evidence
        evidence.update(cliInvoked=True, exitCode=proc.returncode)
        if proc.returncode == 0 and "valid" in proc.stdout.splitlines():
            evidence["platformLogin"] = "valid"
        elif proc.returncode == 10:
            evidence["platformLogin"] = ("verification-required" if proc.stderr.splitlines()[-1:] == ["login_reason=verification"]
                                         else "login-or-verification-required")
        return evidence

    async def publish(self, task):
        failed = {"outcome": "failed", "cliInvoked": False, "exitCode": None}
        target = await self.target(task)
        if (not self.paired or not target
                or {"platform": task["platform"], "action": task["action"]} not in PUBLISH_CAPABILITIES
                or task["requiredCapability"] != task["platform"] + "." + task["action"]):
            return failed
        try:
            args = [*publish_args(task, target), "--prepared-media-only"]
            # The CLI owns its publish budget and extends it for an intentional earliest-click wait.
            kwargs = {}
            if task["platform"] == "instagram":
                loop = asyncio.get_running_loop()

                async def report_processing():
                    try:
                        await self.post("/publish-task/result", {
                            "sessionId": self.session_id, "workflowId": task["workflowId"],
                            "receipt": {"outcome": "processing", "cliInvoked": True, "exitCode": None}})
                    except httpx.HTTPError:
                        pass  # Progress is advisory. The final receipt still belongs to the original claim.

                kwargs["on_processing"] = lambda: asyncio.run_coroutine_threadsafe(report_processing(), loop)
            proc = await asyncio.to_thread(self.command, args, task["provider"], timeout=None, **kwargs)
        except (KeyError, TypeError, ValueError, OSError):
            return failed
        return publish_receipt(proc, task)

    async def prepare_start(self, claimed):
        identity = ("workflowId", "postId", "channelId", "organizationId", "bindingId",
                    "provider", "profileId", "platform")
        task = claimed
        while lease_valid():
            try:
                ready = await asyncio.to_thread(self.command, [*predownload_args(task), "--wait"], timeout=None)
                failed = bool(ready.returncode)
            except (ValueError, OSError):
                failed = True
            if not lease_valid():
                return None
            # A download or a replacement manifest can outlive the inventory snapshot.
            workflow = claimed["workflowId"]
            probe = self.probes.get(task["provider"])
            if probe:
                await self.report_session(target_probe=probe)
                if not lease_valid():
                    return None
                self.starting[workflow] = probe
            try:
                response = await self.post("/publish-task/start", {
                    "sessionId": self.session_id, "workflowId": workflow,
                    "preparedMedia": task["media"], "mediaFailed": failed})
            finally:
                self.starting.pop(workflow, None)
                if probe and probe.entry is None:
                    self.changed.set()
            refreshed = "prepare" in response
            current = response.get("prepare" if refreshed else "task")
            if not isinstance(current, dict) or any(current.get(k) != claimed.get(k) for k in identity):
                raise httpx.RemoteProtocolError("Gateway returned an inconsistent occurrence")
            if not refreshed:
                if failed or current.get("media") != task["media"]:
                    raise httpx.RemoteProtocolError("Gateway granted media that was not prepared")
                return current
            task = current

    async def _capacity_changed(self):
        if self.self_check:
            # Dedicated checks have no next poll. Claim and completion already
            # account for their slot; a second report could bypass throttling.
            return
        # A claim may have consumed a Gateway slot even if a whole job finished
        # during one heartbeat and its lease completion never reached the server.
        self.capacity_dirty = True
        self.save_status()
        if self.continuous_polling_active:
            # The active lease and command must not wait behind a slow heartbeat.
            self.changed.set()
        else:
            try:
                await self.report_session()
            except httpx.HTTPError:
                pass

    async def finish(self, record, *, request=_once):
        workflow_id = record["workflowId"]
        if record.get("operation") == "prepare":
            task = record["task"]
            if (self.paired and not self.self_check and await self.target(task)
                    and task.get("workflowId") == workflow_id):
                try:
                    # This command returns on enqueue. The paired CLI owns its acknowledgement budget.
                    await asyncio.to_thread(self.command, predownload_args(task), timeout=None)
                except (KeyError, TypeError, ValueError, OSError):
                    pass  # Publish will obtain the current manifest on the executing machine.
            return
        if workflow_id in self.active:
            return
        self.active.add(workflow_id)
        try:
            async with command_lease(self, record):
                await self._capacity_changed()
                claimed = record["task"]
                if claimed["action"] == "check":
                    receipt = await self.execute(claimed)
                else:
                    # Only the current start response grants permission to create a child.
                    # A lost response, conflict or restart never execs from the stale claim.
                    task = await self.prepare_start(claimed)
                    if task is None:
                        return  # Never authorized. Leave the original claim for reconciliation.
                    receipt = await self.publish(task)
            # Keep the receipt across retries. Never re-enter the lease or run the CLI again.
            result = {"sessionId": self.session_id, "workflowId": workflow_id, "receipt": receipt}
            return await request(self.post, "/publish-task/result", result)
        finally:
            self.active.remove(workflow_id)
            await self._capacity_changed()

    async def check(self, provider, profile_id, platform, *, request=_once):
        if not self.paired:
            await self._check_cli()
        if provider in self.probes:
            await self.probes[provider].refresh()
        await request(self.report_session)
        target = {"provider": provider, "profileId": profile_id, "platform": platform}
        queued = await request(self.post, f"/session/{self.session_id}/self-check", target)
        record = await request(self.claim, 5)
        expected = {**target, "action": "check", "requiredCapability": platform + ".check"}
        if (not record or record["workflowId"] != queued["workflowId"]
                or record.get("sessionId", self.session_id) != self.session_id
                or any(record["task"].get(key) != value for key, value in expected.items())):
            raise RuntimeError("Self-check was not claimed")
        return await self.finish(record, request=request)

    async def validate_release(self):
        batch = self.upgrade
        if not batch or batch.get("step") != "validating":
            return False
        # Only Supervisor may confirm a switch or renew the assignment.
        if (self.installation.get("batchId") != batch["batchId"]
                or batch.get("switched") is not True or not self.paired):
            return True
        receipt = read(self.state / "release-check-result.json")
        target = self.release_check_target()
        if (receipt.get("batchId") == batch["batchId"] and receipt.get("sessionId") == self.session_id
                and (receipt.get("checkWorkflowId") or target is None)):
            return True
        try:
            await self.report_session()
        except httpx.HTTPError:
            return True  # The main heartbeat owns this report's recovery.
        if self.upgrade != batch or self.draining:
            return True
        workflow_id = None
        if target:
            checker = Worker(self.settings, self.client, self_check=True)
            try:
                result = await checker.check(*target, request=partial(self._validation_request, batch, target))
            except RuntimeError:
                return True
            if result["state"] != "succeeded":
                return True
            workflow_id = result["workflowId"]
        if self.upgrade != batch or self.draining:
            return True
        write(self.state / "release-check-result.json", {
            "batchId": batch["batchId"], "sessionId": self.session_id, "checkWorkflowId": workflow_id,
        })
        return True

    async def _validation_request(self, batch, target, operation, *args):
        """Retry one HTTP stage of this self-check while its assignment is current."""
        retry = GatewayRetry(self.settings.polling)

        def current():
            return not self.draining and self.upgrade == batch and self.release_check_target() == target

        async def wait(delay):
            until = time.monotonic() + delay if delay is not None else float("inf")
            while current():
                if delay is None and self._gateway_identity() != identity:
                    retry.corrected()
                    return True
                left = until - time.monotonic()
                if left <= 0:
                    return True
                await self.pause(min(left, 1))
            return False

        while current():
            identity = self._gateway_identity()
            try:
                return await operation(*args)
            except httpx.HTTPError as error:
                delay = await retry.failed(error, auth=self.settings.auth, client=self.client, wait_for_auth=wait)
                if delay is None:
                    print(f"Gateway release check paused (HTTP {retry.status}). Check configuration or request.",
                          file=sys.stderr, flush=True)
                if not await wait(delay):
                    break
        raise RuntimeError("Release check superseded")

    async def run(self):
        maintenance = asyncio.create_task(daily_cleanup(self))
        try:
            await self.poll()
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)

    def _recheck_windows(self):
        now = time.monotonic()
        for probe in self.probes.values():
            probe.recheck(now)

    async def _recover_gateway(self, retry):
        deadline = 0
        while True:
            error, rejected, identity = self.report_failure
            self.report_failure = None
            delay = await retry.failed(error, auth=self.settings.auth, client=self.client,
                                       wait_for_auth=self.pause)
            # A mandatory preflight may fail during backoff. Observe its Retry-After
            # immediately and wait until both deadlines, without stacking delays.
            deadline = max(deadline, time.monotonic() + (delay or 0))
            while not self.draining and self.report_failure is None and time.monotonic() < deadline:
                self.changed.clear()
                await wait_for_change(self.changed, deadline - time.monotonic())
            if self.draining:
                return
            if self.report_failure is None:
                break
        if delay is None:
            print(f"Gateway report paused (HTTP {retry.status}). Check configuration or request.",
                  file=sys.stderr, flush=True)
            self._recheck_windows()
            while not self.draining and identity == self._gateway_identity():
                # Missing entries during reconfirmation are not a corrected report.
                if all(p.entry is not None for p in self.probes.values()) and self._snapshot() != rejected:
                    break
                self.changed.clear()
                await wait_for_change(self.changed, 1)
            retry.corrected()
        if not self.draining:
            self._recheck_windows()

    async def _heartbeat(self):
        policy = self.settings.polling
        retry = GatewayRetry(policy)
        await self.changed.wait()
        while not self.draining:
            # Coalesce ready provider and capacity events at the same deadline.
            await asyncio.sleep(0)
            self.changed.clear()
            try:
                async with self.report_lock:
                    if self.report_failure is None:
                        await self._report_locked(scheduled=True)
            except httpx.HTTPError:
                pass  # Both explicit and periodic failures feed this recovery loop.
            if self.report_failure is not None:
                await self._recover_gateway(retry)
                if (not self.draining and any(p.entry is None for p in self.probes.values())
                        and not any(p["available"] for p in self.providers)):
                    # Resume on the first fresh observation, without waiting for slower peers.
                    self.changed.clear()
                    await wait_for_change(self.changed, policy.heartbeat_interval)
                continue
            if not self.connected:
                # Recovery was superseded in flight. Send the latest snapshot before admitting claims.
                continue
            retry.succeeded()
            await wait_for_change(self.changed, self.heartbeat.due - time.monotonic())

    def _gateway_identity(self):
        auth = self.settings.auth
        credentials = hash((auth.client_id, auth.device_id, auth.key, auth.session_token))
        return self.settings.gateway, credentials

    def _claim_identity(self):
        # Ignore per-poll random duration, signature timestamps and heartbeat sequence.
        return self._gateway_identity(), self.session_id, self.self_check, self.settings.polling.claim_wait

    async def _claim_loop(self, running):
        policy = self.settings.polling
        pairing = Retry(policy.retry_initial, policy.provider_retry_max)
        retry = GatewayRetry(policy)
        rejected = None
        while not self.draining:
            self.claim_wakeup.clear()
            for job in list(running):
                if job.done():
                    running.remove(job)
                    try:
                        job.result()
                    except httpx.HTTPError:
                        print("Gateway result acknowledgement unavailable", file=sys.stderr, flush=True)
            if not self.paired:
                pairing.failed()
                await self.pause(pairing.due - time.monotonic())
                if not self.draining:
                    await self._check_cli()
                    self.changed.set()
                continue
            if self.connected and await self.validate_release():
                for _ in range(5 if self.upgrade.get("switched") else 1):
                    if not self.upgrade or self.draining:
                        break
                    await self.pause(1)
                continue
            if self.connected and "releaseCheckConfigured" in self.last_report:
                # Supervisor cleared validation. Restore capacity in a full report first.
                self.changed.set()
                await wait_for_change(self.claim_wakeup, 1)
                continue
            identity = self._claim_identity()
            if rejected is not None and rejected != identity:
                retry.corrected()
                rejected = None
                self.claim_blocked = False
                self.save_status()
            if self.awaiting_upgrade:
                await wait_for_change(self.claim_wakeup, 1)
                if not self.awaiting_upgrade:
                    self.save_status()
                continue
            if not self.ready or len(running) >= self.settings.capacity:
                await wait_for_change(self.claim_wakeup, 1)
                continue
            try:
                record = await self.claim()
            except httpx.HTTPError as error:
                self.claim_blocked = True
                self.save_status()
                # A committed claim consumes a database slot even if its response
                # never arrived. Reconcile inventory, never replay the original job.
                if self.ordered_reports and claim_may_have_committed(error):
                    await self._capacity_changed()
                delay = await retry.failed(error, auth=self.settings.auth, client=self.client,
                                           wait_for_auth=self.pause)
                if delay is None:
                    rejected = identity
                    print(f"Gateway claim paused (HTTP {retry.status}). Check configuration or request.",
                          file=sys.stderr, flush=True)
                    continue
                await self.pause(delay)
                await asyncio.sleep(0)  # Full Jitter can select zero.
                self.claim_blocked = False
                self.save_status()
                continue
            retry.succeeded()
            if record:
                job = asyncio.create_task(self.finish(record))
                running.add(job)
                job.add_done_callback(lambda _: self.claim_wakeup.set())
            # Reserve any active slot and yield even when the peer returns immediately.
            await asyncio.sleep(0)

    async def poll(self):
        running = set()
        await self._check_cli()
        self.continuous_polling_active = True
        if not self.probes or self.settings.dev_aliases:
            self.changed.set()
        claims = asyncio.create_task(self._claim_loop(running))
        tasks = [claims, asyncio.create_task(self._heartbeat()),
                 *(asyncio.create_task(probe.watch()) for probe in self.probes.values())]
        if self.generation:
            tasks.append(asyncio.create_task(self._wait_for_drain()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            self.claim_wakeup.set()
            # Withdraw now, even with a claim in flight. An ordered Gateway can
            # discard an older heartbeat. On legacy servers the report lock
            # lets that heartbeat finish first.
            if self.ordered_reports and self.heartbeat_request is not None:
                self.heartbeat_request.cancel()
            try:
                await self.report_session()
            except httpx.HTTPError:
                pass
            # The outstanding claim may already have committed a final task.
            await claims
        finally:
            self.continuous_polling_active = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*running, return_exceptions=True)
