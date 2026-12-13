"""ConfigStore: a failed write must not change the live config, and two edits must not race."""

from __future__ import annotations

import threading

import pytest

from app.api.config import _apply_config
from app.api.devices import update_device
from app.api.routes import create_route, delete_route, update_route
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


def _rename_route(store, scheduler):
    lab = store.config.routes[[r.id for r in store.config.routes].index("lab")]
    update_route("lab", lab.model_copy(update={"name": "Lab renamed"}), store, scheduler)


def _rename_pve(store, scheduler):
    body = store.config.pves[0].model_dump(mode="python")
    update_device("pves", "pve-alpha", {**body, "host": "192.0.2.99"}, store, scheduler)


# Each writer A is paused after it has read the config and built its new one; B then creates a
# route. A writer that doesn't hold ConfigStore.lock across the whole read-modify-write saves
# its stale copy over B's and the new route is gone. ``a_wrote`` checks A's own edit landed.
WRITERS = {
    "create_route": (
        lambda store, sch: create_route(_route("race-a"), store, sch),
        lambda cfg: "race-a" in {r.id for r in cfg.routes},
    ),
    "update_route": (_rename_route, lambda cfg: "Lab renamed" in {r.name for r in cfg.routes}),
    "delete_route": (
        lambda store, sch: delete_route("lab", store, sch),
        lambda cfg: "lab" not in {r.id for r in cfg.routes},
    ),
    "update_device": (_rename_pve, lambda cfg: cfg.pves[0].host == "192.0.2.99"),
    "put_config": (
        lambda store, sch: _apply_config({"app": {"language": "it"}}, store, sch),
        lambda cfg: cfg.app.language == "it",
    ),
}


@pytest.mark.parametrize("writer", list(WRITERS))
def test_a_concurrent_edit_survives_every_config_writer(temp_config, monkeypatch, writer):
    """Not covered here: delete_device (every fixture device is in use, so it 409s before
    writing) and refresh_storages (needs a live PVE); both use the same ``with store.lock``."""
    store = ConfigStore.load_or_create(temp_config)
    scheduler = _NoScheduler()
    write_a, a_wrote = WRITERS[writer]
    a_inside, go = threading.Event(), threading.Event()
    real_replace = store.replace

    def pause_a_then_replace(config):
        if threading.current_thread().name == "A" and not a_inside.is_set():
            a_inside.set()
            go.wait(5)
        return real_replace(config)

    monkeypatch.setattr(store, "replace", pause_a_then_replace)
    errors: list[BaseException] = []

    def run(fn) -> None:
        try:
            fn()
        except BaseException as exc:  # surfaced by the assert below
            errors.append(exc)

    a = threading.Thread(target=run, args=(lambda: write_a(store, scheduler),), name="A")
    a.start()
    assert a_inside.wait(5)
    b = threading.Thread(
        target=run, args=(lambda: create_route(_route("race-b"), store, scheduler),), name="B"
    )
    b.start()
    b.join(0.5)  # with the lock B is still waiting here; without it B has already saved
    go.set()
    a.join(5)
    b.join(5)

    assert not errors
    for cfg in (store.config, load_config(temp_config)):
        assert "race-b" in {r.id for r in cfg.routes}
        assert a_wrote(cfg)
