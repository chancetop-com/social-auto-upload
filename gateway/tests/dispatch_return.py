"""Local macOS drill. Start a real pre-V3 installation after the Gateway cut."""
import time

import pytest

from dispatch_cutover import LEGACY, isolated
from installed_fixture import fleet, wait_for


@pytest.mark.parametrize("fleet", [LEGACY], indirect=True)
def test_offline_legacy_desktop_upgrades_once_then_uses_steady_heartbeats(isolated, fleet, monkeypatch):
    node = fleet.install()
    previous = node.await_ready("v1")
    assert node.installs() == ["v1"]
    node.stop()

    # Expire a synthetic installation without changing its identity or the
    # desktop's actual heartbeat and release polling intervals.
    with monkeypatch.context() as fast_expiry:
        fast_expiry.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
        time.sleep(1.1)
        release = fleet.release("v2")
        offline, = release["nodes"]
        assert offline["online"] is False and offline["workerOnline"] is False
        assert not release["batches"] and not release["onlineReady"]

    node.start()
    current = node.await_ready("v2")
    assert current != previous
    assigned = [event for event in fleet.events("discover") if event.get("assigned")]
    assert assigned[0]["revision"] == fleet.pins["v1"]
    assert assigned[0]["assigned"] == fleet.pins["v2"]
    result = fleet.status(release)
    batch, = result["batches"]
    assert result["onlineReady"] and batch["phase"] == "ready" and batch["checkWorkflowId"]
    assert node.installs() == ["v1", "v2"] and node.calls("check") == ["v2"]

    def snapshot():
        return fleet.a.internal.get("/internal/sessions/" + current).raise_for_status().json()

    idle = len(fleet.events("discover"))
    before = snapshot()
    start = time.monotonic()
    wait_for(lambda: any(event["start"] >= start and event.get("end") and event["sessionId"] == current
                         for event in fleet.events("heartbeat")), timeout=65)
    time.sleep(5.5)
    after = snapshot()
    assert len(fleet.events("discover")) == idle
    assert after["lastContactAt"] > before["lastContactAt"]
    assert after["reportedAt"] == before["reportedAt"]
