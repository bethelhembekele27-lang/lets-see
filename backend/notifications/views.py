from django.db import connection, transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .service import CATEGORIES, OFF_BY_DEFAULT, dict_rows

PLATFORMS = ("android", "ios", "web")
VISIBLE = """COALESCE(np.enabled, t.category <> 'marketing')"""
JOINS = """FROM notifications n
           JOIN notification_types t ON t.id = n.type_id
           LEFT JOIN notification_preferences np
                ON np.user_id = n.user_id AND np.category = t.category
                   AND np.channel = 'in_app'"""


def bad(message, status=400):
    return Response({"detail": message}, status=status)


class DevicesView(APIView):
    """POST registers this phone for push messages. DELETE ?token=... on logout."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        token = str(request.data.get("token") or "").strip()
        platform = request.data.get("platform")
        if not token or len(token) > 4096:
            return bad("Send the device 'token'.")
        if platform not in PLATFORMS:
            return bad("platform must be android, ios or web.")
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("""
                INSERT INTO push_devices(user_id, platform, token, last_seen_at)
                VALUES (%s::uuid, %s, %s, now())
                ON CONFLICT (token) DO UPDATE
                SET user_id = EXCLUDED.user_id, platform = EXCLUDED.platform,
                    last_seen_at = now()
                RETURNING id""", [str(request.user.id), platform, token])
            device_id = cur.fetchone()[0]
        return Response({"id": device_id, "registered": True}, status=201)

    def delete(self, request):
        token = request.query_params.get("token")
        if not token:
            return bad("Send ?token=<device token>.")
        with connection.cursor() as cur:
            cur.execute("DELETE FROM push_devices WHERE user_id = %s::uuid AND token = %s",
                        [str(request.user.id), token])
        return Response(status=204)


class NotificationsView(APIView):
    """GET /api/me/notifications/?page=1&page_size=20&unread=1"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            page = max(1, min(int(request.query_params.get("page", 1)), 1000))
            size = max(1, min(int(request.query_params.get("page_size", 20)), 50))
        except ValueError:
            page, size = 1, 20
        only_unread = request.query_params.get("unread") in ("1", "true")
        extra = " AND n.read_at IS NULL" if only_unread else ""
        me = str(request.user.id)
        with connection.cursor() as cur:
            cur.execute(f"""
                SELECT n.id, t.code AS type, t.category::text AS category, n.title, n.body,
                       n.listing_id, n.conversation_id, (n.read_at IS NOT NULL) AS read,
                       n.created_at
                {JOINS}
                WHERE n.user_id = %s::uuid AND {VISIBLE}{extra}
                ORDER BY n.created_at DESC LIMIT %s OFFSET %s""",
                        [me, size + 1, (page - 1) * size])
            rows = dict_rows(cur)
            cur.execute(f"""SELECT count(*) {JOINS}
                            WHERE n.user_id = %s::uuid AND n.read_at IS NULL
                                  AND {VISIBLE}""", [me])
            unread = cur.fetchone()[0]
        return Response({"results": rows[:size], "page": page,
                         "has_more": len(rows) > size, "unread": unread})


class UnreadView(APIView):
    """GET /api/me/notifications/unread/  the number for the bell icon"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute(f"""SELECT count(*) {JOINS}
                            WHERE n.user_id = %s::uuid AND n.read_at IS NULL
                                  AND {VISIBLE}""", [str(request.user.id)])
            return Response({"unread": cur.fetchone()[0]})


class MarkReadView(APIView):
    """POST /api/me/notifications/read/  body {"all": true} or {"ids": [...]}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from messaging.helpers import as_uuid
        me = str(request.user.id)
        with connection.cursor() as cur:
            if request.data.get("all") is True:
                cur.execute("""UPDATE notifications SET read_at = now()
                               WHERE user_id = %s::uuid AND read_at IS NULL""", [me])
            else:
                ids = [as_uuid(i) for i in (request.data.get("ids") or [])][:200]
                ids = [i for i in ids if i]
                if not ids:
                    return bad("Send 'ids' (a list) or 'all': true.")
                marks = ", ".join(["%s::uuid"] * len(ids))
                cur.execute(f"""UPDATE notifications SET read_at = now()
                                WHERE user_id = %s::uuid AND read_at IS NULL
                                      AND id IN ({marks})""", [me] + ids)
            return Response({"updated": cur.rowcount})


def read_preferences(cur, user_id):
    cur.execute("""SELECT category::text, channel::text, enabled FROM notification_preferences
                   WHERE user_id = %s::uuid AND channel IN ('in_app', 'push')""",
                [str(user_id)])
    saved = {(c, ch): e for c, ch, e in cur.fetchall()}
    return {"results": [
        {"category": c,
         "in_app": saved.get((c, "in_app"), c not in OFF_BY_DEFAULT),
         "push": saved.get((c, "push"), c not in OFF_BY_DEFAULT)}
        for c in CATEGORIES]}


class PreferencesView(APIView):
    """
    GET /api/me/notification-preferences/
    PUT body {"preferences": [{"category": "property_alerts", "push": false}]}
    Categories: messages, property_alerts, promotions, system, marketing (opt-in).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            return Response(read_preferences(cur, request.user.id))

    def put(self, request):
        items = request.data.get("preferences")
        if not isinstance(items, list) or not items:
            return bad("Send 'preferences' as a list.")
        with transaction.atomic(), connection.cursor() as cur:
            for item in items:
                category = item.get("category") if isinstance(item, dict) else None
                if category not in CATEGORIES:
                    return bad(f"Unknown category. Use: {', '.join(CATEGORIES)}.")
                for channel in ("in_app", "push"):
                    if channel in item:
                        if not isinstance(item[channel], bool):
                            return bad(f"{channel} must be true or false.")
                        cur.execute("""
                            INSERT INTO notification_preferences(user_id, category, channel,
                                                                 enabled)
                            VALUES (%s::uuid, %s::notification_category,
                                    %s::notification_channel, %s)
                            ON CONFLICT (user_id, category, channel)
                            DO UPDATE SET enabled = EXCLUDED.enabled""",
                                    [str(request.user.id), category, channel, item[channel]])
            return Response(read_preferences(cur, request.user.id))