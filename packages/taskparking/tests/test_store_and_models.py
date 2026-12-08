from taskparking import models
from taskparking.models import Parked
from taskparking.store import Store


def _p(**kw) -> Parked:
    base = dict(id=models.new_id(), created_at=1.0, handoff="note", wait_kind=models.WAIT_TIMER, wake_at=10.0, next_poll_at=10.0)
    base.update(kw)
    return Parked(**base)


def test_roundtrip_json_fields():
    s = Store(":memory:")
    p = _p(check_args={"ticket_id": "T-1"}, result={"answer": 42})
    s.insert(p)
    got = s.get(p.id)
    assert got is not None
    assert got.check_args == {"ticket_id": "T-1"}
    assert got.result == {"answer": 42}
    assert got.public()["parked_id"] == p.id


def test_due_respects_next_poll_at():
    s = Store(":memory:")
    a, b = _p(next_poll_at=5.0), _p(next_poll_at=50.0)
    s.insert(a)
    s.insert(b)
    assert [x.id for x in s.due(now=10.0)] == [a.id]
    assert [x.id for x in s.due(now=100.0)] == [a.id, b.id]


def test_transition_is_compare_and_swap():
    s = Store(":memory:")
    p = _p()
    s.insert(p)
    assert s.transition(p.id, models.WAITING, models.WAKING, result={"x": 1}) is True
    assert s.transition(p.id, models.WAITING, models.WAKING) is False  # second tick loses
    assert s.get(p.id).status == models.WAKING
    assert s.get(p.id).result == {"x": 1}
    assert s.transition(p.id, models.WAKING, models.DONE, woken_at=99.0) is True
    assert s.get(p.id).woken_at == 99.0


def test_list_filters_and_counts():
    s = Store(":memory:")
    s.insert(_p(upstream_server="expert-desk", wait_kind=models.WAIT_TICKET, check_tool="check_ticket"))
    s.insert(_p(upstream_server="expert-desk", wait_kind=models.WAIT_TICKET, check_tool="check_ticket", status=models.DONE))
    s.insert(_p(upstream_server="other", wait_kind=models.WAIT_TICKET, check_tool="check_ticket"))
    assert len(s.list(upstream_server="expert-desk")) == 2
    assert len(s.list(status=models.WAITING)) == 2
    assert s.active_for_upstream("expert-desk") == 1
    assert s.active_for_upstream("nope") == 0


def test_get_by_webhook_token():
    s = Store(":memory:")
    p = _p(wait_kind=models.WAIT_WEBHOOK, webhook_token="tok", wake_at=None)
    s.insert(p)
    assert s.get_by_webhook_token("tok").id == p.id
    assert s.get_by_webhook_token("nope") is None
