import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from . import push

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Africa/Addis_Ababa")          # quiet hours are read in Ethiopian time
CATEGORIES = ["messages", "property_alerts", "promotions", "system", "marketing"]
OFF_BY_DEFAULT = {"marketing"}               # marketing is opt-in
PUSH_NOW = {"messages", "system", "promotions"}
# Property alerts (saved, price change, new match) never buzz one by one:
# they go in the in-app list and in one daily summary push (send_digests command).
PUSH_GAP_SECONDS = 120                       # one chat buzzes at most every 2 minutes


def dict_rows(cur):
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def as_json(value):
    import json
    return json.loads(value) if isinstance(value, str) else value


def preference(cur, user_id, category):
    """What the person allows for this kind of notification."""
    default = category not in OFF_BY_DEFAULT
    result = {"in_app": default, "push": default}
    cur.execute("""SELECT channel::text, enabled FROM notification_preferences
                   WHERE user_id = %s::uuid AND category = %s::notification_category
                         AND channel IN ('in_app', 'push')""", [str(user_id), category])
    for channel, enabled in cur.fetchall():
        result[channel] = enabled
    return result


def in_quiet_hours(start, end, now=None):
    if start is None or end is None or start == end:
        return False
    moment = (now or datetime.now(TZ)).time()
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end       # overnight, for example 22:00 to 06:00


def push_to_user(cur, user_id, title, body, data, respect_quiet=True):
    """Pushes to all the person's phones, unless it is their quiet time."""
    cur.execute("""SELECT quiet_hours_start, quiet_hours_end FROM user_settings
                   WHERE user_id = %s::uuid""", [str(user_id)])
    row = cur.fetchone()
    if respect_quiet and row and in_quiet_hours(row[0], row[1]):
        return 0
    cur.execute("SELECT platform, token FROM push_devices WHERE user_id = %s::uuid",
                [str(user_id)])
    devices = cur.fetchall()
    if not devices:
        return 0
    push.send(devices, title, body, data)
    return len(devices)


def notify(cur, user_id, code, title, body=None, listing_id=None, conversation_id=None,
           collapse=False):
    """Creates an in-app notification and, when allowed, a push. Never raises:
    a notification problem must not break the action that caused it."""
    try:
        with transaction.atomic():
            _notify(cur, user_id, code, title, body, listing_id, conversation_id, collapse)
    except Exception:
        logger.exception("notification failed (%s)", code)


def _notify(cur, user_id, code, title, body, listing_id, conversation_id, collapse):
    cur.execute("SELECT id, category::text FROM notification_types WHERE code = %s", [code])
    row = cur.fetchone()
    if not row:
        return
    type_id, category = row
    allowed = preference(cur, user_id, category)
    if not allowed["in_app"] and not allowed["push"]:
        return
    send_push = allowed["push"] and category in PUSH_NOW

    existing = None
    if collapse and conversation_id:
        cur.execute("""SELECT id, created_at FROM notifications
                       WHERE user_id = %s::uuid AND type_id = %s
                             AND conversation_id = %s::uuid AND read_at IS NULL
                       ORDER BY created_at DESC LIMIT 1""",
                    [str(user_id), type_id, str(conversation_id)])
        existing = cur.fetchone()
    if existing:                                  # same chat: update, don't pile up
        cur.execute("""UPDATE notifications SET title = %s, body = %s, created_at = now()
                       WHERE id = %s::uuid""", [title, body, str(existing[0])])
        if (timezone.now() - existing[1]).total_seconds() < PUSH_GAP_SECONDS:
            send_push = False
    else:
        cur.execute("""INSERT INTO notifications(user_id, type_id, title, body, listing_id,
                           conversation_id)
                       VALUES (%s::uuid, %s, %s, %s, %s::uuid, %s::uuid)""",
                    [str(user_id), type_id, title, body,
                     str(listing_id) if listing_id else None,
                     str(conversation_id) if conversation_id else None])
    if send_push:
        data = {"type": code}
        if listing_id:
            data["listing_id"] = str(listing_id)
        if conversation_id:
            data["conversation_id"] = str(conversation_id)
        push_to_user(cur, user_id, title, body, data)


def already_sent(cur, user_id, code, listing_id, hours=24):
    cur.execute("""SELECT 1 FROM notifications n JOIN notification_types t ON t.id = n.type_id
                   WHERE n.user_id = %s::uuid AND t.code = %s AND n.listing_id = %s::uuid
                         AND n.created_at > now() - make_interval(hours => %s) LIMIT 1""",
                [str(user_id), code, str(listing_id), hours])
    return cur.fetchone() is not None


# ----------------------------------------------------- the things that notify

def notify_chat(cur, conversation_id, sender_id, kind, body, listing_id=None):
    """A new message (or viewing event) in a chat: tell the other members."""
    try:
        with transaction.atomic():
            cur.execute("SELECT display_name FROM profiles WHERE user_id = %s::uuid",
                        [str(sender_id)])
            row = cur.fetchone()
            name = row[0] if row else "Someone"
            cur.execute("""SELECT user_id FROM conversation_participants
                           WHERE conversation_id = %s::uuid AND user_id <> %s::uuid
                                 AND left_at IS NULL AND NOT muted""",
                        [str(conversation_id), str(sender_id)])
            members = [r[0] for r in cur.fetchall()]
    except Exception:
        logger.exception("notification failed (chat)")
        return
    for member in members:
        if kind == "viewing_request":
            notify(cur, member, "viewing_requested", f"{name} requested a viewing",
                   None, conversation_id=conversation_id)
        elif kind == "system" and (body or "").startswith("viewing_"):
            status = body.split(":", 1)[0][len("viewing_"):].replace("_", " ")
            notify(cur, member, "viewing_status_changed", f"Viewing {status}",
                   f"{name} updated the viewing request.", conversation_id=conversation_id)
        else:
            preview = "Shared a listing with you" if kind == "listing_share" and not body \
                else (body or "")[:100]
            notify(cur, member, "message_received", name, preview,
                   conversation_id=conversation_id, collapse=True)


def notify_listing_saved(cur, listing_id, saver_id):
    cur.execute("SELECT responsible_user_id, title FROM listings WHERE id = %s::uuid",
                [str(listing_id)])
    row = cur.fetchone()
    if not row or str(row[0]) == str(saver_id):
        return
    owner, title = row
    if already_sent(cur, owner, "listing_saved", listing_id):
        return
    notify(cur, owner, "listing_saved", "Someone saved your listing", title,
           listing_id=listing_id)


def notify_price_change(cur, listing_id, old_amount, new_amount, currency):
    cur.execute("SELECT title, responsible_user_id FROM listings WHERE id = %s::uuid",
                [str(listing_id)])
    row = cur.fetchone()
    if not row:
        return
    title, owner = row
    cur.execute("""SELECT user_id FROM saved_listings
                   WHERE listing_id = %s::uuid AND user_id <> %s::uuid LIMIT 1000""",
                [str(listing_id), str(owner)])
    savers = [r[0] for r in cur.fetchall()]
    for user_id in savers:
        notify(cur, user_id, "price_changed", "Price changed on a saved listing",
               f"{title}: {old_amount:,.0f} to {new_amount:,.0f} {currency}",
               listing_id=listing_id)


def notify_matching_searches(cur, listing_id):
    """A listing just went live: tell people whose saved search matches it."""
    from listings.search import BadParam, build_search       # imported late on purpose
    try:
        with transaction.atomic():
            cur.execute("SELECT title, responsible_user_id FROM listings WHERE id = %s::uuid",
                        [str(listing_id)])
            row = cur.fetchone()
            if not row:
                return
            title, owner = row
            cur.execute("""SELECT id, user_id, name, criteria FROM saved_searches
                           WHERE is_active AND notify AND user_id <> %s::uuid
                           ORDER BY created_at DESC LIMIT 500""", [str(owner)])
            searches = dict_rows(cur)
            cur.execute("SELECT id, code, data_type::text AS data_type "
                        "FROM attribute_definitions")
            defs = {r["code"]: r for r in dict_rows(cur)}
            matches = []
            for s in searches:
                criteria = {k: str(v) for k, v in (as_json(s["criteria"]) or {}).items()}
                try:
                    sql, params, _, _ = build_search(criteria, defs,
                                                     only_listing_id=listing_id)
                except BadParam:
                    continue
                cur.execute(sql, params)
                if cur.fetchone():
                    matches.append(s)
    except Exception:
        logger.exception("notification failed (saved searches)")
        return
    for s in matches:
        if already_sent(cur, s["user_id"], "new_matching_listing", listing_id):
            continue
        notify(cur, s["user_id"], "new_matching_listing", "New listing matches your search",
               f"{title}" + (f" ({s['name']})" if s["name"] else ""), listing_id=listing_id)
        cur.execute("UPDATE saved_searches SET last_notified_at = now() WHERE id = %s::uuid",
                    [str(s["id"])])