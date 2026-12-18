"""Local signed rollout, with the real macOS host, Supervisor and Worker processes."""
import time

from installed_fixture import fleet


def test_first_install_without_a_worker_validates_then_stops_discovery(fleet):
    release = fleet.release("v1")
    assert release["batches"] == []
    node = fleet.install(approved=True)
    discovery = fleet.events("discover")[0]
    assert discovery["machineId"] == node.machine
    assert not discovery.get("sessionId") and not discovery.get("revision")
    assert discovery["assigned"] == fleet.pins["v1"]

    node.await_ready("v1")
    result = fleet.status(release)
    batch, = result["batches"]
    assert result["onlineReady"] and batch["phase"] == "ready" and batch["checkWorkflowId"]
    assert node.calls("check") == ["v1"]
    assert node.installs() == ["v1"]
    idle = len(fleet.events("discover"))
    time.sleep(5.5)
    assert len(fleet.events("discover")) == idle
