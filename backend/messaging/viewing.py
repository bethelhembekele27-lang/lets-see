from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from activity.events import record_event
from listings.views import dict_rows, not_found, set_actor

from .helpers import (LIVE, SendThrottle, get_or_create_direct, is_blocked, parse_when,
                      post_message)

OPEN_STATES = ("pending", "confirmed", "rescheduled")
# who may move a request from one state to which
TRANSITIONS = {
    "poster": {"pending": {"confirmed", "declined", "rescheduled"},
               "confirmed": {"rescheduled", "cancelled", "completed", "no_show"},
               "rescheduled": {"cancelled"}},
    "customer": {"pending": {"cancelled"},
                 "confirmed": {"cancelled"},
                 "rescheduled": {"confirmed", "cancelled"}},
}
AFTER_VISIT = {"completed", "no_show"}

VIEWING_SQL = """
SELECT vr.id, vr.listing_id, l.title AS listing_title, vr.status::text AS status,
       vr.requested_for, vr.note, vr.conversation_id, vr.created_at,
       vr.customer_user_id, cpf.display_name AS customer_name,
       vr.poster_user_id, ppf.display_name AS poster_name
FROM viewing_requests vr
JOIN listings l ON l.id = vr.listing_id
LEFT JOIN profiles cpf ON cpf.user_id = vr.customer_user_id
LEFT JOIN profiles ppf ON ppf.user_id = vr.poster_user_id
"""


def bad(message, status=400):
    return Response({"detail": message}, status=status)


def one_request(cur, request_id):
    cur.execute(VIEWING_SQL + " WHERE vr.id = %s::uuid", [str(request_id)])
    rows = dict_rows(cur)
    return rows[0] if rows else None


class ViewingRequestsView(APIView):
    """POST /api/listings/<id>/viewing-requests/  ask to see a property"""
    permission_classes = [IsAuthenticated]
    throttle_classes = [SendThrottle]

    def post(self, request, listing_id):
        user = request.user
        when = parse_when(request.data.get("requested_for"))
        note = str(request.data.get("note") or "").strip()[:500] or None
        now = timezone.now()
        if when is None:
            return bad("Send 'requested_for' as a date and time, "
                       "for example 2026-11-28T10:00:00Z.")
        if when <= now or when > now + timedelta(days=90):
            return bad("Choose a time in the future, within the next 90 days.")
        with transaction.atomic(), connection.cursor() as cur:
            set_actor(cur, user)
            cur.execute(f"SELECT responsible_user_id FROM listings "
                        f"WHERE id = %s::uuid AND {LIVE}", [str(listing_id)])
            row = cur.fetchone()
            if not row:
                return not_found()
            poster_id = str(row[0])
            if poster_id == str(user.id):
                return bad("This is your own listing.")
            if is_blocked(cur, user.id, poster_id):
                return bad("You can't message this person.", 403)
            cur.execute("""SELECT 1 FROM viewing_requests
                           WHERE listing_id = %s::uuid AND customer_user_id = %s::uuid
                                 AND status IN ('pending', 'confirmed', 'rescheduled')""",
                        [str(listing_id), str(user.id)])
            if cur.fetchone():
                return bad("You already have an open viewing request for this listing.", 409)
            conversation_id, _, _ = get_or_create_direct(
                cur, user.id, poster_id, listing_id, "viewing_request")
            cur.execute("""INSERT INTO viewing_requests(listing_id, customer_user_id,
                               poster_user_id, conversation_id, requested_for, note)
                           VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::timestamptz, %s)
                           RETURNING id""",
                        [str(listing_id), str(user.id), poster_id, conversation_id,
                         when.isoformat(), note])
            request_id = str(cur.fetchone()[0])
            post_message(cur, conversation_id, user.id, "viewing_request",
                         body=f"viewing_requested:{request_id}")
            record_event(cur, "viewing_requested", listing_id, user_id=str(user.id),
                         source="listing", skip_owner=True)
            result = one_request(cur, request_id)
        return Response(result, status=201)


class ViewingRequestItemView(APIView):
    """PATCH /api/viewing-requests/<id>/  {"status": "confirmed"}  (and requested_for to reschedule)"""
    permission_classes = [IsAuthenticated]

    def patch(self, request, request_id):
        user = request.user
        new_status = request.data.get("status")
        new_time = parse_when(request.data.get("requested_for"))
        now = timezone.now()
        with transaction.atomic(), connection.cursor() as cur:
            set_actor(cur, user, reason=f"viewing_{new_status}")
            cur.execute("""SELECT status::text, customer_user_id, poster_user_id,
                                  conversation_id, requested_for
                           FROM viewing_requests WHERE id = %s::uuid FOR UPDATE""",
                        [str(request_id)])
            row = cur.fetchone()
            if not row:
                return not_found()
            current, customer_id, poster_id, conversation_id, requested_for = row
            if str(user.id) == str(poster_id):
                role = "poster"
            elif str(user.id) == str(customer_id):
                role = "customer"
            else:
                return not_found()
            allowed = TRANSITIONS[role].get(current, set())
            if new_status not in allowed:
                return bad(f"A {role} can't change a '{current}' request to '{new_status}'.",
                           409)
            if new_status in AFTER_VISIT and requested_for > now:
                return bad("You can only mark this after the viewing time.", 409)
            if new_status == "rescheduled":
                if new_time is None or new_time <= now or new_time > now + timedelta(days=90):
                    return bad("Send a new 'requested_for' in the future "
                               "(within 90 days) to reschedule.")
            else:
                new_time = None
            cur.execute("""UPDATE viewing_requests
                           SET status = %s::viewing_status,
                               requested_for = COALESCE(%s::timestamptz, requested_for),
                               updated_at = now()
                           WHERE id = %s::uuid""",
                        [new_status, new_time.isoformat() if new_time else None,
                         str(request_id)])
            if conversation_id:
                post_message(cur, conversation_id, user.id, "system",
                             body=f"viewing_{new_status}:{request_id}")
            result = one_request(cur, request_id)
        return Response(result)


class MyViewingRequestsView(APIView):
    """GET /api/me/viewing-requests/?role=customer|poster&status=pending"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        role = request.query_params.get("role")
        status = request.query_params.get("status")
        me = str(request.user.id)
        where, params = [], []
        if role == "customer":
            where.append("vr.customer_user_id = %s::uuid")
            params.append(me)
        elif role == "poster":
            where.append("vr.poster_user_id = %s::uuid")
            params.append(me)
        else:
            where.append("(vr.customer_user_id = %s::uuid OR vr.poster_user_id = %s::uuid)")
            params += [me, me]
        if status:
            where.append("vr.status = %s::viewing_status")
            params.append(status)
        with connection.cursor() as cur:
            cur.execute(VIEWING_SQL + " WHERE " + " AND ".join(where) +
                        " ORDER BY vr.requested_for DESC LIMIT 100", params)
            rows = dict_rows(cur)
        for r in rows:
            r["my_role"] = "poster" if str(r["poster_user_id"]) == me else "customer"
        return Response({"results": rows})