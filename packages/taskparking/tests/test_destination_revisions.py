from __future__ import annotations

import json
import sqlite3
import uuid

import pytest

from taskparking import models, notifier
from taskparking.identity import Identity
from taskparking.store import Store
from taskparking.stored_targets import StoredDestination
from taskparking.wakers import webhook
from taskparking.wakers.httppost import PostResult

ALICE = Identity("acme", "alice", source="token")
BOB = Identity("acme", "bob", source="token")


def _put(store, name, url, *, user=None, kind="target"):
    store.put_target(
        {
            "id": uuid.uuid4().hex,
            "tenant": "acme",
            "user_id": user,
            "kind": kind,
            "name": name,
            "type": "webhook",
            "spec_json": json.dumps({"url": url}),
            "secret_ciphertext": None,
            "created_at": 1,
        }
    )


@pytest.fixture
def posted(monkeypatch):
    seen = []

    async def post(url, *_args, **_kwargs):
        seen.append(url)
        return PostResult(202, None, 1)

    async def managed_post(_self, url, *args, **kwargs):
        return await post(url, *args, **kwargs)

    monkeypatch.setattr(StoredDestination, "post", managed_post)
    monkeypatch.setattr(webhook, "post_json", post)
    monkeypatch.setattr(notifier, "post_json", post)
    return seen


async def _park(daemon, handoff, identity=ALICE, waker="run", notify=None):
    out = await daemon.park(
        handoff,
        {"kind": "timer", "in_seconds": 5},
        waker=waker,
        identity=identity,
        notify=notify,
    )
    return out["parked_id"]


async def _tick(daemon, clock):
    clock.advance(6)
    await daemon.tick()
    await daemon.watcher.drain()


@pytest.mark.parametrize("change", ["delete", "replace", "add-override"])
async def test_named_wake_never_switches_after_managed_change(
    make_daemon, handoff, clock, posted, change
):
    d = make_daemon()
    _put(d.store, "run", "https://tenant.example")
    if change != "add-override":
        _put(d.store, "run", "https://user.example", user="alice")
    alice = await _park(d, handoff)
    bob = await _park(d, handoff, BOB)
    before = d.store.list_targets("acme", "alice")
    if change == "delete":
        assert d.store.delete_target("acme", "alice", "run")
    else:
        # A PUT of the same spec still creates a revision; the stable ID stays the same.
        _put(d.store, "run", "https://user.example", user="alice")
        if change == "replace":
            (after,) = d.store.list_targets("acme", "alice")
            assert (
                after["id"] == before[0]["id"]
                and after["revision"] != before[0]["revision"]
            )

    await _tick(d, clock)
    assert posted == ["https://tenant.example"]
    assert d.store.get(bob).status == models.DONE
    result = await d.resume(alice, identity=ALICE)
    assert (
        result["status"] == models.WAKE_FAILED and result["result"]["kind"] == "timer"
    )
    assert "wake destination changed or was removed" in result["last_error"]
    assert "wake_destination" not in result and "notify_destinations" not in result
    assert not (await d.watcher.retry_wake(alice))["ok"]
    await d.watcher.drain()
    assert posted == ["https://tenant.example"]


async def test_prebinding_wake_rows_keep_legacy_resolution(
    make_daemon, handoff, clock, posted
):
    d = make_daemon()
    _put(d.store, "run", "https://tenant.example")
    _put(d.store, "run", "https://user.example", user="alice")
    legacy = models.Parked(
        id="P-1234abcd",
        wait_kind=models.WAIT_TIMER,
        waker="run",
        created_at=clock.now(),
        handoff=handoff,
        wake_at=clock.now() + 5,
        tenant="acme",
        user_id="alice",
    )
    d.store.insert(legacy)
    d.store.delete_target("acme", "alice", "run")
    await _tick(d, clock)
    assert posted == ["https://tenant.example"]
    assert d.store.get(legacy.id).status == models.DONE
    assert d.store.get(legacy.id).wake_destination is None


async def test_tenant_managed_revision_does_not_invalidate_user_override(
    make_daemon, handoff, clock, posted
):
    d = make_daemon()
    _put(d.store, "run", "https://tenant.example")
    _put(d.store, "run", "https://user.example", user="alice")
    alice = await _park(d, handoff)
    bob = await _park(d, handoff, BOB)
    _put(d.store, "run", "https://new-tenant.example")
    await _tick(d, clock)
    assert posted == ["https://user.example"]
    assert d.store.get(alice).status == models.DONE
    assert d.store.get(bob).status == models.WAKE_FAILED


@pytest.mark.parametrize("change", [None, "environment", "scope"])
async def test_static_binding_survives_restart_but_refuses_changes(
    make_daemon,
    cfg,
    handoff,
    clock,
    posted,
    tmp_path,
    monkeypatch,
    change,
):
    path = tmp_path / "parks.db"
    wakers = cfg.tenants_dir / "acme" / "wakers.toml"
    wakers.parent.mkdir(parents=True)
    wakers.write_text('[targets.run]\ntype = "webhook"\nurl = "${WAKE_URL}"\n')
    cfg.targets["run"] = {"type": "webhook", "url": "${WAKE_URL}"}
    monkeypatch.setenv("WAKE_URL", "https://original.example/capability")
    d = make_daemon(store=Store(path))
    pid = await _park(d, handoff)
    assert "original.example" not in repr(d.store.get(pid).to_row())
    d.store.close()
    if change == "environment":
        monkeypatch.setenv("WAKE_URL", "https://replacement.example/capability")
    if change == "scope":
        wakers.unlink()  # even an identical definition at a different scope is not the selected one

    d = make_daemon(store=Store(path))
    await _tick(d, clock)
    assert d.store.get(pid).status == (models.WAKE_FAILED if change else models.DONE)
    assert posted == ([] if change else ["https://original.example/capability"])
    d.store.close()


@pytest.mark.parametrize("change", ["delete", "replace", "address", "unchanged"])
async def test_notification_route_binding_protects_only_affected_delivery(
    make_daemon,
    cfg,
    handoff,
    clock,
    posted,
    tmp_path,
    change,
):
    contacts = tmp_path / "contacts.yaml"
    contacts.write_text(
        "contacts:\n  - id: ops\n    method: email\n    address: ops@example.org\n"
    )
    cfg.notify.contacts_file = str(contacts)
    cfg.notify.routes["email"] = {"webhook": "https://global-notify.example"}
    d = make_daemon()
    _put(
        d.store,
        "email",
        "https://user-notify.example",
        user="alice",
        kind="notify_route",
    )
    pid = await _park(d, handoff, waker="fake", notify=["ops", "log"])
    if change == "delete":
        d.store.delete_target("acme", "alice", "email")
    if change == "replace":
        _put(
            d.store,
            "email",
            "https://replacement.example",
            user="alice",
            kind="notify_route",
        )
    if change == "address":
        contacts.write_text(
            "contacts:\n  - id: ops\n    method: email\n    address: other@example.org\n"
        )
    await _tick(d, clock)
    assert d.store.get(pid).status == models.DONE
    assert posted == (["https://user-notify.example"] if change == "unchanged" else [])
    attempts = {n["contact"]: n for n in d.store.notifications(pid)}
    assert attempts["log"]["state"] == "delivered"
    assert attempts["ops"]["state"] == (
        "delivered" if change == "unchanged" else "failed"
    )
    if change != "unchanged":
        assert (
            attempts["ops"]["detail"]
            == "notification destination changed or was removed"
        )


@pytest.mark.parametrize("result", ["delivered", "failed", "timeout"])
async def test_relay_notification_settles_its_log_with_job(
    make_daemon, cfg, handoff, clock, result
):
    cfg.notify.default = ["me"]
    d = make_daemon()
    d.store.touch_relay("acme", "alice", "laptop", clock.now())
    pid = await _park(d, handoff, waker="fake")
    await _tick(d, clock)
    jobs = (await d.relay_poll("laptop", 0, identity=ALICE))["jobs"]
    (job,) = jobs

    def row():
        return next(n for n in d.store.notifications(pid) if n["method"] == "desktop")

    assert (
        row()["state"] == "queued"
        and row()["relay_job_id"] == job["id"]
        and not row()["ok"]
    )
    d.store._execute(
        "CREATE TRIGGER reject_notification_settlement BEFORE UPDATE OF state ON notify_log "
        "BEGIN SELECT RAISE(ABORT, 'notification log unavailable'); END"
    )

    async def settle():
        if result == "timeout":
            return d.store.timeout_relay_job(job["id"], clock.now(), 1)
        return await d.relay_done(
            job["id"], result == "delivered", {"receipt": "same"}, identity=ALICE
        )

    with pytest.raises(sqlite3.IntegrityError, match="notification log unavailable"):
        await settle()
    assert (
        d.store.open_relay_job(pid, "notify")["id"] == job["id"]
        and row()["state"] == "queued"
    )
    d.store._execute("DROP TRIGGER reject_notification_settlement")
    await settle()
    if result != "timeout":
        assert await settle() == {
            "job": job["id"],
            "closed": True,
            "park_updated": False,
        }
    assert d.store.open_relay_job(pid, "notify") is None
    assert row()["state"] == ("failed" if result == "timeout" else result)
    assert row()["ok"] is (result == "delivered")
    assert (
        len(d.store.notifications(pid)) == 2
    )  # unchanged log attempt and exactly one desktop entry
    assert d.store.get(pid).status == models.DONE


async def test_notification_enqueue_rolls_back_if_queued_log_fails(
    make_daemon, cfg, handoff, clock
):
    cfg.notify.default = ["me"]
    d = make_daemon()
    d.store.touch_relay("acme", "alice", "laptop", clock.now())
    d.store._execute(
        "CREATE TRIGGER reject_queued_notifications BEFORE INSERT ON notify_log "
        "WHEN NEW.state = 'queued' BEGIN SELECT RAISE(ABORT, 'notification log unavailable'); END"
    )
    pid = await _park(d, handoff, waker="fake")
    await _tick(d, clock)
    assert d.store.open_relay_job(pid, "notify") is None
    (desktop,) = [
        row for row in d.store.notifications(pid) if row["method"] == "desktop"
    ]
    assert desktop["state"] == "failed" and desktop["relay_job_id"] is None


def test_legacy_relay_log_links_to_its_job_when_reopened(tmp_path):
    path = tmp_path / "parks.db"
    store = Store(path)
    jid = store.enqueue_relay_job(
        "acme", "alice", "laptop", "P-1234abcd", "notify", {}, 1
    )
    store.log_notification(
        "P-1234abcd",
        1,
        "done",
        "me",
        "desktop",
        False,
        f"queued for relay as {jid}; delivery not confirmed",
    )
    store.close()
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "ALTER TABLE notify_log RENAME TO current_notify_log;"
            "CREATE TABLE notify_log AS SELECT id, parked_id, at, event, contact, method, ok, detail "
            "FROM current_notify_log;"
            "DROP TABLE current_notify_log;"
        )
    store = Store(path)
    (queued,) = store.notifications("P-1234abcd")
    assert queued["state"] == "queued" and queued["relay_job_id"] == jid
    assert store.report_relay_job(jid, "acme", "alice", True, {}, 2) is not None
    (delivered,) = store.notifications("P-1234abcd")
    assert (
        delivered["state"] == "delivered"
        and delivered["ok"]
        and delivered["id"] == queued["id"]
    )
    store.close()
