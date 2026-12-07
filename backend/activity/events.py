import json
import uuid
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from notifications.service import notify_listing_saved

# What the phone is allowed to report. Saves, compares, messages and viewing
# requests are recorded by the server itself, so they can't be faked.
LISTING_EVENTS = {"listing_impression", "listing_viewed", "listing_clicked",
                  "listing_shared", "call_initiated"}
OTHER_EVENTS = {"search_performed", "poster_profile_viewed"}
MAX_EVENTS_PER_BATCH = 100
MAX_RECENT = 50


class EventsThrottle(SimpleRateThrottle):
    """Batches are cheap, but not unlimited: 60 per minute per device."""
    scope = "events"
    rate = "60/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


def as_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def clean_time(raw):
    now = timezone.now()
    if not raw:
        return now
    try:
        moment = parse_datetime(str(raw))
    except ValueError:
        return now
    if moment is None:
        return now
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=dt_timezone.utc)
    if moment > now + timedelta(minutes=5) or moment < now - timedelta(days=7):
        return now
    return moment


def clean_metadata(raw):
    if not isinstance(raw, dict):
        return None
    text = json.dumps(raw)
    return text if len(text) <= 2000 else None


def record_event(cur, code, listing_id=None, user_id=None, anonymous_id=None,
                 session_id=None, source=None, metadata=None, occurred_at=None,
                 skip_owner=False):
    """Writes one analytics row. Returns 1 if it was stored, 0 if not."""
    when = occurred_at.isoformat() if occurred_at else None
    if listing_id is None:
        cur.execute("""
            INSERT INTO analytics_events(occurred_at, event_type_id, user_id, anonymous_id,
                session_id, listing_id, poster_user_id, poster_company_id, source, metadata)
            SELECT COALESCE(%s::timestamptz, now()), et.id, %s::uuid, %s::uuid, %s::uuid,
                   NULL::uuid, NULL::uuid, NULL::uuid, %s, %s::jsonb
            FROM event_types et WHERE et.code = %s""",
                    [when, user_id, anonymous_id, session_id, source, metadata, code])
        return cur.rowcount
    owner_clause = " AND l.responsible_user_id <> %s::uuid" if (skip_owner and user_id) else ""
    params = [when, user_id, anonymous_id, session_id, source, metadata, str(listing_id)]
    if owner_clause:
        params.append(user_id)
    params.append(code)
    cur.execute(f"""
        INSERT INTO analytics_events(occurred_at, event_type_id, user_id, anonymous_id,
            session_id, listing_id, poster_user_id, poster_company_id, source, metadata)
        SELECT COALESCE(%s::timestamptz, now()), et.id, %s::uuid, %s::uuid, %s::uuid,
               l.id, l.responsible_user_id, l.responsible_company_id, %s, %s::jsonb
        FROM event_types et
        JOIN listings l ON l.id = %s::uuid AND l.deleted_at IS NULL{owner_clause}
        WHERE et.code = %s""", params)
    stored = cur.rowcount
    if stored and code == "listing_saved" and user_id:
        notify_listing_saved(cur, listing_id, user_id)
    return stored


class EventsView(APIView):
    """
    POST /api/events/   one request carries many events (saves battery and data)
    {
      "anonymous_id": "<uuid the app makes once>",      needed when logged out
      "session_id": "<uuid, optional>",
      "events": [
        {"type": "listing_viewed", "listing_id": "<uuid>", "source": "search",
         "at": "2026-11-22T10:15:00Z"},
        {"type": "search_performed", "metadata": {"listing_type": "rent", "area": "10"}}
      ]
    }
    """
    permission_classes = [AllowAny]
    throttle_classes = [EventsThrottle]

    def post(self, request):
        events = request.data.get("events")
        if not isinstance(events, list) or not events:
            return Response({"detail": "Send a non-empty 'events' list."}, status=400)
        if len(events) > MAX_EVENTS_PER_BATCH:
            return Response(
                {"detail": f"Send at most {MAX_EVENTS_PER_BATCH} events per request."},
                status=400)

        user_id = str(request.user.id) if request.user.is_authenticated else None
        anonymous_id = as_uuid(request.data.get("anonymous_id"))
        session_id = as_uuid(request.data.get("session_id"))
        if user_id is None and anonymous_id is None:
            return Response({"detail": "Logged-out visitors must send an 'anonymous_id'."},
                            status=400)

        accepted = rejected = 0
        viewed = []
        with transaction.atomic(), connection.cursor() as cur:
            for event in events:
                if not isinstance(event, dict):
                    rejected += 1
                    continue
                code = event.get("type")
                listing_id = as_uuid(event.get("listing_id"))
                if code in LISTING_EVENTS:
                    if listing_id is None:
                        rejected += 1
                        continue
                elif code in OTHER_EVENTS:
                    listing_id = None
                else:
                    rejected += 1
                    continue
                when = clean_time(event.get("at"))
                stored = record_event(
                    cur, code, listing_id, user_id=user_id, anonymous_id=anonymous_id,
                    session_id=session_id, source=str(event.get("source") or "")[:40] or None,
                    metadata=clean_metadata(event.get("metadata")), occurred_at=when,
                    skip_owner=True)
                if stored:
                    accepted += 1
                    if code == "listing_viewed" and user_id:
                        viewed.append((listing_id, when))
                else:
                    rejected += 1

            for listing_id, when in viewed:      # feeds the "recently viewed" list
                cur.execute("""
                    INSERT INTO recently_viewed(user_id, listing_id, last_viewed_at, view_count)
                    VALUES (%s::uuid, %s::uuid, %s::timestamptz, 1)
                    ON CONFLICT (user_id, listing_id) DO UPDATE
                    SET last_viewed_at = GREATEST(recently_viewed.last_viewed_at,
                                                  EXCLUDED.last_viewed_at),
                        view_count = recently_viewed.view_count + 1""",
                            [user_id, listing_id, when.isoformat()])
            if viewed:                           # keep only the newest 50
                cur.execute("""
                    DELETE FROM recently_viewed
                    WHERE user_id = %s::uuid AND listing_id NOT IN (
                      SELECT listing_id FROM recently_viewed WHERE user_id = %s::uuid
                      ORDER BY last_viewed_at DESC LIMIT %s)""",
                            [user_id, user_id, MAX_RECENT])
        return Response({"accepted": accepted, "rejected": rejected})