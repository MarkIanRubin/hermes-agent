"""Desktop completion admission uses the owning profile's durable ledger."""
import queue
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools import async_delegation as ad
from tools.process_registry_notifications import format_process_notification
from tui_gateway import server


@contextmanager
def home(path):
    token = set_hermes_home_override(path)
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def seed(path, key):
    event = {"type": "async_delegation", "delegation_id": key, "session_key": "owner",
             "dispatched_at": time.time(), "completed_at": time.time(), "status": "completed",
             "goals": ["Synthetic task"], "results": [{"task_index": 0, "status": "completed",
                                                        "summary": "Genuine result"}]}
    with home(path):
        ad._persist_dispatch(event)
        ad._persist_completion(event, {"results": event["results"]})
    return event


def session(path):
    return {"session_key": "owner", "profile_home": str(path), "history_lock": threading.RLock(),
            "running": False}


def test_profile_completion_is_consumed_once_across_poll_reconnect_resume(tmp_path, monkeypatch):
    launch, profile = tmp_path / "launch", tmp_path / "profile"
    event = seed(profile, "deleg-synthetic")
    registry = SimpleNamespace(completion_queue=queue.Queue())
    emitted, dispatched = [], []
    monkeypatch.setattr(server, "_emit", lambda *a: emitted.append(a))

    def submit(rid, sid, sess, text, **kwargs):
        dispatched.append((text, kwargs))
        sess["running"] = False
        return True

    monkeypatch.setattr(server, "_run_prompt_submit", submit)
    with home(launch):
        for sid in ("poll", "reconnect", "resume"):
            sess = session(profile)
            server._notif_handle_ready(sid, sess, [dict(event)], set(), registry,
                                       format_process_notification, None, owned=True)
            assert not sess["running"]
    assert len(dispatched) == 1
    assert "Genuine result" in dispatched[0][0]
    assert len([e for e in emitted if e[0] == "status.update"]) == 1
    with home(profile):
        assert ad.get_durable_delegation(event["delegation_id"])["delivery_state"] == "delivered"
        assert ad.restore_undelivered_completions(queue.Queue()) == 0
    assert not (launch / "state.db").exists()
    # Upgrade/resume: a pre-fix accepted turn exists in history but its ack was lost.
    from hermes_state import SessionDB
    replay = seed(profile, "deleg-old-ack-gap")
    with home(profile), SessionDB(profile / "state.db") as db:
        db.create_session("owner", source="desktop")
        db.append_messages_batch("owner", [{"role": "user", "content": format_process_notification(replay),
            "display_kind": "async_delegation_complete", "display_metadata": {"delegation_id": replay["delegation_id"]}}])
        resumed = session(profile)
        resumed["history"] = db.get_messages("owner")
    with home(launch):
        server._notif_handle_ready("resumed", resumed, [replay], set(), registry,
                                   format_process_notification, None, owned=True)
    assert len(dispatched) == 1
    with home(profile):
        assert ad.get_durable_delegation(replay["delegation_id"])["delivery_state"] == "delivered"


def test_failed_admission_retries_without_losing_results_or_interim_failures(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    event = seed(profile, "deleg-retry")
    registry = SimpleNamespace(completion_queue=queue.Queue())
    monkeypatch.setattr("tools.process_registry.process_registry", registry)
    monkeypatch.setattr(server, "_emit", lambda *a: None)
    calls = []
    outcomes = iter([False, RuntimeError("transport unavailable"), True, True])

    def submit(rid, sid, sess, text, **kwargs):
        outcome = next(outcomes)
        sess["running"] = False
        if isinstance(outcome, Exception):
            raise outcome
        if outcome:
            calls.append(text)
        return outcome

    monkeypatch.setattr(server, "_run_prompt_submit", submit)
    sess = session(profile)
    with home(tmp_path / "launch"):
        for _ in range(2):
            server._notif_handle_ready("poll", sess, [event], set(), registry,
                                       format_process_notification, None, owned=True)
            assert not sess["running"]
            assert registry.completion_queue.get_nowait() == event
            with home(profile):
                assert ad.get_durable_delegation(event["delegation_id"])["delivery_state"] == "pending"
        # A failure warning shares the ID, but must not consume the final result.
        warning = {**event, "task_failure_notice": True,
                   "results": [{"task_index": 0, "status": "failed", "error": "Needs investigation"}]}
        server._notif_handle_ready("poll", sess, [warning, event, event], set(), registry,
                                   format_process_notification, None, owned=True)
    assert len(calls) == 2
    assert "Needs investigation" in calls[0]
    assert "Genuine result" in calls[1]
    assert not sess["running"]


def test_unseen_safe_session_still_receives_failure_and_final_completion(tmp_path, monkeypatch):
    safe_profile = tmp_path / "safe-profile"
    final = seed(safe_profile, "deleg-safe")
    warning = {**final, "task_failure_notice": True,
               "results": [{"task_index": 0, "status": "failed", "error": "Needs investigation"}]}
    registry = SimpleNamespace(completion_queue=queue.Queue())
    submitted = []
    monkeypatch.setattr(server, "_emit", lambda *a: None)

    def submit(rid, sid, sess, text, **kwargs):
        submitted.append(text)
        sess["running"] = False
        return True

    monkeypatch.setattr(server, "_run_prompt_submit", submit)
    with home(tmp_path / "launch"):
        server._notif_handle_ready("safe", session(safe_profile), [warning, final], set(), registry,
                                   format_process_notification, None, owned=True)
    assert len(submitted) == 2
    assert "Needs investigation" in submitted[0]
    assert "Genuine result" in submitted[1]
    with home(safe_profile):
        assert ad.get_durable_delegation(final["delegation_id"])["delivery_state"] == "delivered"
