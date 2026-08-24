"""calendar_data.py — calendar integration. Two providers:
  stub         fake event + RSVP link, default for local dev/testing.
  hello_oscar  real scheduling via the Hello Oscar API (OSCAR_API_BASE_URL),
               which takes a natural-language meeting request (day, start-end
               time, location, attendee) and books it against a fixed
               internal user_id.
Booking is idempotent: the same (customer, start_iso) pair always resolves to
the same `meetings` row instead of creating duplicates on a retried request.
"""
import os
import random
import string
import time
from datetime import datetime, timedelta

import httpx
from postgrest.exceptions import APIError

from app.db import get_client

# Fixed internal Hello Oscar user this bot books meetings as — not
# per-customer, per Sathvik's spec.
OSCAR_USER_ID = 5

# Empirically, a customer inserted moments earlier can still trip
# meetings_customer_id_fkey on the very next request — the row shows up if you
# just check again a moment later, so this is a transient consistency gap
# (Supabase's pooled/replicated Postgres), not a real "customer doesn't
# exist" case. Only reproduces in rapid-fire automated testing (zero delay
# between messages) — never seen in real conversations, where a human
# naturally pauses between replies. Kept short (not >10s total) because the
# Node relay's call to /webhook-sync times out at 15s, and 1-2 LLM calls
# already happen earlier in the same request before this ever runs.
FK_VIOLATION = "23503"
CUSTOMER_FK_RETRY_DELAYS = (1.0, 2.0, 3.0)


def _format_meeting_window(start_iso: str, duration_minutes: int) -> tuple[str, str, str]:
    """Returns (day_name, start_human, end_human), e.g. ("Monday", "5 pm", "5:30 pm")."""
    start = datetime.fromisoformat(start_iso)
    end = start + timedelta(minutes=duration_minutes)

    def fmt(dt: datetime) -> str:
        text = dt.strftime("%I:%M %p").lstrip("0")  # "05:00 PM" -> "5:00 PM"
        return text.replace(":00 ", " ").lower()  # "5:00 pm" -> "5 pm", else keep ":30"

    return start.strftime("%A"), fmt(start), fmt(end)


def book_meeting(
    title: str,
    start_iso: str,
    duration_minutes: int,
    attendee_phone: str,
    customer_id: str,
    location: str | None = None,
    business_name: str | None = None,
    contact_person: str | None = None,
) -> dict:
    idempotency_key = f"{customer_id}:{start_iso}"

    existing = (
        get_client()
        .table("meetings")
        .select("*")
        .eq("idempotency_key", idempotency_key)
        .limit(1)
        .execute()
    )
    if existing.data:
        row = existing.data[0]
        return {
            "id": row["id"],
            "title": row["title"],
            "start_iso": row["start_iso"],
            "duration_minutes": duration_minutes,
            "rsvp_link": row["rsvp_link"],
            "location": row.get("location"),
            "confirmation_message": row.get("confirmation_message"),
        }

    provider = os.environ.get("CALENDAR_PROVIDER", "stub")
    confirmation_message = None

    if provider == "stub":
        fake_id = "evt_" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        rsvp_link = f"https://calendar.app.google/{fake_id}"
        print(f"[calendar:stub] booking \"{title}\" at {start_iso} for {duration_minutes}min (attendee {attendee_phone})")

    elif provider == "hello_oscar":
        day_name, start_human, end_human = _format_meeting_window(start_iso, duration_minutes)
        who = (
            f"{contact_person} from {business_name}"
            if contact_person and business_name
            else (business_name or contact_person or "the customer")
        )
        message = (
            f"Schedule a meeting with Vijender on {day_name} {start_human} to {end_human}"
            + (f" at {location}" if location else "")
            + f". {who} is the one attending."
        )

        # Kept well under the Node relay's ~15s timeout on /webhook-sync — by
        # the time this runs, 1-2 LLM calls have already eaten part of that
        # budget, and the FK-retry loop below may still need its own seconds.
        base_url = os.environ["OSCAR_API_BASE_URL"]
        response = httpx.post(
            f"{base_url}/chat",
            json={"user_id": OSCAR_USER_ID, "message": message},
            timeout=8.0,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("error"):
            raise RuntimeError(f"Hello Oscar API error: {data['error']}")

        confirmation_message = data.get("response")
        # Hello Oscar doesn't return a calendar link — its own natural-language
        # confirmation (above) is the record of what was booked.
        rsvp_link = None

    else:
        raise NotImplementedError(f"CALENDAR_PROVIDER={provider} not implemented yet")

    payload = {
        "customer_id": customer_id,
        "idempotency_key": idempotency_key,
        "start_iso": start_iso,
        "title": title,
        "rsvp_link": rsvp_link,
        "confirmation_message": confirmation_message,
        "status": "confirmed",
        "location": location,
    }

    row = None
    for attempt, delay in enumerate((0, *CUSTOMER_FK_RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        try:
            row = get_client().table("meetings").insert(payload).execute().data[0]
            break
        except APIError as e:
            # meetings' only FK is customer_id -> customers, so the code alone
            # is enough to identify this (constraint name lives in e.message,
            # not e.details — checked against the real error shape below).
            if e.code != FK_VIOLATION or attempt == len(CUSTOMER_FK_RETRY_DELAYS):
                raise
            print(f"[calendar] customer_id {customer_id} not visible yet for meetings insert, retrying (attempt {attempt + 1})")

    return {
        "id": row["id"],
        "title": row["title"],
        "start_iso": row["start_iso"],
        "duration_minutes": duration_minutes,
        "rsvp_link": row["rsvp_link"],
        "location": row.get("location"),
        "confirmation_message": row.get("confirmation_message"),
    }
