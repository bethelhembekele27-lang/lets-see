-- =====================================================================
-- LET'S SEE Properties - Phase 6B: groups, topics, reactions
-- Safe to run more than once. Adds only what 01_schema.sql does not have.
-- =====================================================================
BEGIN;

-- 1. Reactions: one reaction per person per message (tapping the same one removes it).
--    We store a short code, not the emoji itself. The app shows the emoji.
CREATE TABLE IF NOT EXISTS message_reactions (
  message_id uuid NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  user_id    uuid NOT NULL REFERENCES users(id)    ON DELETE CASCADE,
  reaction   text NOT NULL CHECK (reaction IN ('like','love','laugh','wow','sad','fire')),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (message_id, user_id)
);
CREATE INDEX IF NOT EXISTS message_reactions_message_idx ON message_reactions(message_id);

-- 2. Topics can be pinned (prototype: long-press a topic, "Pin topic").
ALTER TABLE conversation_topics ADD COLUMN IF NOT EXISTS is_pinned boolean NOT NULL DEFAULT false;

-- 3. Topic guests: a person added to ONE topic of a group without joining the whole group.
--    A guest is still a row in conversation_participants (messages need that), with is_guest = true.
--    A guest only sees the topics listed in topic_members.
ALTER TABLE conversation_participants ADD COLUMN IF NOT EXISTS is_guest boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS topic_members (
  topic_id uuid NOT NULL REFERENCES conversation_topics(id) ON DELETE CASCADE,
  user_id  uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  added_by uuid REFERENCES users(id),
  added_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (topic_id, user_id)
);
CREATE INDEX IF NOT EXISTS topic_members_user_idx ON topic_members(user_id);

-- 4. Fast "messages in this topic".
CREATE INDEX IF NOT EXISTS messages_topic_time_idx ON messages(topic_id, created_at DESC)
  WHERE topic_id IS NOT NULL;

COMMIT;