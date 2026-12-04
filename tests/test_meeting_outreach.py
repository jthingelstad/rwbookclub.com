"""The autonomous outreach engine: Oliver's per-member REACH/WAIT call + the scheduler dispatch.

`decide_outreach` is Oliver's judgment (stub the underlying LLM call). `_run_meeting_outreach` is the
scheduler glue: for each candidate from outreach_plan it forces the mustReach ones, consults Oliver on
the rest, routes attendance vs reading to the right sender, and lets those senders record the
attendance_request / reading_request events. The plan is stubbed so the test is date-independent.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta, timezone

from agent import clock, clubdb, identities, oliver
from agent.club import meeting_campaign, meeting_rules, outreach

# ── oliver.decide_outreach ──────────────────────────────────────────────────


def test_decide_outreach_reach(monkeypatch):
    monkeypatch.setattr(oliver, "complete", lambda *a, **k: "REACH")
    assert oliver.decide_outreach({"kind": "attendance", "member": "Tom"}) is True


def test_decide_outreach_wait(monkeypatch):
    monkeypatch.setattr(oliver, "complete", lambda *a, **k: "WAIT — they were just asked")
    assert oliver.decide_outreach({"kind": "reading", "member": "Tom"}) is False


def test_decide_outreach_fails_open_to_reach(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("api down")

    monkeypatch.setattr(oliver, "complete", boom)
    assert oliver.decide_outreach({"kind": "attendance", "member": "Tom"}) is True


def test_decide_outreach_ambiguous_defaults_to_reach(monkeypatch):
    monkeypatch.setattr(oliver, "complete", lambda *a, **k: "hmm, hard to say")
    assert oliver.decide_outreach({"kind": "reading", "member": "Tom"}) is True


# ── _run_meeting_outreach dispatch ──────────────────────────────────────────


def _setup(fresh_db, monkeypatch, *, decide, stub_send=True):
    """Seed two reachable members + a fixed plan; stub the LLM + the email send. Returns helpers.

    With ``stub_send=False`` the real ``outbound.send`` and outbox run, and the test stubs the
    provider instead."""
    db = fresh_db
    identities.link_member_email("jamie@example.test", "jamie")
    identities.link_member_email("tom@example.test", "tom")
    meeting = meeting_rules.next_meeting()
    status = meeting_rules.meeting_status(meeting["meetingId"])
    jamie, tom = clubdb.lookup_member_id("jamie"), clubdb.lookup_member_id("tom")
    plan = [
        {
            "memberSlug": "jamie",
            "memberId": jamie,
            "member": "Jamie",
            "kind": "attendance",
            "mustReach": True,
            "attendance": "pending",
            "reading": "unknown",
            "daysUntilMeeting": 8,
            "daysSinceLastAsk": None,
            "asksSoFar": 0,
            "readingProgress": None,
        },
        {
            "memberSlug": "tom",
            "memberId": tom,
            "member": "Tom",
            "kind": "reading",
            "mustReach": False,
            "attendance": "yes",
            "reading": "behind",
            "daysUntilMeeting": 8,
            "daysSinceLastAsk": 4,
            "asksSoFar": 1,
            "readingProgress": "halfway",
        },
    ]
    consulted = []
    monkeypatch.setattr(meeting_campaign, "snapshot", lambda: {})
    monkeypatch.setattr(meeting_campaign, "outreach_plan", lambda data, *, today=None: plan)
    monkeypatch.setattr(
        oliver, "decide_outreach", lambda c: consulted.append(c["memberSlug"]) or decide
    )
    monkeypatch.setattr(oliver, "compose", lambda *a, **k: "Email body.")  # no real LLM
    sent = []
    if stub_send:
        monkeypatch.setattr(
            outreach.outbound, "send", lambda **kw: sent.append(kw) or {"emailId": f"e{len(sent)}"}
        )
    return db, meeting, status, jamie, tom, consulted, sent


def test_dispatch_forces_mustreach_and_consults_oliver_for_the_rest(fresh_db, monkeypatch):
    db, meeting, status, jamie, tom, consulted, sent = _setup(fresh_db, monkeypatch, decide=True)
    mid = meeting["meetingId"]

    posted = asyncio.run(outreach.run(meeting, status))

    assert posted == 2
    # Oliver was asked ONLY about the discretionary candidate (tom); jamie was forced (mustReach).
    assert consulted == ["tom"]
    assert sorted(s["to"][0] for s in sent) == ["jamie@example.test", "tom@example.test"]
    # The senders recorded the right events on the timeline.
    assert db.meeting_events(mid, member_id=jamie, kind="attendance_requested")
    assert db.meeting_events(mid, member_id=tom, kind="reading_requested")
    # Email-only: the autonomous path opens no Discord roll call.
    assert db.current_roll_call(mid) is None


def test_dispatch_respects_oliver_waiting(fresh_db, monkeypatch):
    db, meeting, status, jamie, tom, consulted, sent = _setup(fresh_db, monkeypatch, decide=False)
    mid = meeting["meetingId"]

    posted = asyncio.run(outreach.run(meeting, status))

    # Only the forced (mustReach) attendance email goes out; Oliver chose WAIT for tom's reading.
    assert posted == 1
    assert consulted == ["tom"]
    assert [s["to"][0] for s in sent] == ["jamie@example.test"]
    assert db.meeting_events(mid, member_id=jamie, kind="attendance_requested")
    assert db.meeting_events(mid, member_id=tom, kind="reading_requested") == []


# ── the outbox key (issue #108) ─────────────────────────────────────────────


def _warnings(db):
    with db.connect() as conn:
        return [
            dict(r)
            for r in conn.execute("SELECT title, body FROM activity_events WHERE kind = 'warning'")
        ]


def test_roll_call_goes_out_again_after_the_ask_counts_are_set_back(fresh_db, monkeypatch):
    """Issue #108. The October roll calls were filed under the next meeting, and a correction set
    that meeting's ask counts back to 0. The key ended in the ask count, so every morning of the
    real two-week window took the key of an email delivered weeks before, the outbox refused the
    newly composed body, and no member was asked. The real outbox is used here on purpose."""
    db, meeting, status, jamie, _tom, _consulted, _sent = _setup(
        fresh_db, monkeypatch, decide=False, stub_send=False
    )
    mid = meeting["meetingId"]
    plan = [
        {
            "memberSlug": "jamie",
            "memberId": jamie,
            "member": "Jamie",
            "kind": "attendance",
            "mustReach": True,
            "attendance": "pending",
            "reading": "unknown",
            "daysUntilMeeting": 8,
            "daysSinceLastAsk": None,
            "asksSoFar": 0,  # what the plan read on both mornings
            "readingProgress": None,
        }
    ]
    monkeypatch.setattr(meeting_campaign, "outreach_plan", lambda data, *, today=None: plan)
    bodies = iter(["Can you make it?", "Checking in: can you make it?"])  # composed anew each time
    monkeypatch.setattr(oliver, "compose", lambda *a, **k: next(bodies))
    delivered = []
    monkeypatch.setattr(
        outreach.outbound.email_jmap,
        "send_email",
        lambda **kw: delivered.append(kw) or {"emailId": f"e{len(delivered)}"},
    )
    first_morning = clock.club_now()
    monkeypatch.setattr(clock, "club_now", lambda: first_morning)

    assert asyncio.run(outreach.run(meeting, status)) == 1

    with db.connect() as conn:
        # The outbox stamps rows with the wall clock and the club clock is frozen here: put the
        # delivery on the first morning, where it happened.
        stamp = first_morning.astimezone(timezone.utc).isoformat()
        conn.execute("UPDATE outbox_messages SET delivered_at = ?, updated_at = ?", (stamp, stamp))
        # The correction: counts and last-asked dates back to nothing.
        conn.execute(
            "UPDATE meeting_member_status SET attendance_asks = 0, last_asked_at = NULL "
            "WHERE meeting_id = ?",
            (mid,),
        )
    monkeypatch.setattr(clock, "club_now", lambda: first_morning + timedelta(days=28))

    assert asyncio.run(outreach.run(meeting, status)) == 1

    assert [d["to"] for d in delivered] == [["jamie@example.test"], ["jamie@example.test"]]
    assert len(db.meeting_events(mid, member_id=jamie, kind="attendance_requested")) == 2
    assert _warnings(db) == []


def test_the_key_is_one_per_member_kind_meeting_and_club_day(fresh_db, monkeypatch):
    """What the key still holds: the same email asked for twice in a day is one outbox row."""
    _db, meeting, _status, _jamie, _tom, _consulted, _sent = _setup(
        fresh_db, monkeypatch, decide=False
    )
    today = clock.club_today()
    mid = meeting["meetingId"]

    assert outreach.outreach_key(mid, "attendance", "jamie", today) == outreach.outreach_key(
        mid, "attendance", "jamie", today
    )
    keys = {
        outreach.outreach_key(mid, "attendance", "jamie", today),
        outreach.outreach_key(mid, "reading", "jamie", today),
        outreach.outreach_key(mid, "attendance", "tom", today),
        outreach.outreach_key(mid + 1, "attendance", "jamie", today),
        outreach.outreach_key(mid, "attendance", "jamie", today + timedelta(days=1)),
    }
    assert len(keys) == 5


def test_a_failed_send_is_a_warning_in_olivers_health(fresh_db, monkeypatch):
    """Five tracebacks a morning in oliver.err reached nobody for two weeks. One warning a run does:
    health counts warnings in 7 days, and the morning digest reads that count."""
    db, meeting, status, _jamie, _tom, _consulted, _sent = _setup(
        fresh_db, monkeypatch, decide=True
    )

    def refuse(**kw):
        raise ValueError("outbox idempotency key was reused with a different payload")

    monkeypatch.setattr(outreach.outbound, "send", refuse)

    assert asyncio.run(outreach.run(meeting, status)) == 0

    warnings = _warnings(db)
    assert [w["title"] for w in warnings] == ["Meeting outreach failed"]
    assert "2 of 2" in warnings[0]["body"]
    assert "jamie (attendance)" in warnings[0]["body"]
    assert "tom (reading)" in warnings[0]["body"]


# ── an ask the outbox already holds (the drain records no request) ─────────


def _held(db, meeting, *, queued_days_ago, status, settled_days_ago=None):
    """An outreach email for jamie, queued `queued_days_ago`, left in the outbox in `status`.
    `settled_days_ago` is when it was delivered or last touched (default: the day it was queued)."""
    settled = queued_days_ago if settled_days_ago is None else settled_days_ago
    key = outreach.outreach_key(
        meeting["meetingId"],
        "attendance",
        "jamie",
        clock.club_today() - timedelta(days=queued_days_ago),
    )
    db.enqueue_outbox(
        kind="email",
        payload_json=json.dumps({"to": ["jamie@example.test"], "subject": "Roll call"}),
        idempotency_key=key,
    )
    stamp = (clock.club_now() - timedelta(days=settled)).astimezone(timezone.utc).isoformat()
    with db.connect() as conn:
        conn.execute(
            "UPDATE outbox_messages SET status = ?, updated_at = ?, delivered_at = ? "
            "WHERE idempotency_key = ?",
            (status, stamp, stamp if status == "delivered" else None, key),
        )


def test_an_email_the_drain_delivered_is_recorded_not_sent_again(fresh_db, monkeypatch):
    """Yesterday's send failed on the way out and the drain delivered it. The drain records no
    request, so the status still reads "never asked": the ask is written down, and no second
    email goes the next morning."""
    db, meeting, status, jamie, _tom, _consulted, sent = _setup(fresh_db, monkeypatch, decide=False)
    mid = meeting["meetingId"]
    _held(db, meeting, queued_days_ago=1, status="delivered")

    assert asyncio.run(outreach.run(meeting, status)) == 0

    assert sent == []
    assert len(db.meeting_events(mid, member_id=jamie, kind="attendance_requested")) == 1
    assert _warnings(db) == []


def test_an_email_still_on_its_way_is_left_to_the_outbox(fresh_db, monkeypatch):
    db, meeting, status, jamie, _tom, _consulted, sent = _setup(fresh_db, monkeypatch, decide=False)
    mid = meeting["meetingId"]
    _held(db, meeting, queued_days_ago=2, status="retry")

    assert asyncio.run(outreach.run(meeting, status)) == 0

    assert sent == []
    assert db.meeting_events(mid, member_id=jamie, kind="attendance_requested") == []


def test_an_email_delivered_late_counts_from_the_day_it_was_delivered(fresh_db, monkeypatch):
    """Oliver was stopped for five days with an email queued, and the drain delivered it on the
    way back up. Its key carries the day it was queued; the ask is the day it arrived."""
    db, meeting, status, jamie, _tom, _consulted, sent = _setup(fresh_db, monkeypatch, decide=False)
    mid = meeting["meetingId"]
    _held(db, meeting, queued_days_ago=5, status="delivered", settled_days_ago=0)

    assert asyncio.run(outreach.run(meeting, status)) == 0

    assert sent == []
    assert len(db.meeting_events(mid, member_id=jamie, kind="attendance_requested")) == 1


def test_an_email_queued_days_ago_and_still_waiting_holds_the_next_one(fresh_db, monkeypatch):
    db, meeting, status, _jamie, _tom, _consulted, sent = _setup(
        fresh_db, monkeypatch, decide=False
    )
    _held(db, meeting, queued_days_ago=5, status="retry")

    assert asyncio.run(outreach.run(meeting, status)) == 0

    assert sent == []


def test_an_email_that_never_went_does_not_hold_the_next_one_back(fresh_db, monkeypatch):
    """Dead and suppressed rows sent nothing. Neither does an ask older than the floor hold one
    back, delivered or uncertain."""
    floor = meeting_campaign.MIN_DAYS_BETWEEN_OUTREACH
    db, meeting, status, _jamie, _tom, _consulted, sent = _setup(
        fresh_db, monkeypatch, decide=False
    )
    _held(db, meeting, queued_days_ago=1, status="dead")
    _held(db, meeting, queued_days_ago=2, status="suppressed")
    _held(db, meeting, queued_days_ago=floor, status="delivered")
    _held(db, meeting, queued_days_ago=floor + 1, status="uncertain")

    assert asyncio.run(outreach.run(meeting, status)) == 1

    assert [s["to"][0] for s in sent] == ["jamie@example.test"]
