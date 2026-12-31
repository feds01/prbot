import logging
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from slack_sdk.web.async_client import AsyncWebClient

from prbot.application.tracking.backfill_missed_messages import HistoryItem
from prbot.domain.tracking.value_objects import MessageRef

logger = logging.getLogger(__name__)

INTEGRATION_ID = "slack"

# A Slack message permalink, https://<workspace>.slack.com/archives/<channel>/p<ts>,
# where <ts> is the message timestamp with its decimal point dropped.
_PERMALINK_REGEX = re.compile(r"slack\.com/archives/([A-Z0-9]+)/p(\d{10})(\d{6})")


def encode_ref(channel: str, ts: str) -> MessageRef:
    """Encode a Slack channel and timestamp into a MessageRef."""
    return MessageRef(integration_id=INTEGRATION_ID, ref=f"{channel}:{ts}")


def seed_cursor() -> str:
    """Return a Unix float timestamp for the current time — Slack's cursor format."""
    return f"{time.time():.6f}"


def decode_ref(message_ref: MessageRef) -> tuple[str, str]:
    """Decode a Slack MessageRef into (channel, timestamp)."""
    channel, ts = message_ref.ref.split(":", 1)
    return channel, ts


def message_text(message: Mapping[str, object]) -> str:
    """Return the text to scan for PR URLs: the message's own plus any it forwards.

    A forwarded message carries only the forwarder's (often empty) comment in
    ``text``; the original message's text arrives as an attachment flagged
    ``is_share``.
    """
    parts = [str(message.get("text") or "")]
    attachments = message.get("attachments")
    if isinstance(attachments, list):
        parts.extend(
            str(attachment.get("text") or "")
            for attachment in attachments
            if isinstance(attachment, dict) and attachment.get("is_share")
        )
    return "\n".join(part for part in parts if part)


@dataclass(frozen=True)
class ChannelInfo:
    """Minimal info about a Slack channel the bot is a member of."""

    id: str
    team_id: str


# Slack short-names that diverge from the derived Unicode name. The derivation
# (Unicode name → snake_case) matches Slack for most emoji, but a few Slack
# aliases differ — e.g. ❌ is `:x:`, not `:cross_mark:`.
_SLACK_NAME_ALIASES: dict[str, str] = {
    "cross_mark": "x",
    "clockwise_rightwards_and_leftwards_open_circle_arrows": "repeat",
}


class SlackErrorCode(StrEnum):
    """Slack API error codes we handle specially when a reaction fails.

    slack_sdk raises these embedded in a longer message, so we detect them by
    substring (see ``_slack_error_code``).
    """

    ALREADY_REACTED = "already_reacted"
    INVALID_NAME = "invalid_name"
    NO_REACTION = "no_reaction"
    MESSAGE_NOT_FOUND = "message_not_found"


class _MessageGoneError(Exception):
    """The target message no longer exists — retrying any emoji is pointless."""


class SlackGateway:
    """Concrete adapter: manages Slack emoji reactions via the Slack Web API."""

    def __init__(self, client: AsyncWebClient) -> None:
        self._client = client

    @staticmethod
    def _resolve_emoji_name(emoji: str) -> str:
        """Resolve an emoji reference to a Slack-compatible name.

        Slack's reactions API requires emoji names (e.g. "headstone"), not
        Unicode characters.  If the value is already ASCII it is assumed to
        be a name.  Otherwise, derive the name from the Unicode character
        name (e.g. 🪦 → "headstone").
        """
        if emoji.isascii():
            return emoji

        # Use the Unicode name of the first character, lowercased with
        # spaces replaced by underscores — this matches Slack's naming
        # convention for most standard emoji.
        try:
            name = unicodedata.name(emoji[0]).lower().replace(" ", "_").replace("-", "_")
        except ValueError:
            return emoji
        return _SLACK_NAME_ALIASES.get(name, name)

    async def add_reaction(
        self,
        message_ref: MessageRef,
        emoji: str,
        fallback_emoji: str | None = None,
    ) -> None:
        channel, timestamp = decode_ref(message_ref)
        try:
            if await self._try_react(channel, timestamp, emoji):
                return
            if fallback_emoji is None:
                return
            if await self._try_react(channel, timestamp, fallback_emoji):
                logger.info(
                    "Used fallback emoji %r for %s:%s (primary %r unavailable)",
                    fallback_emoji,
                    channel,
                    timestamp,
                    emoji,
                )
        except _MessageGoneError:
            return

    async def remove_reaction(
        self,
        message_ref: MessageRef,
        emoji: str,
        fallback_emoji: str | None = None,
    ) -> None:
        channel, timestamp = decode_ref(message_ref)
        try:
            # Mirrors add_reaction: the fallback only lands when the primary didn't.
            if await self._try_unreact(channel, timestamp, emoji):
                return
            if fallback_emoji is not None:
                await self._try_unreact(channel, timestamp, fallback_emoji)
        except _MessageGoneError:
            return

    @staticmethod
    def _slack_error_code(message: str) -> SlackErrorCode | None:
        """Extract a known Slack API error code from an exception message, or None."""
        return next((code for code in SlackErrorCode if code.value in message), None)

    async def _try_react(self, channel: str, timestamp: str, emoji: str) -> bool:
        """Add a reaction, swallowing benign failures. Returns True on success."""
        try:
            await self._client.reactions_add(
                channel=channel,
                timestamp=timestamp,
                name=self._resolve_emoji_name(emoji),
            )
        except Exception as exc:
            match self._slack_error_code(str(exc)):
                case SlackErrorCode.ALREADY_REACTED:
                    logger.debug("Already reacted with %s", emoji)
                    return True
                case SlackErrorCode.INVALID_NAME | SlackErrorCode.NO_REACTION:
                    logger.warning(
                        "Unknown emoji %r in workspace for %s:%s", emoji, channel, timestamp
                    )
                    return False
                case SlackErrorCode.MESSAGE_NOT_FOUND:
                    logger.warning(
                        "Message %s:%s no longer exists, skipping reaction", channel, timestamp
                    )
                    raise _MessageGoneError from exc
                case _:
                    raise
        else:
            return True

    async def _try_unreact(self, channel: str, timestamp: str, emoji: str) -> bool:
        """Remove a reaction, swallowing benign failures. Returns True if one was removed."""
        try:
            await self._client.reactions_remove(
                channel=channel,
                timestamp=timestamp,
                name=self._resolve_emoji_name(emoji),
            )
        except Exception as exc:
            match self._slack_error_code(str(exc)):
                case SlackErrorCode.NO_REACTION | SlackErrorCode.INVALID_NAME:
                    logger.debug("No %r reaction to remove on %s:%s", emoji, channel, timestamp)
                    return False
                case SlackErrorCode.MESSAGE_NOT_FOUND:
                    logger.warning(
                        "Message %s:%s no longer exists, skipping reaction removal",
                        channel,
                        timestamp,
                    )
                    raise _MessageGoneError from exc
                case _:
                    raise
        else:
            return True

    async def resolve_text(self, message: Mapping[str, object]) -> str:
        """Return ``message_text`` plus the text of each Slack message it links to.

        Bumping a PR by posting a link to the message that announced it reads
        like a forward, but Slack attaches no ``is_share`` copy of the original,
        so the linked message has to be fetched. Links are followed one level.
        """
        text = message_text(message)
        links = dict.fromkeys(
            (channel, f"{seconds}.{micros}")
            for channel, seconds, micros in _PERMALINK_REGEX.findall(text)
        )
        linked = [await self._linked_message_text(channel, ts) for channel, ts in links]
        return "\n".join(part for part in [text, *linked] if part)

    async def _linked_message_text(self, channel: str, ts: str) -> str:
        """Return the text of the message at *channel*/*ts*, or "" if it can't be read."""
        try:
            # conversations.replies also finds thread replies, which
            # conversations.history doesn't; it may return the thread's parent too.
            resp = await self._client.conversations_replies(
                channel=channel, ts=ts, oldest=ts, latest=ts, inclusive=True
            )
        except Exception:
            logger.warning("Could not read linked message %s:%s", channel, ts, exc_info=True)
            return ""
        return next(
            (message_text(msg) for msg in resp.get("messages", []) if msg.get("ts") == ts), ""
        )

    async def list_bot_channels(self) -> list[ChannelInfo]:
        """List all channels the bot is a member of, using cursor-based pagination."""
        channels: list[ChannelInfo] = []
        cursor: str | None = None

        while True:
            resp = await self._client.users_conversations(
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=200,
                cursor=cursor,
            )
            channels.extend(
                ChannelInfo(
                    id=ch["id"],
                    team_id=ch.get("shared_team_ids", [ch.get("context_team_id", "")])[0]
                    if ch.get("shared_team_ids")
                    else ch.get("context_team_id", ""),
                )
                for ch in resp.get("channels", [])
            )

            next_cursor = resp.get("response_metadata", {}).get("next_cursor", "")
            if not next_cursor:
                break
            cursor = str(next_cursor)

        return channels

    async def fetch_channel_history(
        self,
        channel: str,
        team_id: str,
        oldest: str | None = None,
    ) -> AsyncIterator[HistoryItem]:
        """Fetch messages from a channel, optionally since a given timestamp."""
        cursor: str | None = None

        while True:
            resp = await self._client.conversations_history(
                channel=channel,
                limit=200,
                oldest=oldest,
                cursor=cursor,
            )
            for msg in resp.get("messages", []):
                text = await self.resolve_text(msg)
                ts = msg.get("ts", "")
                if text and ts:
                    yield HistoryItem(
                        text=text,
                        ts=ts,
                        channel_id=channel,
                        team_id=team_id,
                    )

            if not resp.get("has_more"):
                break
            next_cursor = resp.get("response_metadata", {}).get("next_cursor", "")
            if not next_cursor:
                break
            cursor = str(next_cursor)
