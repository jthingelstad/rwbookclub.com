"""Member-scoped meeting outreach composition and delivery."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime

from agent import clock, clubdb, corpus_read, db, identities, oliver
from agent.club import meeting_campaign, meeting_rules
from agent.mail import outbound

log = logging.getLogger("oliver.outreach")


async def send_roll_call_email(
    member: dict, status: dict, *, idempotency_key: str | None = None
) -> dict | None:
    email = identities.email_for_member(member["slug"])
    if not email:
        return None
    meeting = status["meeting"]
    title = (meeting.get("book") or {}).get("title") or "the next meeting"
    subject = meeting_rules.roll_call_subject(status)
    timing = meeting_rules.days_until_text(meeting["date"])
    counts = status["counts"]
    picker = ", ".join(meeting.get("pickerNames") or [])
    body = await asyncio.to_thread(
        oliver.compose,
        "roll-call email asking a club member whether they can attend the next meeting",
        {
            "recipient name": member["name"],
            "book": title,
            "meeting date": meeting["date"] + (f" ({timing})" if timing else ""),
            "picker": picker or None,
            "picker rule": "the picker needs to be able to attend" if picker else None,
            "how to respond": "reply yes, no, or unsure and Oliver updates the roll-call tracker",
            "current responses": (
                f"{counts['yes']} yes, {counts['no']} no, {counts['unsure']} unsure, "
                f"{counts['pending']} pending; {counts['quorumRequired']} yes responses needed"
            ),
        },
        fallback=meeting_rules.roll_call_email_body(member["name"], status),
        medium="email",
    )
    meeting_id = meeting["meetingId"]
    member_id = clubdb.lookup_member_id(member["slug"])
    if meeting_id is None or member_id is None:
        return None
    sent_email = await asyncio.to_thread(
        outbound.send,
        to=[email["email"]],
        subject=subject,
        body=body,
        idempotency_key=idempotency_key,
        policy="linked_member",
    )
    await asyncio.to_thread(
        db.record_attendance_request,
        meeting_id,
        member_id,
        actor="oliver",
        surface="email",
    )
    db.add_activity(
        "email_sent",
        "Roll-call email sent",
        f"Member: {member['slug']}\nTo: {email['email']}\nSubject: {subject}",
    )
    return sent_email


async def send_reading_checkin_email(
    member: dict,
    meeting: dict,
    *,
    note: str | None = None,
    idempotency_key: str | None = None,
) -> dict | None:
    email = identities.email_for_member(member["slug"])
    if not email:
        return None
    title = (meeting.get("book") or {}).get("title") or "the current book"
    subject = f"Reading check-in: {title}"
    timing = meeting_rules.days_until_text(meeting["date"])
    body = await asyncio.to_thread(
        oliver.compose,
        "short reading check-in email asking a club member how far along they are in the book",
        {
            "recipient name": member["name"],
            "book": title,
            "meeting date": meeting["date"] + (f" ({timing})" if timing else ""),
            "how to respond": (
                'reply briefly like "halfway and on track", "page 120, behind", or "finished" '
                "and Oliver updates the tracker"
            ),
            "extra note": note,
        },
        fallback=meeting_rules.reading_checkin_email_body(member["name"], meeting, note=note),
        medium="email",
    )
    meeting_id = meeting["meetingId"]
    member_id = clubdb.lookup_member_id(member["slug"])
    if meeting_id is None or member_id is None:
        return None
    sent = await asyncio.to_thread(
        outbound.send,
        to=[email["email"]],
        subject=subject,
        body=body,
        idempotency_key=idempotency_key,
        policy="linked_member",
    )
    await asyncio.to_thread(
        db.record_reading_request,
        meeting_id,
        member_id,
        actor="oliver",
        surface="email",
    )
    db.add_activity(
        "email_sent",
        "Reading check-in email sent",
        f"Member: {member['slug']}\nTo: {email['email']}\nSubject: {subject}\nEmail ID: {sent.get('emailId')}",
    )
    return sent


# Oliver runs meeting prep once a day, at this local hour, so the per-member evaluation (and its
# decision calls) happen on a daily cadence rather than on every hourly scheduler tick.
MEETING_OUTREACH_HOUR = 9  # America/Chicago


def _key_prefix(meeting_id: int, kind: str, slug: str) -> str:
    return f"email:meeting-outreach:{meeting_id}:{kind}:{slug}:"


def outreach_key(meeting_id: int, kind: str, slug: str, today: date) -> str:
    """The outbox key for one outreach email: one of a kind, per member, per meeting, per club day.

    The day is what makes a key unrepeatable. The key used to end in the member's ask count, and the
    outbox refuses a key it has already seen with a different body (every body is newly composed).
    When the counts for a meeting were set back to 0, each morning's kickoff took the key of an
    email delivered weeks before, so no roll call went out for a fortnight (issue #108). The run is
    once a day; `outreach_plan` and `_earlier_intent` hold the floor between asks.
    """
    return _key_prefix(meeting_id, kind, slug) + today.isoformat()


# Sent nothing and never will: a new email may go.
_SPENT = {"dead", "suppressed"}
# Went, or may have gone: the ask it was, for as long as the floor between asks.
_WENT = {"delivered", "uncertain"}


def _club_day(stamp: str | None) -> date | None:
    try:
        return datetime.fromisoformat(stamp or "").astimezone(clock.tz()).date()
    except ValueError:
        return None


def _earlier_intent(meeting_id: int, kind: str, slug: str, today: date) -> dict | None:
    """The outbox row that already is this ask, if there is one.

    The member's status is not the only record of an ask. A send that fails on the way out stays in
    the outbox and the hourly drain delivers it, and the drain records no request, so the status
    still reads "never asked". With a key per day that would let a second email out. So the outbox
    is read first, by what happened to each row and when, not by the day in its key: an email queued
    on Monday can be delivered on Friday if Oliver was stopped in between.

    - still on its way (any state but the four named above): the ask, whatever its age;
    - delivered, or uncertain: the ask if that was inside the floor between asks;
    - dead or suppressed: nothing went.
    """
    for row in db.outbox_by_key_prefix(_key_prefix(meeting_id, kind, slug)):
        state = row["status"]
        if state in _SPENT:
            continue
        if state not in _WENT:
            return row
        day = _club_day(row["delivered_at"] or row["updated_at"])
        if day and (today - day).days < meeting_campaign.MIN_DAYS_BETWEEN_OUTREACH:
            return row
    return None


async def run(meeting: dict, status: dict) -> int:
    """Autonomous per-member meeting prep: roll call until attendance is answered, then reading
    check-ins until finished — email only, no admin needed.

    `meeting_campaign.outreach_plan` applies the hard rails (2-week window, the 3-day floor, and the
    ceiling/kickoff that sets `mustReach`); for the discretionary middle cases Oliver decides via
    `oliver.decide_outreach`. Reuses the existing per-member senders, which compose the email and
    record the `attendance_request` / `reading_request` event. Returns the number of emails sent.
    """
    campaign = await asyncio.to_thread(meeting_campaign.snapshot)
    today = clock.club_now().date()
    plan = meeting_campaign.outreach_plan(campaign, today=today)
    posted = 0
    failed: list[str] = []
    for cand in plan:
        slug = cand["memberSlug"]
        member = corpus_read.find_member(slug)
        if not member or not identities.email_for_member(slug):
            continue
        earlier = await asyncio.to_thread(
            _earlier_intent, meeting["meetingId"], cand["kind"], slug, today
        )
        if earlier:
            if earlier["status"] == "delivered":
                # Delivered by the drain after its send failed: write down the ask it was.
                record = (
                    db.record_attendance_request
                    if cand["kind"] == "attendance"
                    else db.record_reading_request
                )
                await asyncio.to_thread(
                    record, meeting["meetingId"], cand["memberId"], actor="oliver", surface="email"
                )
            continue
        reach = cand["mustReach"] or await asyncio.to_thread(oliver.decide_outreach, cand)
        if not reach:
            continue
        key = outreach_key(meeting["meetingId"], cand["kind"], slug, today)
        try:
            if cand["kind"] == "attendance":
                sent = await send_roll_call_email(member, status, idempotency_key=key)
            else:
                sent = await send_reading_checkin_email(
                    member,
                    meeting,
                    note="Automated reading check-in.",
                    idempotency_key=key,
                )
        except Exception:
            log.exception("meeting outreach (%s) failed for %s", cand["kind"], slug)
            failed.append(f"{slug} ({cand['kind']})")
            continue
        if sent:
            db.add_activity(
                "meeting_outreach",
                f"Meeting {cand['kind']} outreach sent",
                f"Member: {slug}\nKind: {cand['kind']}\n"
                f"Reason: {'forced' if cand['mustReach'] else 'Oliver chose to reach out'}\n"
                f"Meeting: {meeting['meetingKey']}",
            )
            posted += 1
    if failed:
        # One warning a run, so a morning where the emails did not go out shows in Oliver's health
        # (warnings in 7 days) and in #oliver-log, not only as tracebacks in oliver.err.
        db.add_activity(
            "warning",
            "Meeting outreach failed",
            f"{len(failed)} of {len(plan)} meeting-prep emails were not sent: "
            f"{', '.join(failed)}\nMeeting: {meeting['meetingKey']}\nSee oliver.err.",
        )
    return posted
