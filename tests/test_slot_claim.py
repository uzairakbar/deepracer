"""Slots stay exclusive while a simulator is still booting (no port bound yet)."""

import tempfile

import pytest
from deepracer.service.backends import SimBackend, SimHandle
from deepracer.service.identity import claim_slot, make_identity, release_slot
from deepracer.service.manager import SimulationManager

AGENT = {"action_space": [{"steering_angle": 0, "speed": 0.6}]}
TRACK = {"WORLD_NAME": "reInvent2019_track"}


class BootingBackend(SimBackend):
    """Starts instantly and never binds a port, like a simulator mid-boot."""

    name = "booting"
    readiness = "logs"

    def __init__(self):
        self.running = set()

    @staticmethod
    def available() -> bool:
        return True

    def start(self, spec) -> SimHandle:
        name = spec.identity.name
        assert name not in self.running, "slot handed out twice"
        self.running.add(name)
        return SimHandle(
            id=name,
            name=name,
            port=spec.identity.port,
            backend=self.name,
            fingerprint=spec.fingerprint,
            env_id=spec.identity.env_id,
        )

    def stop(self, handle: SimHandle) -> None:
        self.running.discard(handle.name)

    def is_alive(self, handle: SimHandle) -> bool:
        return handle.name in self.running

    def logs(self, handle: SimHandle) -> str:
        return "Waiting for gym client"

    def managed_containers(self) -> list[str]:
        return []


@pytest.fixture(autouse=True)
def lock_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def test_claim_is_exclusive_until_released():
    identity = make_identity("pytest-claim", 0)
    first = claim_slot(identity)
    assert first is not None
    assert claim_slot(identity) is None
    release_slot(first)
    again = claim_slot(identity)
    assert again is not None
    release_slot(again)


def test_claim_degrades_without_a_writable_temp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    identity = make_identity("pytest-claim", 0)
    first, second = claim_slot(identity), claim_slot(identity)
    assert first is not None and second is not None
    release_slot(first)
    release_slot(second)


def test_managers_never_share_a_booting_slot():
    # Two managers stand in for two processes started moments apart.
    backend = BootingBackend()
    first, second = (
        SimulationManager(backend=backend, user="pytest-claim", max_envs=2)
        for _ in range(2)
    )
    acquire = dict(agent_config=AGENT, track_config=TRACK)
    one, two = first.acquire(**acquire), second.acquire(**acquire)
    assert one.env_id != two.env_id
    with pytest.raises(RuntimeError, match="slots are in use"):
        second.acquire(**acquire)
    first.release(one)
    assert second.acquire(**acquire).env_id == one.env_id
    first.shutdown_all()
    second.shutdown_all()
