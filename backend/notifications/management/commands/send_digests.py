from django.core.management.base import BaseCommand
from django.db import connection

from notifications.service import push_to_user


class Command(BaseCommand):
    help = ("Sends ONE summary push per person for their unread property alerts "
            "of the last 24 hours. Run it once a day.")

    def handle(self, *args, **options):
        sent = 0
        with connection.cursor() as cur:
            cur.execute("""
                SELECT n.user_id, count(*)
                FROM notifications n
                JOIN notification_types t ON t.id = n.type_id
                LEFT JOIN notification_preferences np
                     ON np.user_id = n.user_id AND np.category = t.category
                        AND np.channel = 'push'
                WHERE t.category = 'property_alerts' AND n.read_at IS NULL
                      AND n.created_at > now() - interval '1 day'
                      AND COALESCE(np.enabled, true)
                GROUP BY n.user_id""")
            people = cur.fetchall()
            for user_id, count in people:
                body = f"You have {count} new alert{'s' if count != 1 else ''}."
                if push_to_user(cur, user_id, "Let's See Properties", body,
                                {"type": "digest"}):
                    sent += 1
        self.stdout.write(f"Digest sent to {sent} of {len(people)} people.")