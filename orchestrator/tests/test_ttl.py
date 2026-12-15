from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from orchestrator.config import Settings, TTLConfig
from orchestrator.domain.models import SandboxStatus
from orchestrator.services.sandboxes import SandboxService
from orchestrator.utils import utcnow


class FakeCRD:
    def __init__(self, sandboxes, annotations: dict | None = None) -> None:
        self.sandboxes = sandboxes
        self.annotations = annotations or {}
        self.suspended: list[tuple[str, bool]] = []

    def list(self, _selector: str):
        return self.sandboxes

    def get_cr(self, _sandbox_id: str) -> dict:
        return {"metadata": {"annotations": self.annotations}, "status": {}}

    def sandbox_name(self, sandbox_id: str) -> str:
        return f"sandbox-{sandbox_id}"

    def suspend(self, sandbox_id: str, *, ttl_expired: bool = False) -> None:
        self.suspended.append((sandbox_id, ttl_expired))


def service(*, retention: int = 604800) -> SandboxService:
    svc = SandboxService(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        Settings(ttl=TTLConfig(suspended_retention_seconds=retention)),
    )
    svc.crd = FakeCRD([])
    svc.delete_sandbox = MagicMock()  # type: ignore[method-assign]
    return svc


def stopped_sandbox(sandbox_id: str = "sbx-1") -> SimpleNamespace:
    return SimpleNamespace(
        id=sandbox_id, terminating=False, status=SandboxStatus.STOPPED
    )


def test_ttl_expiry_suspends_and_keeps_resources() -> None:
    svc = service()
    svc.crd = FakeCRD(
        [
            SimpleNamespace(
                id="sbx-1",
                terminating=False,
                status=SandboxStatus.RUNNING,
                ttl_seconds=3600,
                expires_at=utcnow() - timedelta(seconds=1),
            )
        ]
    )

    assert svc.suspend_expired() == 1
    assert svc.crd.suspended == [("sbx-1", True)]
    svc.delete_sandbox.assert_not_called()


def test_suspended_sandbox_past_retention_is_deleted() -> None:
    svc = service()
    svc.crd = FakeCRD(
        [stopped_sandbox()],
        {
            "litterbox.io/ttl-suspended-at": (
                utcnow() - timedelta(days=8)
            ).isoformat()
        },
    )

    assert svc.reap_suspended() == 1
    svc.delete_sandbox.assert_called_once_with(
        "sbx-1", deletion_reason="ttl_retention"
    )


def test_suspended_sandbox_within_retention_is_kept() -> None:
    svc = service()
    svc.crd = FakeCRD(
        [stopped_sandbox()],
        {
            "litterbox.io/ttl-suspended-at": (
                utcnow() - timedelta(days=6)
            ).isoformat()
        },
    )

    assert svc.reap_suspended() == 0
    svc.delete_sandbox.assert_not_called()


def test_manual_suspend_without_ttl_marker_is_kept() -> None:
    svc = service()
    svc.crd = FakeCRD([stopped_sandbox()])

    assert svc.reap_suspended() == 0
    svc.delete_sandbox.assert_not_called()


def test_running_sandbox_is_not_reaped() -> None:
    svc = service()
    svc.crd = FakeCRD(
        [
            SimpleNamespace(
                id="sbx-1",
                terminating=False,
                status=SandboxStatus.RUNNING,
            )
        ],
        {
            "litterbox.io/ttl-suspended-at": (
                utcnow() - timedelta(days=8)
            ).isoformat()
        },
    )

    assert svc.reap_suspended() == 0
    svc.delete_sandbox.assert_not_called()


def test_malformed_suspend_timestamp_is_ignored() -> None:
    svc = service()
    svc.crd = FakeCRD(
        [stopped_sandbox()],
        {"litterbox.io/ttl-suspended-at": "not-a-timestamp"},
    )

    assert svc.reap_suspended() == 0
    svc.delete_sandbox.assert_not_called()


def test_default_retention_is_seven_days() -> None:
    assert TTLConfig().suspended_retention_seconds == 7 * 24 * 60 * 60
