"""Contacts file, [notify] settings, and notifications after wakes."""

from __future__ import annotations

import asyncio
import hmac
import json

import pytest

from taskparking import models
from taskparking.contacts import (
    MAX_EXPAND,
    ContactsError,
    load_contacts,
    parse_contacts,
)
from taskparking.notifier import Notifier, message, render_fields
from taskparking.tenants import Tenants
from taskparking.wakers.webhook import sign, verify

from httpstub import Stub

SECRET_RESULT = "RESULT-SHOULD-NEVER-BE-IN-A-NOTIFICATION"


# -- contacts file ---------------------------------------------------------------------------


def test_contacts_parse_and_groups():
    book = parse_contacts(
        {
            "contacts": [
                {"id": "a-desk", "name": "A", "method": "desktop"},
                {
                    "id": "a-mail",
                    "name": "A",
                    "method": "email",
                    "address": "a@example.com",
                },
                {"id": "team", "method": "slack", "address": "${SLACK}"},
            ],
            "groups": {"me": ["a-desk", "a-mail"], "all": ["me", "team", "a-desk"]},
        },
        routes={"email"},
    )
    assert book.expand(["all"]) == [
        "a-desk",
        "a-mail",
        "team",
    ]  # nested, de-duplicated, ordered
    assert book.expand(["log", "me"]) == ["log", "a-desk", "a-mail"]
    assert book.validate_ids(["me", "team", "log"]) == ["me", "team", "log"]
    with pytest.raises(ContactsError, match="unknown contact id"):
        book.validate_ids(["attacker@evil.example"])


@pytest.mark.parametrize(
    "data, msg",
    [
        ({"contacts": [{"id": "x", "method": "desktop", "bogus": 1}]}, "unknown keys"),
        (
            {
                "contacts": [
                    {"id": "x", "method": "desktop"},
                    {"id": "x", "method": "desktop"},
                ]
            },
            "duplicate",
        ),
        ({"contacts": [{"id": "x", "method": "slack"}]}, "needs an address"),
        (
            {"contacts": [{"id": "x", "method": "email", "address": "a@b"}]},
            "notify.routes.email",
        ),
        ({"contacts": [{"id": "../x", "method": "desktop"}]}, "must be letters"),
        ({"contacts": [], "groups": {"g": ["nobody"]}}, "unknown ids"),
        ({"contacts": [], "groups": {"g": ["h"], "h": ["g"]}}, "cycle"),
        ({"contacts": ""}, "contacts must be a list"),
        ({"groups": []}, "groups must be a mapping"),
        (
            {"contacts": [{"id": "x", "method": "desktop"}], "groups": {"x": ["x"]}},
            "both a contact and a group",
        ),
        ({"people": []}, "unknown top-level"),
    ],
)
def test_contacts_validation_errors(data, msg):
    with pytest.raises(ContactsError, match=msg):
        parse_contacts(data, routes=set())


def test_contacts_yaml_file(tmp_path):
    p = tmp_path / "contacts.yaml"
    p.write_text(
        "contacts:\n  - id: me-desk\n    method: desktop\ngroups:\n  me: [me-desk]\n"
    )
    book = load_contacts(p, routes=set())
    assert book.expand(["me"]) == ["me-desk"]
    p.write_text("contacts: [oops\n")
    with pytest.raises(ContactsError, match="not valid YAML"):
        load_contacts(p)
    with pytest.raises(
        ContactsError, match=r"missing\.yaml: configured contacts file not found"
    ):
        load_contacts(tmp_path / "missing.yaml")
    assert load_contacts(None).known_ids() == ["log", "me"]


def test_group_limit_applies_to_the_selected_recipients():
    left = [f"left-{i}" for i in range(MAX_EXPAND)]
    right = [f"right-{i}" for i in range(MAX_EXPAND)]
    book = parse_contacts(
        {
            "contacts": [{"id": cid, "method": "log"} for cid in left + right],
            "groups": {"left": left, "right": right, "all": ["left", "right"]},
        }
    )
    assert book.validate_ids(["left", left[0]]) == ["left", left[0]]
    assert book.expand(["right"]) == right
    for selected in (["left", "right"], ["all"]):
        with pytest.raises(
            ContactsError, match=rf"notify expands to {2 * MAX_EXPAND} contacts"
        ):
            book.validate_ids(selected)


@pytest.mark.parametrize(
    ("route", "match"),
    [
        ([], "must be a table"),
        ({}, "needs exactly one delivery route"),
        (
            {"mcp": {}, "webhook": "https://example.test/"},
            "needs exactly one delivery route",
        ),
        ({"mcp": ["mail", "send"]}, r"\.mcp must be a table"),
        ({"mcp": {"server": "mail", "tool": " "}}, "non-empty server and tool"),
        (
            {"mcp": {"server": "mail", "tool": "send", "args": []}},
            r"\.mcp\.args must be a table",
        ),
        ({"webhook": 12}, r"\.webhook must be a non-empty"),
        ({"webhook": "/relative"}, r"\.webhook must be an absolute"),
        ({"webhook": "https://example.test:bad"}, r"\.webhook must be an absolute"),
        (
            {"webhook": "https://example.test", "secret": False},
            r"\.secret must be a string",
        ),
    ],
)
def test_contacts_reject_malformed_route_shapes(route, match):
    with pytest.raises(ContactsError, match=rf"notify\.routes\.email.*{match}"):
        load_contacts(None, routes={"email": route})


def test_contacts_validate_route_shape_without_resolving_environment(monkeypatch):
    monkeypatch.delenv("NOTIFY_WEBHOOK", raising=False)
    load_contacts(
        None,
        routes={"sms": {"webhook": "${NOTIFY_WEBHOOK}", "secret": "${HOOK_SECRET}"}},
    )


def test_legacy_webhook_signature_matches_rfc4231():
    secret = "\x0b" * 20
    body = b"Hi There"
    expected = "sha256=b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
    assert sign(secret, body) == expected
    assert verify(secret, body, expected)
    assert not verify(secret, body + b".", expected)
    for malformed in (None, "", "sha256=é", expected + "\n", "sha256=" + "z" * 64):
        assert not verify(secret, body, malformed)


def test_example_contacts_file_is_valid():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    pkg = (
        root
        / "packages"
        / "taskparking"
        / "src"
        / "taskparking"
        / "example_contacts.yaml"
    )
    assert (root / "contacts.example.yaml").read_text() == pkg.read_text()
    load_contacts(pkg, routes=set())


def test_render_fields_has_no_format_injection():
    vals = {"address": "a@b", "title": "T", "body": "B"}
    assert render_fields(
        {"to": "{address}", "x": ["{title}", "{body.__class__}"], "n": 3}, vals
    ) == {"to": "a@b", "x": ["T", "{body.__class__}"], "n": 3}


def test_message_is_a_pointer_not_the_result():
    p = models.Parked(
        id="P-0000abcd",
        created_at=0,
        handoff="secret plan",
        wait_kind="timer",
        result={"x": SECRET_RESULT},
        label="Boston forecast",
    )
    title, body = message(p, models.DONE, local=True)
    assert "Boston forecast (P-0000abcd) is done" in title
    assert "resume P-0000abcd" in body and "taskparking resume P-0000abcd" in body
    assert SECRET_RESULT not in title + body and "secret plan" not in title + body


# -- notifier -----------------------------------------------------------------------------------


def _parked(**kw) -> models.Parked:
    base = dict(
        id="P-1234abcd",
        created_at=0,
        handoff="h",
        wait_kind="timer",
        status=models.DONE,
        result={"x": SECRET_RESULT},
        label="Job",
    )
    base.update(kw)
    return models.Parked(**base)


def _notifier(
    cfg, tmp_path, contacts_yaml: str | None = None, call_tool=None, desktop_calls=None
):
    from taskparking.store import Store

    if contacts_yaml is not None:
        (tmp_path / "contacts.yaml").write_text(contacts_yaml)
        cfg.notify.contacts_file = str(tmp_path / "contacts.yaml")
    calls = desktop_calls if desktop_calls is not None else []

    async def desktop(title, body):
        calls.append((title, body))
        return True

    store = Store(":memory:")
    return (
        Notifier(cfg, store, Tenants(cfg), call_tool=call_tool, desktop=desktop),
        store,
        calls,
    )


async def test_local_me_is_a_desktop_toast_and_is_recorded(cfg, tmp_path):
    cfg.notify.default = ["me"]
    n, store, calls = _notifier(cfg, tmp_path)
    store.insert(_parked())
    out = await n.notify(_parked(), models.DONE)
    assert [d["method"] for d in out["deliveries"]] == ["desktop"] and calls
    assert SECRET_RESULT not in calls[0][0] + calls[0][1]
    rec = store.notifications("P-1234abcd")
    assert rec[0]["contact"] == "me" and rec[0]["ok"] is True


async def test_event_filter(cfg, tmp_path):
    cfg.notify.on = ["failed"]
    n, store, _ = _notifier(cfg, tmp_path)
    out = await n.notify(_parked(), models.DONE)
    assert out["skipped"] == "event not in [notify].on"
    assert store.notifications("P-1234abcd") == []


async def test_empty_recipient_list_does_not_log_a_delivery_failure(
    cfg, tmp_path, caplog
):
    n, store, calls = _notifier(cfg, tmp_path)
    store.insert(_parked())
    assert await n.notify(_parked(notify=[]), models.DONE) == {
        "event": "done",
        "deliveries": [],
    }
    assert store.notifications("P-1234abcd") == [] and calls == []
    assert not caplog.records


async def test_slack_and_signed_webhook_contacts(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("NOTIFY_SECRET", "s3cret")
    cfg.notify.webhook_secret = "${NOTIFY_SECRET}"
    cfg.wakers.retries = 1
    with Stub() as stub:
        monkeypatch.setenv("SLACK_URL", stub.url + "/slack")
        n, store, _ = _notifier(
            cfg,
            tmp_path,
            f"""
contacts:
  - id: team
    method: slack
    address: ${{SLACK_URL}}
  - id: hook
    method: webhook
    address: {stub.url}/hook
""",
        )
        out = await n.notify(_parked(notify=["team", "hook"]), models.DONE)
    assert all(d["ok"] for d in out["deliveries"]), out
    slack, hook = stub.requests
    assert (
        slack["path"] == "/slack"
        and "Job (P-1234abcd) is done" in slack["json"]["text"]
    )
    expected_signature = "sha256=" + hmac.digest(b"s3cret", hook["raw"], "sha256").hex()
    assert hook["headers"]["x-taskparking-signature"] == expected_signature
    assert (
        hook["json"]["park_id"] == "P-1234abcd"
        and hook["json"]["event"] == "taskparking.park.done"
    )
    for r in stub.requests:
        assert SECRET_RESULT.encode() not in r["raw"]


async def test_email_via_mcp_route_and_missing_route(cfg, tmp_path):
    sent = []

    async def call_tool(server, tool, args):
        sent.append((server, tool, args))
        return {"ok": True}

    cfg.notify.routes = {
        "email": {
            "mcp": {
                "server": "mail",
                "tool": "send_email",
                "args": {"to": "{address}", "subject": "{title}", "text": "{body}"},
            }
        }
    }
    n, store, _ = _notifier(
        cfg,
        tmp_path,
        """
contacts:
  - id: boss
    name: Boss
    method: email
    address: boss@example.com
""",
        call_tool=call_tool,
    )
    out = await n.notify(_parked(notify=["boss"]), models.FAILED)
    assert out["deliveries"][0]["ok"], out
    server, tool, args = sent[0]
    assert (server, tool, args["to"]) == ("mail", "send_email", "boss@example.com")
    assert "failed" in args["subject"] and SECRET_RESULT not in args["text"]

    # a method with no route is reported, not sent, and never raises
    cfg.notify.routes = {}
    n2, _, _ = _notifier(
        cfg, tmp_path, "contacts:\n  - id: boss\n    method: desktop\n"
    )
    from taskparking.contacts import Contact

    result = await n2._deliver(
        Contact("x", "sms", "+1555"),
        _parked(),
        "done",
        "t",
        "b",
        n2.tenants.get("local"),
    )
    assert result.state == "failed" and "notify.routes.sms" in result.detail


@pytest.mark.parametrize("with_empty_args", [False, True])
async def test_mcp_route_distinguishes_empty_args_from_omission(
    cfg, tmp_path, with_empty_args
):
    calls = []

    async def call_tool(server, tool, args):
        calls.append((server, tool, args))

    spec = {"server": "mail", "tool": "send"}
    if with_empty_args:
        spec["args"] = {}
    cfg.notify.routes = {"email": {"mcp": spec}}
    n, _, _ = _notifier(
        cfg,
        tmp_path,
        "contacts:\n  - id: a\n    method: email\n    address: a@example.org\n",
        call_tool=call_tool,
    )
    p = _parked(notify=["a"])
    out = await n.notify(p, models.DONE)
    title, body = message(p, models.DONE, local=True)
    expected = (
        {}
        if with_empty_args
        else {"to": "a@example.org", "subject": title, "body": body}
    )
    assert calls == [("mail", "send", expected)]
    assert out["deliveries"][0]["state"] == "delivered"


async def test_malformed_mcp_route_does_not_dispatch(cfg, tmp_path):
    async def call_tool(*_args):
        pytest.fail("malformed route dispatched an MCP tool")

    cfg.notify.routes = {"email": {"mcp": {"server": "mail", "tool": "send"}}}
    n, store, _ = _notifier(
        cfg,
        tmp_path,
        "contacts:\n  - id: a\n    method: email\n    address: a@example.org\n",
        call_tool=call_tool,
    )
    settings = n.tenants.get(models.LOCAL_TENANT)
    settings.routes["email"]["mcp"]["args"] = []
    p = _parked(notify=["a"])
    store.insert(p)
    out = await n.notify(p, models.DONE)
    (delivery,) = out["deliveries"]
    assert delivery["state"] == "failed"
    assert (
        delivery["detail"]
        == "ContactsError: [notify.routes.email].mcp.args must be a table"
    )
    assert store.notifications(p.id)[0]["detail"] == delivery["detail"]


async def test_email_via_webhook_route(cfg, tmp_path):
    cfg.wakers.retries = 1
    with Stub() as stub:
        cfg.notify.routes = {"email": {"webhook": stub.url + "/mail"}}
        n, _, _ = _notifier(
            cfg,
            tmp_path,
            "contacts:\n  - id: a\n    method: email\n    address: a@example.org\n",
        )
        out = await n.notify(_parked(notify=["a"]), models.DONE)
    assert out["deliveries"][0]["ok"]
    assert (
        stub.requests[0]["json"]["address"] == "a@example.org"
        and stub.requests[0]["json"]["method"] == "email"
    )


async def test_failed_delivery_is_recorded_not_raised(cfg, tmp_path):
    cfg.wakers.retries = 1
    with Stub([(500, {"no": 1})]) as stub:
        n, store, _ = _notifier(
            cfg,
            tmp_path,
            f"contacts:\n  - id: hook\n    method: webhook\n    address: {stub.url}\n",
        )
        store.insert(_parked())
        out = await n.notify(_parked(notify=["hook"]), models.DONE)
    assert (
        out["deliveries"][0]["ok"] is False
        and "HTTP 500" in out["deliveries"][0]["detail"]
    )
    assert store.notifications("P-1234abcd")[0]["ok"] is False


async def test_timed_out_delivery_does_not_skip_the_next_recipient(
    cfg, tmp_path, monkeypatch
):
    from taskparking import notifier

    monkeypatch.setattr(notifier, "DELIVERY_TIMEOUT_S", 0.02)
    n, store, _ = _notifier(cfg, tmp_path)
    cancelled = asyncio.Event()

    async def stalled_desktop(_title, _body):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    n.desktop = stalled_desktop
    p = _parked(notify=["me", "log"])
    store.insert(p)
    out = await n.notify(p, models.DONE)
    assert cancelled.is_set()
    assert [(d["contact"], d["state"]) for d in out["deliveries"]] == [
        ("me", "failed"),
        ("log", "delivered"),
    ]
    rows = store.notifications(p.id)
    assert [(r["contact"], r["ok"]) for r in rows] == [("me", False), ("log", True)]
    assert rows[0]["detail"] == "delivery not confirmed within 0.02s"


async def test_hosted_desktop_is_queued_not_delivered(cfg, tmp_path, caplog):
    n, store, calls = _notifier(
        cfg, tmp_path, "contacts:\n  - id: laptop\n    method: desktop\n"
    )
    p = _parked(
        tenant="acme", user_id="alice", origin_machine="laptop", notify=["laptop"]
    )
    store.insert(p)
    now = n.now()
    store.touch_relay("acme", "alice", "laptop", now)
    out = await n.notify(p, models.DONE)
    (delivery,) = out["deliveries"]
    assert delivery["state"] == "queued" and delivery["ok"] is False
    job = store.open_relay_job(p.id, "notify")
    assert job["id"] == delivery["relay_job_id"] and job["machine"] == "laptop"
    (row,) = store.notifications(p.id)
    assert (
        row["ok"] is False
        and row["detail"] == f"queued for relay as {job['id']}; delivery not confirmed"
    )
    assert calls == [] and "no notification was delivered" not in caplog.text


async def test_hosted_test_desktop_does_not_enqueue_a_fake_park(
    cfg, tmp_path, monkeypatch
):
    n, store, _ = _notifier(
        cfg, tmp_path, "contacts:\n  - id: laptop\n    method: desktop\n"
    )

    def unexpected_lookup(*_args):
        pytest.fail("test desktop tried to look up a relay without a real recipient")

    monkeypatch.setattr(store, "relays", unexpected_lookup)
    with pytest.raises(ContactsError, match="no signed-in recipient for 'me'"):
        await n.send_test("acme", ["me"])
    out = await n.send_test("acme", ["laptop"])
    (delivery,) = out["deliveries"]
    assert delivery["state"] == "failed"
    assert (
        delivery["detail"]
        == "hosted desktop delivery requires a park owned by the recipient"
    )


# -- daemon integration ----------------------------------------------------------------------


async def test_explicit_missing_contacts_file_rejects_selected_contacts(
    cfg, make_daemon, handoff, origin
):
    cfg.notify.contacts_file = "explicit-missing.yaml"
    with pytest.raises(
        ContactsError,
        match=r"explicit-missing\.yaml: configured contacts file not found",
    ):
        Tenants(cfg).get(models.LOCAL_TENANT)
    d = make_daemon()
    with pytest.raises(ValueError, match="cannot check notify ids"):
        await d.park(
            handoff, {"kind": "timer", "in_seconds": 5}, origin=origin, notify=["log"]
        )


async def test_park_rejects_unknown_contact_and_cleans_label(
    make_daemon, handoff, origin
):
    d = make_daemon()
    with pytest.raises(ValueError, match="unknown contact id"):
        await d.park(
            handoff,
            {"kind": "timer", "in_seconds": 5},
            origin=origin,
            notify=["evil@example.com"],
        )
    out = await d.park(
        handoff,
        {"kind": "timer", "in_seconds": 5},
        origin=origin,
        notify=["log"],
        label="  Ping <!channel>\n *now* @here  " + "x" * 200,
    )
    p = d.store.get(out["parked_id"])
    assert p.notify == ["log"]
    assert (
        "<" not in p.label
        and "@" not in p.label
        and "\n" not in p.label
        and len(p.label) <= 80
    )


async def test_watcher_notifies_after_wake_and_on_wake_failure(
    make_daemon, clock, registry, handoff, origin
):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, origin=origin)
    clock.advance(6)
    await d.tick()
    await d.watcher.drain()
    rec = d.store.notifications(out["parked_id"])
    assert [(r["event"], r["contact"]) for r in rec] == [("done", "log")]

    class Boom:
        name = "boom"

        async def fire(self, ctx):
            raise RuntimeError("no")

    registry.register(Boom())
    out2 = await d.park(
        handoff, {"kind": "timer", "in_seconds": 5}, origin=origin, waker="boom"
    )
    clock.advance(6)
    await d.tick()
    await d.watcher.drain()
    assert d.store.get(out2["parked_id"]).status == models.WAKE_FAILED
    assert [r["event"] for r in d.store.notifications(out2["parked_id"])] == [
        "wake_failed"
    ]


async def test_tenant_folder_overrides(cfg, tmp_path):
    cfg.targets = {"shared": {"type": "webhook", "url": "https://shared.example"}}
    folder = cfg.tenants_dir / "acme"
    folder.mkdir(parents=True)
    (folder / "contacts.yaml").write_text(
        "contacts:\n  - id: ops\n    method: webhook\n    address: https://ops\n"
    )
    (folder / "wakers.toml").write_text(
        '[notify]\ndefault = ["ops"]\n[targets.copilot]\ntype = "power_automate"\nurl = "https://flow"\n'
    )
    t = Tenants(cfg)
    acme = t.get("acme")
    assert acme.notify_default == ["ops"] and set(acme.targets) == {"shared", "copilot"}
    assert t.get("other").notify_default == ["log"]  # no folder: main config
    (folder / "wakers.toml").write_text("[surprise]\nx = 1\n")
    with pytest.raises(ContactsError, match="unknown sections"):
        t.get("acme")
    with pytest.raises(ValueError):
        t.get("../etc")


async def test_notify_test_command(make_daemon):
    d = make_daemon()
    out = await d.notify_test(["log"])
    assert out["deliveries"][0]["ok"]
    with pytest.raises(ContactsError):
        await d.notify_test(["nope"])


def test_old_wakers_notify_section_is_rejected(tmp_path):
    from taskparking.config import load_config

    p = tmp_path / "c.toml"
    p.write_text("[wakers.notify]\ndesktop = true\n")
    with pytest.raises(ValueError, match="replaced by \\[notify\\]"):
        load_config(p)
    p.write_text(
        '[notify]\ncontacts_file = "c.yaml"\ndefault = ["a"]\non = ["DONE"]\n'
        '[notify.routes.email]\nwebhook = "https://x"\n'
    )
    cfg = load_config(p)
    assert (
        cfg.notify.on == ["done"]
        and cfg.notify.routes["email"]["webhook"] == "https://x"
    )
    assert cfg.resolve_path(cfg.notify.contacts_file) == tmp_path / "c.yaml"
    json.dumps(cfg.notify.__dict__)
