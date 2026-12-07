from django.db import connection, transaction
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from activity.events import record_event
from listings.views import not_found

from .helpers import (LIVE, MAX_BODY, SendThrottle, as_uuid, get_or_create_direct,
                      inbox_rows, is_blocked, load_messages, my_role, parse_when,
                      post_message)


def bad(message, status=400):
    return Response({"detail": message}, status=status)


class ConversationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        return [SendThrottle()] if self.request.method == "POST" else []

    def get(self, request):
        archived = request.query_params.get("archived") in ("1", "true", "True")
        try:
            limit = max(1, min(int(request.query_params.get("limit", 50)), 100))
        except ValueError:
            limit = 50
        with connection.cursor() as cur:
            items = inbox_rows(cur, request.user.id, archived=archived, limit=limit)
        return Response({"results": items})

    def post(self, request):
        """Start (or reopen) a chat with the poster of a listing."""
        user = request.user
        listing_id = as_uuid(request.data.get("listing_id"))
        message = str(request.data.get("message") or "").strip()
        if not listing_id:
            return bad("Send a listing_id. Chats start from a listing.")
        if len(message) > MAX_BODY:
            return bad("The message is too long.")
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute(f"SELECT responsible_user_id FROM listings "
                        f"WHERE id = %s::uuid AND {LIVE}", [listing_id])
            row = cur.fetchone()
            if not row:
                return not_found()
            poster_id = str(row[0])
            if poster_id == str(user.id):
                return bad("This is your own listing.")
            if is_blocked(cur, user.id, poster_id):
                return bad("You can't message this person.", 403)
            conversation_id, created, first_listing = get_or_create_direct(
                cur, user.id, poster_id, listing_id, "customer_started")
            if not created and first_listing != listing_id:
                post_message(cur, conversation_id, user.id, "listing_share",
                             listing_id=listing_id)       # new listing, same thread
            if message:
                post_message(cur, conversation_id, user.id, "text", body=message)
            if created:
                record_event(cur, "message_started", listing_id, user_id=str(user.id),
                             source="listing", skip_owner=True)
            summary = inbox_rows(cur, user.id, conversation_id=conversation_id)[0]
        return Response(summary, status=201 if created else 200)


class ConversationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, conversation_id):
        with connection.cursor() as cur:
            rows = inbox_rows(cur, request.user.id, conversation_id=conversation_id)
        return Response(rows[0]) if rows else not_found()

    def patch(self, request, conversation_id):
        """Your own settings for this chat: archived, muted, pinned."""
        fields, values = [], []
        for key in ("archived", "muted", "pinned"):
            if key in request.data:
                if not isinstance(request.data[key], bool):
                    return bad(f"{key} must be true or false.")
                fields.append(f"{key} = %s")
                values.append(request.data[key])
        if not fields:
            return bad("Nothing to update.")
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute(f"""UPDATE conversation_participants SET {', '.join(fields)}
                            WHERE conversation_id = %s::uuid AND user_id = %s::uuid
                                  AND left_at IS NULL""",
                        values + [str(conversation_id), str(request.user.id)])
            if not cur.rowcount:
                return not_found()
            rows = inbox_rows(cur, request.user.id, conversation_id=conversation_id)
        return Response(rows[0])


class MessagesView(APIView):
    """
    GET  /api/conversations/<id>/messages/             the newest 30
         ?before=<created_at of your oldest message>   older ones (scroll up)
         ?after=<created_at of your newest message>    what you missed (on return)
    POST /api/conversations/<id>/messages/             send
    """
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        return [SendThrottle()] if self.request.method == "POST" else []

    def get(self, request, conversation_id):
        before = parse_when(request.query_params.get("before"))
        after = parse_when(request.query_params.get("after"))
        try:
            limit = max(1, min(int(request.query_params.get("limit", 30)), 100))
        except ValueError:
            limit = 30
        with connection.cursor() as cur:
            if my_role(cur, conversation_id, request.user.id) is None:
                return not_found()
            messages, has_more = load_messages(cur, conversation_id, request.user.id,
                                               before=before, after=after, limit=limit)
        return Response({"results": messages, "has_more": has_more})

    def post(self, request, conversation_id):
        user = request.user
        body = str(request.data.get("body") or "").strip()
        listing_id = as_uuid(request.data.get("listing_id")) \
            if request.data.get("listing_id") else None
        reply_to = as_uuid(request.data.get("reply_to_id")) \
            if request.data.get("reply_to_id") else None
        if not body and not listing_id:
            return bad("Send a 'body' or a 'listing_id'.")
        if len(body) > MAX_BODY:
            return bad("The message is too long.")
        with transaction.atomic(), connection.cursor() as cur:
            role = my_role(cur, conversation_id, user.id)
            if role is None:
                return not_found()
            cur.execute("""SELECT type::text, members_can_send FROM conversations
                           WHERE id = %s::uuid""", [str(conversation_id)])
            kind_of_chat, members_can_send = cur.fetchone()
            if kind_of_chat == "direct":
                cur.execute("""SELECT user_id FROM conversation_participants
                               WHERE conversation_id = %s::uuid AND user_id <> %s::uuid""",
                            [str(conversation_id), str(user.id)])
                other = cur.fetchone()
                if other and is_blocked(cur, user.id, other[0]):
                    return bad("You can't message this person.", 403)
            if not members_can_send and role == "member":
                return bad("Only admins can send messages in this chat.", 403)
            if listing_id:
                cur.execute(f"SELECT 1 FROM listings WHERE id = %s::uuid AND {LIVE}",
                            [listing_id])
                if not cur.fetchone():
                    return bad("That listing is not available.", 404)
            if reply_to:
                cur.execute("""SELECT 1 FROM messages
                               WHERE id = %s::uuid AND conversation_id = %s::uuid""",
                            [reply_to, str(conversation_id)])
                if not cur.fetchone():
                    return bad("reply_to_id is not in this chat.")
            message_id, _ = post_message(
                cur, conversation_id, user.id, "listing_share" if listing_id else "text",
                body=body or None, reply_to_id=reply_to, listing_id=listing_id)
            if listing_id:
                record_event(cur, "listing_shared", listing_id, user_id=str(user.id),
                             source="chat", skip_owner=True)
            messages, _ = load_messages(cur, conversation_id, user.id, only_id=message_id,
                                        limit=1)
        return Response(messages[0], status=201)


class ReadView(APIView):
    """POST /api/conversations/<id>/read/  marks everything up to now as read"""
    permission_classes = [IsAuthenticated]

    def post(self, request, conversation_id):
        with connection.cursor() as cur:
            cur.execute("""
                UPDATE conversation_participants cp
                SET last_read_message_id = (
                      SELECT m.id FROM messages m WHERE m.conversation_id = cp.conversation_id
                      ORDER BY m.created_at DESC, m.id DESC LIMIT 1)
                WHERE cp.conversation_id = %s::uuid AND cp.user_id = %s::uuid
                      AND cp.left_at IS NULL""",
                        [str(conversation_id), str(request.user.id)])
            if not cur.rowcount:
                return not_found()
        return Response(status=204)


class MessageItemView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, message_id):
        """Edit your own text message."""
        body = str(request.data.get("body") or "").strip()
        if not body or len(body) > MAX_BODY:
            return bad("Send the new text in 'body'.")
        with connection.cursor() as cur:
            cur.execute("""UPDATE messages SET body = %s, edited_at = now()
                           WHERE id = %s::uuid AND sender_user_id = %s::uuid
                                 AND kind = 'text' AND deleted_at IS NULL
                           RETURNING conversation_id""",
                        [body, str(message_id), str(request.user.id)])
            row = cur.fetchone()
            if not row:
                return not_found()
            messages, _ = load_messages(cur, row[0], request.user.id, only_id=message_id,
                                        limit=1)
        return Response(messages[0])

    def delete(self, request, message_id):
        """?for=me (default) hides it for you. ?for=everyone removes it for all."""
        everyone = request.query_params.get("for") == "everyone"
        user = request.user
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("""SELECT m.conversation_id, m.sender_user_id FROM messages m
                           WHERE m.id = %s::uuid""", [str(message_id)])
            row = cur.fetchone()
            if not row or my_role(cur, row[0], user.id) is None:
                return not_found()
            if everyone:
                if str(row[1]) != str(user.id):
                    return bad("You can only delete your own messages for everyone.", 403)
                cur.execute("""UPDATE messages SET deleted_at = now(), body = NULL
                               WHERE id = %s::uuid AND deleted_at IS NULL""",
                            [str(message_id)])
            else:
                cur.execute("""INSERT INTO message_user_deletions(message_id, user_id)
                               VALUES (%s::uuid, %s::uuid) ON CONFLICT DO NOTHING""",
                            [str(message_id), str(user.id)])
        return Response(status=204)


class UnreadView(APIView):
    """GET /api/me/unread/  the number for the app's badge (muted chats not counted)"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        with connection.cursor() as cur:
            cur.execute("""
                SELECT count(*) FROM messages m
                JOIN conversation_participants cp
                     ON cp.conversation_id = m.conversation_id
                        AND cp.user_id = %s::uuid AND cp.left_at IS NULL
                        AND NOT cp.muted AND NOT cp.archived
                WHERE m.sender_user_id <> %s::uuid AND m.deleted_at IS NULL
                      AND m.created_at > COALESCE(
                            (SELECT r.created_at FROM messages r
                             WHERE r.id = cp.last_read_message_id),
                            '-infinity'::timestamptz)""",
                        [str(request.user.id), str(request.user.id)])
            return Response({"unread": cur.fetchone()[0]})