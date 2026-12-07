import logging
import os

logger = logging.getLogger(__name__)


def send(devices, title, body, data):
    """Sends one push message to each device: a list of (platform, token).

    Development mode (no Firebase keys yet): the message is printed in the server
    window, so you can see exactly what a phone would receive.
    """
    if os.getenv("FCM_PROJECT_ID") and os.getenv("FCM_CREDENTIALS_FILE"):
        logger.warning("Firebase sending is not connected yet, message not sent.")
        return
    for platform, token in devices:
        line = f"[PUSH dev -> {platform} {token[:10]}...] {title} | {body} | {data}"
        print(line.encode("ascii", "replace").decode(), flush=True)