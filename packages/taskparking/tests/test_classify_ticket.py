from taskparking.watcher import classify_ticket


def test_convention_dicts():
    assert classify_ticket({"status": "pending"}) == ("pending", None)
    assert classify_ticket({"status": "done", "result": {"a": 1}}) == ("done", {"a": 1})
    assert classify_ticket({"status": "failed", "error": "x"})[0] == "failed"
    assert classify_ticket({"status": "no_answer", "answer": None})[0] == "failed"


def test_loose_inputs():
    assert classify_ticket("pending") == ("pending", None)
    assert classify_ticket("the answer is 42") == ("done", "the answer is 42")
    assert classify_ticket({"answer": "yes"}) == ("done", {"answer": "yes"})
    assert classify_ticket(7) == ("done", 7)
