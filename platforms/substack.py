"""Substack platform adapter — posts text Notes to Substack via Buffer.

Substack is connected as a channel in Buffer, so this adapter never talks to
Substack directly: create_post() hands the text to Buffer's queue, and Buffer
publishes it at the channel's next free posting time (06:00 / 12:00 / 18:00
America/Los_Angeles when this was wired up — change the times in Buffer, not
here).

Required env vars:
  BUFFER_ACCESS_TOKEN — OAuth token for Buffer's API
"""

import os

from core.buffer import get_buffer_post_state, send_to_buffer
from core.exceptions import PlatformAPIError
from core.models import Post
from platforms.base import PlatformBase

# Buffer channel ID for Alex's Substack.
#
#   Buffer org: "ACQ" (id 67dafe21c453882020852a9a)
#   Channel:    "Alex Hormozi" (service: substack)
#
# Hardcoded for the same reason Leila's channel IDs are: it is stable per
# account, and BUFFER_ACCESS_TOKEN is what actually gates access.
SUBSTACK_CHANNEL_ID = "6b1449ce8541f09ecb591d5c"


class Substack(PlatformBase):
    name = "substack"

    # Buffer publishes asynchronously, so the scheduler marks posts
    # 'sent_to_buffer' (not 'published') — see PlatformBase.
    publishes_via_buffer = True

    def __init__(self, channel_id: str | None = None) -> None:
        # channel_id is overridable because cron.buffer_reconcile rebuilds the
        # adapter from the channel id stored in the post's replay payload.
        self.channel_id = channel_id or SUBSTACK_CHANNEL_ID
        self.validate_config()

    def validate_config(self) -> None:
        self._check_env_vars("BUFFER_ACCESS_TOKEN")

    def refresh_credentials(self) -> None:
        """No-op — Buffer tokens are long-lived."""
        return

    def validate_credentials(self) -> bool:
        """Cheap read-only check that the Buffer token is accepted."""
        if not os.environ.get("BUFFER_ACCESS_TOKEN"):
            return False
        try:
            # Looking up a nonexistent post returns None for a good token and
            # raises for a bad one, without creating anything.
            get_buffer_post_state("000000000000000000000000")
            return True
        except Exception:
            return False

    def create_post(self, post: Post) -> str:
        """Queue a text Note on Substack via Buffer. Returns the Buffer post ID."""
        text = post.caption or ""
        if not text.strip():
            raise PlatformAPIError("Post has no text content", status_code=400)

        # media_url=None -> text-only post. caption_limit=len(text) disables
        # send_to_buffer's default 150-char TikTok truncation.
        return send_to_buffer(self.channel_id, text, None, caption_limit=len(text))

    def buffer_replay(self, post: Post) -> dict:
        """What cron.buffer_reconcile needs to re-send: just the channel."""
        return {"channel_id": self.channel_id}
