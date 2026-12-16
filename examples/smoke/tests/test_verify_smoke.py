import json
import runpy
from pathlib import Path

import pytest

VERIFY = runpy.run_path(str(Path(__file__).resolve().parents[1] / "verify.py"))
PARK_ID = "P-00000001"
RESULT = {"experiment": "alpha", "seed": 42, "value": 0.255521, "duration_s": 90}


@pytest.fixture
def waiting(tmp_path):
    return {
        "id": PARK_ID,
        "status": "waiting",
        "wait_kind": "task",
        "upstream_server": "slow-experiment",
        "upstream_task_id": "test-task",
        "cwd": str(tmp_path),
        "origin_agent": "codex",
        "origin_session_id": "test-session",
        "waker": "command",
        "woken_at": None,
    }


def test_first_hop_matches_reported_waiting_task(tmp_path, waiting):
    check = VERIFY["check_first_hop"]
    assert check(waiting, tmp_path, "codex", f"Parked as {PARK_ID}.") == PARK_ID
    with pytest.raises(ValueError, match="did not report"):
        check(waiting, tmp_path, "codex", "Parked as P-00000002.")
    with pytest.raises(ValueError, match="not a waiting"):
        check(waiting | {"status": "waking"}, tmp_path, "codex", f"Parked as {PARK_ID}.")
    with pytest.raises(ValueError, match="not a waiting"):
        check(waiting | {"origin_session_id": None}, tmp_path, "codex", f"Parked as {PARK_ID}.")


def test_file_written_on_first_hop_is_a_failure(tmp_path, waiting):
    (tmp_path / "alpha.result.json").write_text(json.dumps(RESULT), encoding="utf-8")
    with pytest.raises(ValueError, match="already exists"):
        VERIFY["check_first_hop"](waiting, tmp_path, "codex", f"Parked as {PARK_ID}.")


def test_claude_output_must_match_origin_session(tmp_path, waiting):
    waiting["origin_agent"] = "claude"
    response = {"session_id": "test-session", "is_error": False, "result": f"Parked as {PARK_ID}"}
    check = VERIFY["check_first_hop"]
    assert check(waiting, tmp_path, "claude", json.dumps(response)) == PARK_ID
    response["session_id"] = "someone-else"
    with pytest.raises(ValueError, match="not linked"):
        check(waiting, tmp_path, "claude", json.dumps(response))


def test_result_requires_successful_wake_and_exact_payload(tmp_path, waiting):
    check = VERIFY["check_result"]
    artifact = tmp_path / "alpha.result.json"
    artifact.write_text(json.dumps(RESULT), encoding="utf-8")
    failed = waiting | {"status": "wake_failed", "result": json.dumps(RESULT)}
    with pytest.raises(ValueError, match="wake_failed"):
        check(failed, artifact, 90)
    done = failed | {"status": "done", "woken_at": 1}
    assert check(done, artifact, 90) == RESULT
    with pytest.raises(ValueError, match="wrong stored"):
        check(done | {"result": "{}"}, artifact, 90)
    artifact.write_text('{"experiment": "alpha"}', encoding="utf-8")
    with pytest.raises(ValueError, match="exact experiment"):
        check(done, artifact, 90)
