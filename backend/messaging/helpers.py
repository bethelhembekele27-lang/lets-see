import json
import uuid
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.throttling import SimpleRateThrottle

from activity.cards import fetch_cards
from listings.views import dict_rows
from notifications.service import notify_chat

LIVE = ("status = 'active' AND deleted_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > now())")
MAX_BODY = 4000


class SendThrottle(SimpleRateThrottle):
    """Stops message floods: 40 sends a minute per account."""
    scope = "send"
    rate = "40/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": request.user.pk}


def as_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        return None


def parse_when(raw):
    """ISO date-time -> aware datetime, or None."""
    if not raw:
        return None
    try:
        moment = parse_datetime(str(raw))
    except ValueError:
        return None
    if moment is None:
        return None
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=dt_timezone.utc)
    return moment


def as_json(value):
    return json.loads(value) if isinstance(value, str) else value


def direct_key(a, b):
    return "direct:" + ":".join(sorted([str(a), str(b)]))


def is_blocked(cur, a, b):
    cur.execute("""SELECT 1 FROM blocked_users
                   WHERE (blocker_user_id = %s::uuid AND blocked_user_id = %s::uuid)
                      OR (blocker_user_id = %s::uuid AND blocked_user_id = %s::uuid)""",
                [str(a), str(b), str(b), str(a)])
    return cur.fetchone() is not None


def my_role(cur, conversation_id, user_id):
    """Your role in the conversation, or None if you are not an active member."""
    cur.execute("""SELECT role::text FROM conversation_participants
                   WHERE conversation_id = %s::uuid AND user_id = %s::uuid
                         AND left_at IS NULL""", [str(conversation_id), str(user_id)])
    row = cur.fetchone()
    return row[0] if row else None


def get_or_create_direct(cur, user_id, other_id, listing_id, basis):
    """One direct thread per pair of people. Returns (id, created, listing it started with)."""
    key = direct_key(user_id, other_id)
    cur.execute("""INSERT INTO conversations(type, listing_id, initiated_by_user_id,
                       initiation_basis, direct_key)
                   VALUES ('direct', %s::uuid, %s::uuid, %s::conversation_basis, %s)
                   ON CONFLICT (direct_key) DO NOTHING RETURNING id""",
                [str(listing_id), str(user_id), basis, key])
    row = cur.fetchone()
    if row:
        conversation_id = str(row[0])
        for member in (user_id, other_id):
            cur.execute("""INSERT INTO conversation_participants(conversation_id, user_id, role)
                           VALUES (%s::uuid, %s::uuid, 'member')""",
                        [conversation_id, str(member)])
        return conversation_id, True, str(listing_id)
    cur.execute("SELECT id, listing_id FROM conversations WHERE direct_key = %s", [key])
    existing_id, existing_listing = cur.fetchone()
    cur.execute("""UPDATE conversation_participants SET left_at = NULL
                   WHERE conversation_id = %s::uuid AND left_at IS NOT NULL""",
                [str(existing_id)])
    return str(existing_id), False, str(existing_listing) if existing_listing else None


def post_message(cur, conversation_id, sender_id, kind, body=None, reply_to_id=None,
                 listing_id=None):
    """Stores a message and moves the conversation to the top. Returns (id, created_at)."""
    cur.execute("""INSERT INTO messages(conversation_id, sender_user_id, kind, body, reply_to_id)
                   VALUES (%s::uuid, %s::uuid, %s::message_kind, %s, %s::uuid)
                   RETURNING id, created_at""",
                [str(conversation_id), str(sender_id), kind, body, reply_to_id])
    message_id, created_at = cur.fetchone()
    if listing_id:
        cur.execute("""INSERT INTO message_listings(message_id, listing_id)
                       VALUES (%s::uuid, %s::uuid)""", [str(message_id), str(listing_id)])
    cur.execute("UPDATE conversations SET updated_at = now() WHERE id = %s::uuid",
                [str(conversation_id)])
    cur.execute("""UPDATE conversation_participants SET last_read_message_id = %s::uuid
                   WHERE conversation_id = %s::uuid AND user_id = %s::uuid""",
                [str(message_id), str(conversation_id), str(sender_id)])
    notify_chat(cur, conversation_id, sender_id, kind, body, listing_id)
    return str(message_id), created_at


# ------------------------------------------------------------------ the inbox

def inbox_query(user_id, archived=None, conversation_id=None, limit=50):
    me = str(user_id)
    where = ["cp.user_id = %s::uuid", "cp.left_at IS NULL"]
    where_params = [me]
    if archived is not None:
        where.append("cp.archived = %s")
        where_params.append(archived)
    if conversation_id:
        where.append("c.id = %s::uuid")
        where_params.append(str(conversation_id))
    sql = f"""
    SELECT c.id, c.type::text AS type, c.title, c.listing_id, c.created_at,
           cp.archived, cp.muted, cp.pinned,
           lm.id AS last_id, lm.kind::text AS last_kind,
           CASE WHEN lm.deleted_at IS NULL THEN left(lm.body, 120) END AS last_body,
           (lm.deleted_at IS NOT NULL) AS last_deleted,
           lm.created_at AS last_at, lm.sender_user_id AS last_sender,
           (SELECT count(*) FROM messages m
             WHERE m.conversation_id = c.id AND m.sender_user_id <> %s::uuid
                   AND m.deleted_at IS NULL
                   AND m.created_at > COALESCE((SELECT r.created_at FROM messages r
                         WHERE r.id = cp.last_read_message_id),
                         '-infinity'::timestamptz)) AS unread,
           oth.user_id AS other_user_id, opf.display_name AS other_name,
           l.title AS listing_title,
           (SELECT mm.storage_key FROM media_assets mm
             WHERE mm.property_id = l.property_id AND mm.is_primary
                   AND mm.deleted_at IS NULL) AS listing_cover_key
    FROM conversation_participants cp
    JOIN conversations c ON c.id = cp.conversation_id
    LEFT JOIN LATERAL (
        SELECT m.id, m.kind, m.body, m.deleted_at, m.created_at, m.sender_user_id
        FROM messages m
        WHERE m.conversation_id = c.id
              AND NOT EXISTS (SELECT 1 FROM message_user_deletions d
                              WHERE d.message_id = m.id AND d.user_id = %s::uuid)
        ORDER BY m.created_at DESC LIMIT 1) lm ON true
    LEFT JOIN LATERAL (
        SELECT p2.user_id FROM conversation_participants p2
        WHERE p2.conversation_id = c.id AND p2.user_id <> %s::uuid
              AND c.type = 'direct' LIMIT 1) oth ON true
    LEFT JOIN profiles opf ON opf.user_id = oth.user_id
    LEFT JOIN listings l ON l.id = c.listing_id
    WHERE {' AND '.join(where)}
    ORDER BY cp.pinned DESC, COALESCE(lm.created_at, c.created_at) DESC
    LIMIT %s"""
    return sql, [me, me, me] + where_params + [limit]


def inbox_item(r):
    from listings.media import photo_payload
    listing = None
    if r["listing_id"]:
        cover = None
        if r["listing_cover_key"]:
            cover = photo_payload({"id": None, "storage_key": r["listing_cover_key"]})["urls"]
        listing = {"id": r["listing_id"], "title": r["listing_title"], "cover": cover}
    last = None
    if r["last_id"]:
        last = {"id": r["last_id"], "kind": r["last_kind"], "body": r["last_body"],
                "deleted": bool(r["last_deleted"]), "at": r["last_at"],
                "sender_user_id": r["last_sender"]}
    return {
        "id": r["id"], "type": r["type"],
        "title": r["title"] or r["other_name"],
        "other_user": ({"id": r["other_user_id"], "display_name": r["other_name"]}
                       if r["other_user_id"] else None),
        "listing": listing, "last_message": last, "unread": r["unread"],
        "archived": r["archived"], "muted": r["muted"], "pinned": r["pinned"],
    }


def inbox_rows(cur, user_id, **kwargs):
    sql, params = inbox_query(user_id, **kwargs)
    cur.execute(sql, params)
    return [inbox_item(r) for r in dict_rows(cur)]


# ---------------------------------------------------------------- the messages

def messages_query(conversation_id, user_id, before=None, after=None, limit=30,
                   only_id=None):
    where = ["m.conversation_id = %s::uuid",
             "NOT EXISTS (SELECT 1 FROM message_user_deletions d "
             "WHERE d.message_id = m.id AND d.user_id = %s::uuid)"]
    params = [str(conversation_id), str(user_id)]
    if only_id:
        where.append("m.id = %s::uuid")
        params.append(str(only_id))
    if before:
        where.append("m.created_at < %s::timestamptz")
        params.append(before.isoformat())
    if after:
        where.append("m.created_at > %s::timestamptz")
        params.append(after.isoformat())
    order = "ASC" if after else "DESC"
    sql = f"""
    SELECT m.id, m.sender_user_id, pf.display_name AS sender_name, m.kind::text AS kind,
           CASE WHEN m.deleted_at IS NULL THEN m.body END AS body,
           (m.deleted_at IS NOT NULL) AS deleted, m.created_at, m.edited_at, m.reply_to_id,
           (SELECT CASE WHEN r.deleted_at IS NULL THEN left(r.body, 120) END
              FROM messages r WHERE r.id = m.reply_to_id) AS reply_preview,
           COALESCE((SELECT json_agg(ml.listing_id) FROM message_listings ml
                      WHERE ml.message_id = m.id), '[]'::json) AS listing_ids
    FROM messages m
    LEFT JOIN profiles pf ON pf.user_id = m.sender_user_id
    WHERE {' AND '.join(where)}
    ORDER BY m.created_at {order}, m.id {order}
    LIMIT %s"""
    params.append(limit + 1)
    return sql, params


def load_messages(cur, conversation_id, user_id, before=None, after=None, limit=30,
                  only_id=None):
    """Returns (messages in time order, has_more)."""
    sql, params = messages_query(conversation_id, user_id, before, after, limit, only_id)
    cur.execute(sql, params)
    rows = dict_rows(cur)
    has_more = len(rows) > limit
    rows = rows[:limit]
    if not after:
        rows.reverse()                      # newest-first query, show oldest-first

    listing_ids = []
    for r in rows:
        r["listing_ids"] = as_json(r["listing_ids"]) or []
        listing_ids += [str(i) for i in r["listing_ids"]]
    cards = {str(c["id"]): c for c in fetch_cards(cur, list(dict.fromkeys(listing_ids)))}

    viewing_ids = []
    for r in rows:
        body = r["body"] or ""
        if r["kind"] in ("viewing_request", "system") and body.startswith("viewing_") \
                and ":" in body:
            vid = as_uuid(body.split(":", 1)[1])
            r["viewing_id"] = vid
            if vid:
                viewing_ids.append(vid)
    viewings = {}
    if viewing_ids:
        marks = ", ".join(["%s::uuid"] * len(viewing_ids))
        cur.execute(f"""SELECT id, listing_id, status::text AS status, requested_for, note
                        FROM viewing_requests WHERE id IN ({marks})""", viewing_ids)
        viewings = {str(v["id"]): v for v in dict_rows(cur)}

    out = []
    for r in rows:
        item = {"id": r["id"], "sender_user_id": r["sender_user_id"],
                "sender_name": r["sender_name"], "kind": r["kind"], "body": r["body"],
                "deleted": r["deleted"], "created_at": r["created_at"],
                "edited_at": r["edited_at"], "reply_to_id": r["reply_to_id"],
                "reply_preview": r["reply_preview"],
                "listings": [cards[str(i)] for i in r["listing_ids"] if str(i) in cards]}
        vid = r.get("viewing_id")
        if vid and vid in viewings:
            item["viewing"] = viewings[vid]
            item["body"] = r["body"].split(":", 1)[0]      # e.g. viewing_confirmed
        out.append(item)
    return out, has_more