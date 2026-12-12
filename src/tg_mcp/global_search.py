import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime

from .multi_search import PAGE_TIMEOUT, REQUEST_TIMEOUT
from .page_cursors import CursorPages
from .telegram_search import GlobalSearchHit, GlobalSearchOffset, TelegramSearch, TelegramSearchError


@dataclass(frozen=True)
class GlobalSearchMatch(GlobalSearchHit):
    chat_alias: str | None
    content_truncated: bool


@dataclass(frozen=True)
class GlobalSearchResult:
    hits: list[GlobalSearchMatch]
    next_cursor: str | None
    inexact: bool


@dataclass(frozen=True)
class _Filters:
    query: str
    since: datetime | None
    until: datetime
    limit: int
    max_text_chars: int


class GlobalSearch:
    """Native Telegram pagination with bounded, replayable MCP continuations."""

    def __init__(self, backend: TelegramSearch, requests: asyncio.Semaphore, chats: dict[str, int]) -> None:
        self._backend = backend
        self._requests = requests
        self._aliases = {chat_id: alias for alias, chat_id in chats.items()}
        self._pages: CursorPages[GlobalSearchResult] = CursorPages()

    async def search(
        self, *, query: str, since: datetime | None, until: datetime, limit: int, max_text_chars: int = 400,
    ) -> GlobalSearchResult:
        filters = _Filters(query, since, until, limit, max_text_chars)

        async def load() -> GlobalSearchResult:
            return await self._page(filters, None)

        try:
            return await load()
        except TelegramSearchError as exc:
            if exc.retryable:
                exc.retry_cursor = self._pages.add(load, kind="retry")
            raise

    async def resume(self, cursor: str) -> GlobalSearchResult:
        try:
            return await self._pages.get(cursor)
        except TelegramSearchError as exc:
            if exc.retryable:
                exc.retry_cursor = cursor
            raise

    async def _page(
        self, filters: _Filters, offset: GlobalSearchOffset | None, inexact: bool = False,
    ) -> GlobalSearchResult:
        try:
            async with asyncio.timeout(PAGE_TIMEOUT), self._requests, asyncio.timeout(REQUEST_TIMEOUT):
                page = await self._backend.search_global(
                    query=filters.query, since=filters.since, until=filters.until,
                    limit=filters.limit, offset=offset,
                )
        except TimeoutError:
            raise TelegramSearchError("Telegram global search timed out. Retry the same page.", code="timeout") from None

        hits: list[GlobalSearchMatch] = []
        for hit in page.hits:
            payload = asdict(hit)
            truncated = False
            for name in ("text", "caption"):
                body = payload[name]
                if body is not None and len(body) > filters.max_text_chars:
                    payload[name] = body[:filters.max_text_chars] or None
                    truncated = True
            hits.append(GlobalSearchMatch(
                **payload, chat_alias=self._aliases.get(hit.chat_id), content_truncated=truncated,
            ))

        inexact = inexact or page.inexact
        next_cursor = None
        next_offset = page.next_offset
        if next_offset is not None:
            next_cursor = self._pages.add(lambda: self._page(filters, next_offset, inexact))
        return GlobalSearchResult(hits, next_cursor, inexact)
