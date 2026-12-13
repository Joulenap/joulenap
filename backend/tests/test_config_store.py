"""ConfigStore: a failed write must not change the live config, and two edits must not race."""

from __future__ import annotations

import threading

import pytest

from app.api import _config_edit
from app.api.routes import create_route
from app.config import Route, load_config
from app.core.config_store import ConfigStore


def _boom(*_args, **_kwargs):
    raise OSError("read-only file system")


def test_update_keeps_the_live_config_when_the_write_fails(temp_config, monkeypatch):
    store = ConfigStore.load_or_create(temp_config)
    before = store.config.app.scheduler_enabled
    monkeypatch.setattr("app.core.config_store.save_config", _boom)

    with pytest.raises(OSError):
        store.update(lambda c: setattr(c.app, "scheduler_enabled", not before))

    assert store.config.app.scheduler_enabled == before


def test_replace_keeps_the_live_config_when_the_write_fails(temp_config, monkeypatch):
    store = ConfigStore.load_or_create(temp_config)
    before = store.config.app.scheduler_enabled
    new = store.config.model_copy(deep=True)
    new.app.scheduler_enabled = not before
    monkeypatch.setattr("app.core.config_store.save_config", _boom)

    with pytest.raises(OSError):
        store.replace(new)

    assert store.config.app.scheduler_enabled == before


class _NoScheduler:
    def rearm(self, _config) -> None:
        pass


def _route(route_id: str) -> Route:
    return Route.model_validate(
        {
            "id": route_id,
            "name": route_id,
            "kind": "backup",
            "sources": [{"pve": "pve-alpha"}],
            "target": "pbs-01",
            "schedule": {"time": "01:00", "days": [False] * 6 + [True]},
        }
    )


def test_two_concurrent_route_creations_both_survive(temp_config, monkeypatch):
    """A reads the routes and is paused before saving; B creates its route meanwhile. Without
    a lock around the whole read-modify-write, A then saves its stale list and B's route is
    gone, from memory and from config.yaml."""
    store = ConfigStore.load_or_create(temp_config)
    scheduler = _NoScheduler()
    a_inside, go = threading.Event(), threading.Event()
    real_check = _config_edit.check_route_crons

    def check_and_pause_a(new_config, old_config):
        if threading.current_thread().name == "A":
            a_inside.set()
            go.wait(5)
        real_check(new_config, old_config)

    monkeypatch.setattr(_config_edit, "check_route_crons", check_and_pause_a)
    errors: list[BaseException] = []

    def create(route_id: str) -> None:
        try:
            create_route(_route(route_id), store, scheduler)
        except BaseException as exc:  # surfaced by the assert below
            errors.append(exc)

    a = threading.Thread(target=create, args=("race-a",), name="A")
    a.start()
    assert a_inside.wait(5)
    b = threading.Thread(target=create, args=("race-b",), name="B")
    b.start()
    b.join(0.5)  # with the lock B is still waiting here; without it B has already saved
    go.set()
    a.join(5)
    b.join(5)

    assert not errors
    assert {"race-a", "race-b"} <= {r.id for r in store.config.routes}
    assert {"race-a", "race-b"} <= {r.id for r in load_config(temp_config).routes}
