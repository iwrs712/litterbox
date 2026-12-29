from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from orchestrator.tasks import (
    _TTL_SWEEP_LOCK_KEY,
    run_ttl_sweep,
)


class FakeRedis:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.store = dict(initial or {})
        self.evals: list[tuple] = []

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, arg):
        self.evals.append((script, numkeys, key, arg))
        if self.store.get(key) == arg:
            del self.store[key]
            return 1
        return 0


def container_with(suspended: int = 0, reaped: int = 0):
    service = SimpleNamespace(
        suspend_expired=MagicMock(return_value=suspended),
        reap_suspended=MagicMock(return_value=reaped),
    )
    return SimpleNamespace(sandbox_service=service), service


def test_ttl_sweep_runs_and_releases_lock() -> None:
    container, service = container_with(suspended=2, reaped=1)
    client = FakeRedis()

    assert run_ttl_sweep(client, container, "token-1") == (2, 1)
    service.suspend_expired.assert_called_once_with()
    service.reap_suspended.assert_called_once_with()
    assert _TTL_SWEEP_LOCK_KEY not in client.store
    assert client.evals and client.evals[0][3] == "token-1"


def test_ttl_sweep_skips_when_lock_is_held() -> None:
    container, service = container_with()
    client = FakeRedis({_TTL_SWEEP_LOCK_KEY: "other-token"})

    assert run_ttl_sweep(client, container, "token-2") == (0, 0)
    service.suspend_expired.assert_not_called()
    service.reap_suspended.assert_not_called()
    # The other holder's lock must be untouched.
    assert client.store[_TTL_SWEEP_LOCK_KEY] == "other-token"
    assert client.evals == []


def test_ttl_sweep_releases_lock_on_error() -> None:
    container, service = container_with()
    service.suspend_expired.side_effect = RuntimeError("boom")
    client = FakeRedis()

    try:
        run_ttl_sweep(client, container, "token-3")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError")
    assert _TTL_SWEEP_LOCK_KEY not in client.store
