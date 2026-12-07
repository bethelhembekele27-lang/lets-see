import json
from urllib.parse import urlencode

from django.db import connection, transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from listings.search import BadParam, build_search
from listings.views import build_detail, dict_rows, not_found

from .cards import fetch_cards
from .events import record_event

MAX_COMPARE = 4
MAX_SAVED_SEARCHES = 20
LIVE = ("status = 'active' AND deleted_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > now())")


def paging(request, default=20):
    try:
        page = max(1, min(int(request.query_params.get("page", 1)), 1000))
        size = max(1, min(int(request.query_params.get("page_size", default)), 50))
    except ValueError:
        page, size = 1, default
    return page, size


def listing_is_live(cur, listing_id):
    cur.execute(f"SELECT 1 FROM listings WHERE id = %s::uuid AND {LIVE}", [str(listing_id)])
    return cur.fetchone() is not None


def as_json(value):
    return json.loads(value) if isinstance(value, str) else value


# ---------------------------------------------------------------- saved listings

class SavedListView(APIView):
    """GET /api/me/saved/  your saved listings, newest first"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        page, size = paging(request)
        with connection.cursor() as cur:
            cur.execute("""SELECT listing_id FROM saved_listings WHERE user_id = %s::uuid
                           ORDER BY saved_at DESC LIMIT %s OFFSET %s""",
                        [str(request.user.id), size + 1, (page - 1) * size])
            ids = [str(r[0]) for r in cur.fetchall()]
            more = len(ids) > size
            cards = fetch_cards(cur, ids[:size])
        return Response({"results": cards, "page": page, "has_more": more})


class SavedIdsView(APIView):
    """GET /api/me/saved/ids/  only the ids, so the app can colour the heart icons"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute("""SELECT listing_id FROM saved_listings WHERE user_id = %s::uuid
                           ORDER BY saved_at DESC LIMIT 1000""", [str(request.user.id)])
            return Response({"ids": [str(r[0]) for r in cur.fetchall()]})


class SavedItemView(APIView):
    """PUT saves a listing, DELETE removes it. Both can be repeated safely."""
    permission_classes = [IsAuthenticated]

    def put(self, request, listing_id):
        user = request.user
        with transaction.atomic(), connection.cursor() as cur:
            if not listing_is_live(cur, listing_id):
                return not_found()
            cur.execute("""INSERT INTO saved_listings(user_id, listing_id)
                           VALUES (%s::uuid, %s::uuid) ON CONFLICT DO NOTHING""",
                        [str(user.id), str(listing_id)])
            if cur.rowcount:
                record_event(cur, "listing_saved", listing_id, user_id=str(user.id),
                             source="app", skip_owner=True)
        return Response({"saved": True})

    def delete(self, request, listing_id):
        user = request.user
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("""DELETE FROM saved_listings
                           WHERE user_id = %s::uuid AND listing_id = %s::uuid""",
                        [str(user.id), str(listing_id)])
            if cur.rowcount:
                record_event(cur, "listing_unsaved", listing_id, user_id=str(user.id),
                             source="app", skip_owner=True)
        return Response(status=204)


# ---------------------------------------------------------------------- compare

class CompareView(APIView):
    """GET /api/me/compare/  full details side by side. DELETE clears the list."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        with connection.cursor() as cur:
            cur.execute("""SELECT listing_id FROM compare_items WHERE user_id = %s::uuid
                           ORDER BY added_at""", [str(user.id)])
            ids = [str(r[0]) for r in cur.fetchall()]
            items = []
            for listing_id in ids:
                detail = build_detail(cur, listing_id, user.id)
                items.append(detail or {"id": listing_id, "is_live": False})
        return Response({"max": MAX_COMPARE, "results": items})

    def delete(self, request):
        with connection.cursor() as cur:
            cur.execute("DELETE FROM compare_items WHERE user_id = %s::uuid",
                        [str(request.user.id)])
        return Response(status=204)


class CompareItemView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request, listing_id):
        user = request.user
        with transaction.atomic(), connection.cursor() as cur:
            if not listing_is_live(cur, listing_id):
                return not_found()
            cur.execute("""SELECT count(*), COALESCE(bool_or(listing_id = %s::uuid), false)
                           FROM compare_items WHERE user_id = %s::uuid""",
                        [str(listing_id), str(user.id)])
            count, already = cur.fetchone()
            if not already and count >= MAX_COMPARE:
                return Response(
                    {"detail": f"You can compare at most {MAX_COMPARE} listings. "
                               "Remove one first."}, status=409)
            cur.execute("""INSERT INTO compare_items(user_id, listing_id)
                           VALUES (%s::uuid, %s::uuid) ON CONFLICT DO NOTHING""",
                        [str(user.id), str(listing_id)])
            if cur.rowcount:
                record_event(cur, "listing_compared", listing_id, user_id=str(user.id),
                             source="app", skip_owner=True)
        return Response({"compared": True})

    def delete(self, request, listing_id):
        with connection.cursor() as cur:
            cur.execute("""DELETE FROM compare_items
                           WHERE user_id = %s::uuid AND listing_id = %s::uuid""",
                        [str(request.user.id), str(listing_id)])
        return Response(status=204)


# -------------------------------------------------------------- recently viewed

class RecentlyViewedView(APIView):
    """GET /api/me/recently-viewed/. The list is filled by the batched events."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute("""SELECT listing_id FROM recently_viewed WHERE user_id = %s::uuid
                           ORDER BY last_viewed_at DESC LIMIT 30""", [str(request.user.id)])
            ids = [str(r[0]) for r in cur.fetchall()]
            return Response({"results": fetch_cards(cur, ids)})

    def delete(self, request):
        with connection.cursor() as cur:
            cur.execute("DELETE FROM recently_viewed WHERE user_id = %s::uuid",
                        [str(request.user.id)])
        return Response(status=204)


# ---------------------------------------------------------------------- follows

class FollowingView(APIView):
    """GET /api/me/following/  the posters you follow"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute(f"""
                SELECT u.id AS user_id, u.username, pf.display_name,
                       ppt.code AS poster_type, f.created_at AS followed_at,
                       (SELECT count(*) FROM listings WHERE responsible_user_id = u.id
                          AND {LIVE}) AS live_listings
                FROM follows f
                JOIN users u ON u.id = f.target_user_id
                LEFT JOIN profiles pf ON pf.user_id = u.id
                LEFT JOIN poster_profiles pp ON pp.user_id = u.id
                LEFT JOIN poster_types ppt ON ppt.id = pp.poster_type_id
                WHERE f.follower_user_id = %s::uuid
                ORDER BY f.created_at DESC LIMIT 200""", [str(request.user.id)])
            return Response({"results": dict_rows(cur)})


class FollowUserView(APIView):
    """PUT follows a poster, DELETE unfollows."""
    permission_classes = [IsAuthenticated]

    def put(self, request, user_id):
        me = request.user
        if str(user_id) == str(me.id):
            return Response({"detail": "You can't follow yourself."}, status=400)
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SELECT 1 FROM poster_profiles WHERE user_id = %s::uuid",
                        [str(user_id)])
            if not cur.fetchone():
                return not_found()
            cur.execute("""
                INSERT INTO follows(follower_user_id, target_user_id)
                SELECT %s::uuid, %s::uuid
                WHERE NOT EXISTS (SELECT 1 FROM follows
                                  WHERE follower_user_id = %s::uuid
                                        AND target_user_id = %s::uuid)""",
                        [str(me.id), str(user_id), str(me.id), str(user_id)])
        return Response({"following": True})

    def delete(self, request, user_id):
        with connection.cursor() as cur:
            cur.execute("""DELETE FROM follows
                           WHERE follower_user_id = %s::uuid AND target_user_id = %s::uuid""",
                        [str(request.user.id), str(user_id)])
        return Response(status=204)


# --------------------------------------------------------------- saved searches

def attribute_defs(cur):
    cur.execute("SELECT id, code, data_type::text AS data_type FROM attribute_definitions")
    return {r["code"]: r for r in dict_rows(cur)}


def clean_criteria(cur, raw):
    """Keep only filters the search understands. Raises BadParam when something is off."""
    if not isinstance(raw, dict) or not raw:
        raise BadParam("Send 'criteria' as an object, for example {\"listing_type\": \"rent\"}.")
    if len(raw) > 30:
        raise BadParam("Too many filters.")
    criteria = {}
    for key, value in raw.items():
        if key in ("page", "page_size") or value is None or isinstance(value, (dict, bool)):
            continue
        if isinstance(value, list):
            value = ",".join(str(v) for v in value)
        value = str(value).strip()
        if value:
            criteria[str(key)] = value
    if not criteria:
        raise BadParam("Add at least one filter.")
    build_search(criteria, attribute_defs(cur))       # same checks as a real search
    return criteria


def search_row(row):
    criteria = as_json(row["criteria"])
    return {"id": row["id"], "name": row["name"], "criteria": criteria,
            "query": urlencode(criteria),      # use as: GET /api/search/?<query>
            "notify": row["notify"], "is_active": row["is_active"],
            "created_at": row["created_at"]}


class SavedSearchesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute("""SELECT id, name, criteria, notify, is_active, created_at
                           FROM saved_searches WHERE user_id = %s::uuid
                           ORDER BY created_at DESC""", [str(request.user.id)])
            return Response({"results": [search_row(r) for r in dict_rows(cur)]})

    def post(self, request):
        user = request.user
        name = str(request.data.get("name") or "").strip()[:100] or None
        notify = request.data.get("notify", True)
        if not isinstance(notify, bool):
            return Response({"detail": "notify must be true or false."}, status=400)
        with transaction.atomic(), connection.cursor() as cur:
            try:
                criteria = clean_criteria(cur, request.data.get("criteria"))
            except BadParam as error:
                return Response({"detail": str(error)}, status=400)
            cur.execute("SELECT count(*) FROM saved_searches WHERE user_id = %s::uuid",
                        [str(user.id)])
            if cur.fetchone()[0] >= MAX_SAVED_SEARCHES:
                return Response(
                    {"detail": f"You can keep at most {MAX_SAVED_SEARCHES} saved searches."},
                    status=409)
            cur.execute("""INSERT INTO saved_searches(user_id, name, criteria, notify)
                           VALUES (%s::uuid, %s, %s::jsonb, %s)
                           RETURNING id, name, criteria, notify, is_active, created_at""",
                        [str(user.id), name, json.dumps(criteria), notify])
            row = dict_rows(cur)[0]
        return Response(search_row(row), status=201)


class SavedSearchItemView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, search_id):
        fields, values = [], []
        if "name" in request.data:
            fields.append("name = %s")
            values.append(str(request.data.get("name") or "").strip()[:100] or None)
        for key in ("notify", "is_active"):
            if key in request.data:
                if not isinstance(request.data[key], bool):
                    return Response({"detail": f"{key} must be true or false."}, status=400)
                fields.append(f"{key} = %s")
                values.append(request.data[key])
        if not fields:
            return Response({"detail": "Nothing to update."}, status=400)
        with connection.cursor() as cur:
            cur.execute(f"""UPDATE saved_searches SET {', '.join(fields)}
                            WHERE id = %s::uuid AND user_id = %s::uuid
                            RETURNING id, name, criteria, notify, is_active, created_at""",
                        values + [str(search_id), str(request.user.id)])
            rows = dict_rows(cur)
        return Response(search_row(rows[0])) if rows else not_found()

    def delete(self, request, search_id):
        with connection.cursor() as cur:
            cur.execute("DELETE FROM saved_searches WHERE id = %s::uuid AND user_id = %s::uuid",
                        [str(search_id), str(request.user.id)])
        return Response(status=204)


# ------------------------------------------------------------------ poster stats

class ListingStatsView(APIView):
    """GET /api/me/listings/<id>/stats/?days=30  how your listing is doing"""
    permission_classes = [IsAuthenticated]

    def get(self, request, listing_id):
        try:
            days = max(1, min(int(request.query_params.get("days", 30)), 90))
        except ValueError:
            days = 30
        with connection.cursor() as cur:
            cur.execute("""SELECT 1 FROM listings WHERE id = %s::uuid AND deleted_at IS NULL
                           AND responsible_user_id = %s::uuid""",
                        [str(listing_id), str(request.user.id)])
            if not cur.fetchone():
                return not_found()
            cur.execute("""
                SELECT et.code AS event, count(*) AS total,
                       count(DISTINCT COALESCE(e.user_id::text, e.anonymous_id::text)) AS people
                FROM analytics_events e JOIN event_types et ON et.id = e.event_type_id
                WHERE e.listing_id = %s::uuid
                      AND e.occurred_at >= now() - make_interval(days => %s)
                GROUP BY et.code ORDER BY et.code""", [str(listing_id), days])
            totals = {r["event"]: {"total": r["total"], "people": r["people"]}
                      for r in dict_rows(cur)}
            cur.execute("""
                SELECT e.occurred_at::date AS day, count(*) AS views
                FROM analytics_events e JOIN event_types et ON et.id = e.event_type_id
                WHERE e.listing_id = %s::uuid AND et.code = 'listing_viewed'
                      AND e.occurred_at >= now() - make_interval(days => %s)
                GROUP BY 1 ORDER BY 1""", [str(listing_id), days])
            daily_views = dict_rows(cur)
            cur.execute("SELECT count(*) FROM saved_listings WHERE listing_id = %s::uuid",
                        [str(listing_id)])
            saved_now = cur.fetchone()[0]
        return Response({"days": days, "events": totals, "daily_views": daily_views,
                         "saved_now": saved_now})