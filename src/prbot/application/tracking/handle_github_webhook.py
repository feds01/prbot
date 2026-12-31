import logging

from prbot.application.exclusions.manage_self_reviews import MUTE_SELF_REVIEWS_KEY
from prbot.application.tracking.reaction_manager import ReactionManager
from prbot.domain.common.ports import ScopeSettingsPort
from prbot.domain.emoji.ports import EmojiConfigResolverPort
from prbot.domain.emoji.value_objects import EmojiConfig
from prbot.domain.exclusions.ports import UserExclusionPort
from prbot.domain.tracking.entities import TrackedPR
from prbot.domain.tracking.ports import (
    PRRepositoryPort,
    PRSourcePort,
    ReactionPort,
    SourceRateLimitError,
)
from prbot.domain.tracking.status_resolver import remove_ignored_activity, resolve_pr_status
from prbot.domain.tracking.value_objects import PRInfo, PRStatus, PRUrl

logger = logging.getLogger(__name__)


class HandleGitHubWebhook:
    """Use case: a source webhook fires, update all tracked messages."""

    def __init__(  # noqa: PLR0913 - constructor injection: each collaborator is a named port
        self,
        *,
        source: PRSourcePort,
        reactions: ReactionPort,
        pr_repository: PRRepositoryPort,
        emoji_resolver: EmojiConfigResolverPort,
        user_exclusions: UserExclusionPort,
        scope_settings: ScopeSettingsPort,
    ) -> None:
        self._source = source
        self._reactions = ReactionManager(reactions)
        self._repo = pr_repository
        self._emoji_resolver = emoji_resolver
        self._user_exclusions = user_exclusions
        self._scope_settings = scope_settings

    async def execute(
        self,
        owner: str,
        repo: str,
        number: int,
        sender: str | None = None,
        *,
        is_state_change: bool = False,
    ) -> bool:
        """Re-evaluate PR status and update reactions on all messages tracking it.

        An excluded *sender* is skipped, unless the event is a state change: a
        merged PR is merged whoever merged it.

        Returns whether the PR was actually evaluated, so bulk callers can tell
        a genuine pass from a skipped one. Raises ``SourceRateLimitError`` rather
        than swallowing it: there is no budget left for the PRs still queued.
        """
        pr_url = PRUrl(owner=owner, repo=repo, number=number)

        tracked_prs = await self._repo.find_by_pr_url(pr_url)
        if not tracked_prs:
            logger.debug("No tracked messages for %s", pr_url)
            return True

        try:
            pr_info = await self._source.fetch_pr_info(pr_url)
        except SourceRateLimitError:
            raise
        except Exception:
            logger.warning("Failed to fetch PR info for %s, skipping", pr_url, exc_info=True)
            return False

        # Cache per scope-chain to avoid repeated DB queries for identical scopes
        config_cache: dict[tuple[str, ...], EmojiConfig] = {}
        filtered_cache: dict[tuple[str, ...], PRInfo] = {}

        for tracked in tracked_prs:
            if sender is not None and not is_state_change:
                excluded = await self._user_exclusions.is_excluded(list(tracked.scope_keys), sender)
                if excluded:
                    logger.info(
                        "Skipping %s for %s — sender %r is excluded",
                        pr_url,
                        tracked.message_ref,
                        sender,
                    )
                    continue

            cache_key = tracked.scope_keys
            if cache_key not in filtered_cache:
                excluded_logins = await self._user_exclusions.excluded_logins(list(cache_key))
                mute = bool(await self._scope_settings.get(list(cache_key), MUTE_SELF_REVIEWS_KEY))
                filtered_cache[cache_key] = remove_ignored_activity(
                    pr_info,
                    excluded_logins=excluded_logins,
                    mute_self_review_comments=mute,
                )
            pr_info_without_ignored = filtered_cache[cache_key]
            status = resolve_pr_status(pr_info_without_ignored)

            if cache_key not in config_cache:
                config_cache[cache_key] = await self._emoji_resolver.resolve(
                    list(tracked.scope_keys)
                )
            config = config_cache[cache_key]

            await self._sync_reactions(tracked, config, status, pr_info_without_ignored)

        return True

    async def _sync_reactions(
        self,
        tracked: TrackedPR,
        config: EmojiConfig,
        status: PRStatus,
        pr_info: PRInfo,
    ) -> None:
        """Add the reactions *tracked* now warrants, take back stale ones, and persist both."""
        reactions = self._reactions.plan(config, status, pr_info, tracked)
        for emoji in await self._reactions.apply(tracked.message_ref, reactions):
            await self._repo.add_emoji(tracked.pr_url, tracked.message_ref, emoji)

        removals = self._reactions.plan_removals(config, pr_info, tracked)
        for emoji in await self._reactions.remove(tracked.message_ref, removals):
            await self._repo.remove_emoji(tracked.pr_url, tracked.message_ref, emoji)
