import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from math import ceil

from telethon import TelegramClient, errors, functions, types, utils

ChatPeer = types.InputPeerChat | types.InputPeerChannel | types.InputPeerUser


class TelegramSearchError(RuntimeError):
    """A Telegram error safe to return to the MCP client."""

    def __init__(
        self, message: str, *, code: str = "telegram_error", retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        self.retry_cursor: str | None = None

    @property
    def retryable(self) -> bool:
        return self.code in {"rate_limited", "timeout", "telegram_error"}


@dataclass(frozen=True)
class SearchHit:
    message_id: int
    date: datetime
    sender_id: int | None
    text: str
    url: str | None


@dataclass(frozen=True)
class SearchPage:
    hits: list[SearchHit]
    next_offset_id: int | None


@dataclass(frozen=True)
class MessageContext:
    message: SearchHit
    before: list[SearchHit]
    after: list[SearchHit]
    replied_to: SearchHit | None


@dataclass(frozen=True)
class RichMessage:
    message_id: int
    date: datetime
    sender_id: int | None
    text: str | None
    caption: str | None
    message_type: str
    text_status: str
    url: str | None


@dataclass(frozen=True)
class RichSearchPage:
    hits: list[RichMessage]
    next_offset_id: int | None


@dataclass(frozen=True)
class GlobalSearchOffset:
    rate: int
    peer: ChatPeer
    message_id: int


@dataclass(frozen=True)
class GlobalSearchHit(RichMessage):
    chat_id: int
    chat_title: str | None
    chat_username: str | None


@dataclass(frozen=True)
class GlobalSearchPage:
    hits: list[GlobalSearchHit]
    next_offset: GlobalSearchOffset | None
    inexact: bool = False


@dataclass(frozen=True)
class StoryAnchor:
    message: RichMessage
    replied_to: RichMessage | None
    parent_status: str
    is_user_author: bool
    use_history: bool = False
    parent_message_id: int | None = None


@dataclass(frozen=True)
class ReplyPage:
    hits: list[RichMessage]
    next_offset_id: int | None
    use_history: bool
    status: str
    rows_scanned: int = 0


class TelegramSearch:
    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._self_id: int | None = None

    @asynccontextmanager
    async def _open_chat(self, chat_id: int) -> AsyncIterator[ChatPeer]:
        async with _telegram_errors():
            try:
                reference = types.PeerUser(chat_id) if chat_id > 0 else chat_id
                peer = await self._client.get_input_entity(reference)
            except ValueError:
                raise TelegramSearchError(
                    "Chat is unavailable. Search again to refresh its access data, or run tg-mcp-setup chats.",
                    code="chat_unavailable",
                ) from None
            if isinstance(peer, types.InputPeerSelf):
                peer = await self._client.get_me(input_peer=True)
                if isinstance(peer, types.InputPeerUser):
                    self._self_id = peer.user_id
            if not isinstance(peer, (types.InputPeerChat, types.InputPeerChannel, types.InputPeerUser)) or utils.get_peer_id(peer) != chat_id:
                raise TelegramSearchError("The ID must resolve to the intended chat.", code="chat_unavailable")
            if isinstance(peer, types.InputPeerUser) and self._self_id is None:
                own_peer = await self._client.get_me(input_peer=True)
                if not isinstance(own_peer, types.InputPeerUser):
                    raise TelegramSearchError("Cannot identify the signed-in Telegram user.")
                self._self_id = own_peer.user_id

            yield peer

    async def search(
        self,
        chat_id: int,
        *,
        query: str | None,
        author: int | str | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        offset_id: int | None,
    ) -> SearchPage:
        async with self._open_chat(chat_id) as peer:
            sender = await _resolve_author(self._client, author)
            return await _search_pages(self._client, peer, query, sender, since, until, limit, offset_id, self._self_id)

    async def search_rich(
        self,
        chat_id: int,
        *,
        query: str,
        author: int | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        offset_id: int | None,
        after_message_id: int | None = None,
    ) -> RichSearchPage:
        async with self._open_chat(chat_id) as peer:
            sender = await _resolve_author(self._client, author)
            rows, next_offset = await _search_rows(
                self._client, peer, query, sender, since, until, limit, offset_id, after_message_id,
                max_batches=1, self_id=self._self_id,
            )
            return RichSearchPage([_rich_message(row, peer, self._self_id) for row in rows], next_offset)

    async def search_global(
        self,
        *,
        query: str,
        since: datetime | None,
        until: datetime,
        limit: int,
        offset: GlobalSearchOffset | None = None,
    ) -> GlobalSearchPage:
        """Fetch one native global page; offsets belong to Telegram's raw result order."""
        upper = ceil(until.timestamp())
        if upper <= 0:
            return GlobalSearchPage([], None)
        lower = max(ceil(since.timestamp()) - 1, 0) if since is not None else 0
        async with _telegram_errors():
            result = await self._client(functions.messages.SearchGlobalRequest(
                q=query, filter=types.InputMessagesFilterEmpty(),
                min_date=lower or None, max_date=upper if upper < 2**31 else None,
                offset_rate=offset.rate if offset is not None else 0,
                offset_peer=offset.peer if offset is not None else types.InputPeerEmpty(),
                offset_id=offset.message_id if offset is not None else 0, limit=limit,
            ))
            # Telethon saves full entities/access hashes from RPC results in its session.
            # Minimal entities are deliberately excluded by its session cache.
            entities = {
                utils.get_peer_id(entity): entity
                for entity in (*result.chats, *result.users)
            }
            for user in result.users:
                if isinstance(user, types.User) and user.is_self:
                    self._self_id = user.id
            rows = result.messages
            if self._self_id is None and any(
                isinstance(row, types.Message) and isinstance(row.peer_id, types.PeerUser)
                and row.from_id is None and row.out for row in rows
            ):
                own_peer = await self._client.get_me(input_peer=True)
                if not isinstance(own_peer, types.InputPeerUser):
                    raise TelegramSearchError("Cannot identify the signed-in Telegram user.")
                self._self_id = own_peer.user_id

            hits: list[GlobalSearchHit] = []
            seen: set[tuple[int, int]] = set()
            boundary = (utils.get_peer_id(offset.peer), offset.message_id) if offset is not None else None
            for row in rows:
                if not isinstance(row, types.Message) or row.id <= 0 or row.peer_id is None:
                    continue
                chat_id = utils.get_peer_id(row.peer_id)
                key = (chat_id, row.id)
                if key == boundary or key in seen:
                    continue
                seen.add(key)
                if (since is not None and row.date < since) or row.date >= until:
                    continue
                entity = entities.get(chat_id)
                # Rendering only needs a peer's type and ID, never its access hash.
                peer = _display_peer(row.peer_id)
                hits.append(GlobalSearchHit(
                    **asdict(_rich_message(row, peer, self._self_id)), chat_id=chat_id,
                    chat_title=utils.get_display_name(entity) or None if entity is not None else None,
                    chat_username=getattr(entity, "username", None),
                ))

            inexact = bool(getattr(result, "inexact", False))
            if not rows or isinstance(result, types.messages.Messages):
                return GlobalSearchPage(hits, None, inexact)
            last = rows[-1]
            if last.id <= 0 or getattr(last, "peer_id", None) is None:
                raise TelegramSearchError(
                    "Telegram returned a global-search page without a usable cursor.", code="stalled_offset",
                )
            last_id = utils.get_peer_id(last.peer_id)
            try:
                peer = utils.get_input_peer(entities.get(last_id), allow_self=False)
            except TypeError:
                try:
                    peer = await self._client.get_input_entity(last.peer_id)
                except (TypeError, ValueError):
                    raise TelegramSearchError(
                        "Telegram did not provide access to the chat needed for the next search page.",
                        code="chat_unavailable",
                    ) from None
            if isinstance(peer, types.InputPeerSelf):
                peer = await self._client.get_me(input_peer=True)
            if not isinstance(peer, (types.InputPeerChat, types.InputPeerChannel, types.InputPeerUser)) or (
                utils.get_peer_id(peer) != last_id
            ):
                raise TelegramSearchError("Telegram returned an unavailable search cursor chat.", code="chat_unavailable")
            rate = getattr(result, "next_rate", None)
            if rate is None:
                date = getattr(last, "date", None)
                if date is None:
                    raise TelegramSearchError(
                        "Telegram returned a global-search cursor without a date or rate.", code="stalled_offset",
                    )
                rate = int(date.timestamp())
            next_offset = GlobalSearchOffset(rate, peer, last.id)
            if offset is not None and (rate, last_id, last.id) == (
                offset.rate, utils.get_peer_id(offset.peer), offset.message_id,
            ):
                raise TelegramSearchError("Telegram global search stopped advancing.", code="stalled_offset")
            return GlobalSearchPage(hits, next_offset, inexact)

    async def get_search_start(self, chat_id: int, until: datetime) -> int | None:
        """Return an exclusive offset, zero for the full chat, or None for an empty range."""
        async with self._open_chat(chat_id) as peer:
            return await _search_start(self._client, peer, until)

    async def get_story_anchor(self, chat_id: int, message_id: int) -> StoryAnchor:
        async with self._open_chat(chat_id) as peer:
            message = await _get_exact_message(self._client, peer, message_id)
            if message is None:
                raise TelegramSearchError(
                    "The message is unavailable in the selected chat.", code="message_unavailable",
                )
            parent_message_id = None
            status = "none"
            reply = message.reply_to
            if isinstance(reply, types.MessageReplyHeader) and reply.reply_to_msg_id:
                if not _same_chat_reply(reply, chat_id):
                    status = "outside_chat"
                else:
                    parent_message_id = reply.reply_to_msg_id
                    status = "pending"
            return StoryAnchor(
                message=_rich_message(message, peer, self._self_id),
                replied_to=None,
                parent_status=status,
                is_user_author=isinstance(peer, types.InputPeerUser) or isinstance(message.from_id, types.PeerUser),
                use_history=bool(message.post) or not isinstance(peer, types.InputPeerChannel),
                parent_message_id=parent_message_id,
            )

    async def get_story_parent(self, chat_id: int, message_id: int) -> RichMessage | None:
        async with self._open_chat(chat_id) as peer:
            parent = await _get_exact_message(self._client, peer, message_id)
            return _rich_message(parent, peer, self._self_id) if parent is not None else None

    async def get_story_replies(
        self, chat_id: int, message_id: int, *, limit: int,
        offset_id: int | None, use_history: bool = False,
    ) -> ReplyPage:
        async with self._open_chat(chat_id) as peer:
            return await _reply_page(
                self._client, peer, message_id, limit, offset_id, use_history, self._self_id,
            )

    async def get_context(self, chat_id: int, message_id: int, *, before: int, after: int) -> MessageContext:
        async with self._open_chat(chat_id) as peer:
            # The history offset counts the anchor itself. Move back one extra slot
            # so the window contains the anchor as well as `after` newer messages.
            rows = await _get_history(
                self._client, peer, offset_id=message_id, add_offset=-(after + 1), limit=before + after + 1,
            )
            messages = {
                row.id: row for row in rows
                if isinstance(row, types.Message) and utils.get_peer_id(row.peer_id) == chat_id
            }
            anchor = messages.get(message_id)
            if anchor is None:
                raise TelegramSearchError("The message is unavailable in the selected chat.")

            parent = None
            reply = anchor.reply_to
            if (
                isinstance(reply, types.MessageReplyHeader) and reply.reply_to_msg_id
                and _same_chat_reply(reply, chat_id)
            ):
                parent = messages.get(reply.reply_to_msg_id)
                if parent is None:
                    parent = await _get_exact_message(self._client, peer, reply.reply_to_msg_id)

            older = sorted(mid for mid in messages if mid < message_id)
            newer = sorted(mid for mid in messages if mid > message_id)
            return MessageContext(
                message=_message_hit(anchor, peer, self._self_id),
                before=[_message_hit(messages[mid], peer, self._self_id) for mid in older[-before:]] if before else [],
                after=[_message_hit(messages[mid], peer, self._self_id) for mid in newer[:after]],
                replied_to=_message_hit(parent, peer, self._self_id) if parent is not None else None,
            )


@asynccontextmanager
async def _telegram_errors() -> AsyncIterator[None]:
    try:
        yield
    except errors.FloodWaitError as exc:
        raise TelegramSearchError(
            f"Telegram asks you to wait {exc.seconds} seconds before retrying.",
            code="rate_limited", retry_after_seconds=exc.seconds,
        ) from None
    except (errors.ChannelPrivateError, errors.ChannelInvalidError, errors.ChatIdInvalidError):
        raise TelegramSearchError("The chat is unavailable to this session.", code="chat_unavailable") from None
    except TimeoutError:
        raise
    except (errors.RPCError, OSError, ValueError, sqlite3.Error):
        raise TelegramSearchError("Telegram request failed. Check chat access and the connection.") from None


def _display_peer(peer: types.TypePeer) -> ChatPeer:
    """A peer for rendering only; zero hashes must never be used for Telegram requests."""
    if isinstance(peer, types.PeerChannel):
        return types.InputPeerChannel(peer.channel_id, 0)
    if isinstance(peer, types.PeerChat):
        return types.InputPeerChat(peer.chat_id)
    if isinstance(peer, types.PeerUser):
        return types.InputPeerUser(peer.user_id, 0)
    raise TelegramSearchError("Telegram returned an unsupported message peer.")


async def _get_history(
    client: TelegramClient,
    peer: ChatPeer,
    *,
    offset_id: int = 0,
    offset_date: int | None = None,
    add_offset: int = 0,
    limit: int,
) -> list[types.TypeMessage]:
    result = await client(functions.messages.GetHistoryRequest(
        peer=peer, offset_id=offset_id, offset_date=offset_date, add_offset=add_offset,
        limit=limit, max_id=0, min_id=0, hash=0,
    ))
    return result.messages


def _sender_id(message: types.Message, peer: ChatPeer, self_id: int | None) -> int | None:
    if message.from_id is not None:
        return utils.get_peer_id(message.from_id)
    if isinstance(peer, types.InputPeerUser):
        return self_id if message.out else peer.user_id
    return None


def _message_hit(message: types.Message, peer: ChatPeer, self_id: int | None = None) -> SearchHit:
    sender_id = _sender_id(message, peer, self_id)
    url = f"https://t.me/c/{peer.channel_id}/{message.id}" if isinstance(peer, types.InputPeerChannel) else None
    return SearchHit(message.id, message.date, sender_id, message.message or "", url)


async def _resolve_author(
    client: TelegramClient, author: int | str | None,
) -> types.InputPeerUser | None:
    if author is None:
        return None
    try:
        if isinstance(author, str):
            user = await client.get_entity(author)
            if not isinstance(user, types.User):
                raise ValueError
            sender = utils.get_input_peer(user, allow_self=False)
        else:
            sender = await client.get_input_entity(types.PeerUser(author))
            if isinstance(sender, types.InputPeerSelf):
                sender = await client.get_me(input_peer=True)
    except (ValueError, TypeError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError):
        raise TelegramSearchError(
            "Author is unavailable. Try a current @username or a known sender_id.", code="author_unavailable",
        ) from None
    if not isinstance(sender, types.InputPeerUser) or (
        isinstance(author, int) and sender.user_id != author
    ):
        raise TelegramSearchError("Author must resolve to a Telegram user.")
    return sender


async def _search_pages(
    client: TelegramClient,
    peer: ChatPeer,
    query: str | None,
    sender: types.InputPeerUser | None,
    since: datetime | None,
    until: datetime | None,
    limit: int,
    offset_id: int | None,
    self_id: int | None = None,
) -> SearchPage:
    rows, next_offset = await _search_rows(
        client, peer, query, sender, since, until, limit, offset_id or None, self_id=self_id,
    )
    return SearchPage([_message_hit(row, peer, self_id) for row in rows], next_offset)


async def _search_start(
    client: TelegramClient, peer: ChatPeer, until: datetime | None,
) -> int | None:
    if until is None:
        return 0
    timestamp = ceil(until.timestamp())
    if timestamp <= 0:
        return None
    if timestamp >= 2**31:
        return 0

    # Resolve the upper date bound into an exclusive message ID cursor.
    anchor = await _get_history(client, peer, offset_date=timestamp, limit=1)
    return min(anchor[0].id + 1, 2**31 - 1) if anchor else None


async def _search_rows(
    client: TelegramClient,
    peer: ChatPeer,
    query: str | None,
    sender: types.InputPeerUser | None,
    since: datetime | None,
    until: datetime | None,
    limit: int,
    offset_id: int | None,
    after_message_id: int | None = None,
    *,
    max_batches: int = 4,
    self_id: int | None = None,
) -> tuple[list[types.Message], int | None]:
    offset = await _search_start(client, peer, until) if offset_id is None else offset_id
    if offset is None:
        return [], None

    hits: list[types.Message] = []
    chat_id = utils.get_peer_id(peer)
    for _ in range(max_batches):
        result = await client(functions.messages.SearchRequest(
            peer=peer, q=query or "", from_id=sender, filter=types.InputMessagesFilterEmpty(),
            min_date=None, max_date=None, offset_id=offset, add_offset=0,
            limit=min(limit + 1, 51), max_id=0, min_id=after_message_id or 0, hash=0,
        ))
        rows = sorted(
            (row for row in result.messages if row.id > 0 and (offset == 0 or row.id < offset)),
            key=lambda row: row.id, reverse=True,
        )
        if not rows:
            return hits, None
        for row in rows:
            if after_message_id is not None and row.id <= after_message_id:
                return hits, None
            if not isinstance(row, (types.Message, types.MessageService)) or utils.get_peer_id(row.peer_id) != chat_id:
                continue
            if since is not None and row.date < since:
                return hits, None
            if not isinstance(row, types.Message) or (until is not None and row.date >= until):
                continue
            sender_id = _sender_id(row, peer, self_id)
            if sender is not None and sender_id != sender.user_id:
                continue
            # IDs advance across batches, but Telegram can repeat an ID within one batch.
            if hits and row.id == hits[-1].id:
                continue
            if len(hits) == limit:
                return hits, hits[-1].id
            hits.append(row)
        offset = rows[-1].id

    # A short page can contain unavailable messages. Keep the cursor so the
    # caller can continue after this call's fixed batch budget.
    return hits, offset


def _rich_message(message: types.Message, peer: ChatPeer, self_id: int | None = None) -> RichMessage:
    kind = _message_type(message)
    body = message.message if message.message and message.message.strip() else None
    has_caption = kind not in ("text", "link_preview")
    return RichMessage(
        message_id=message.id,
        date=message.date,
        sender_id=_sender_id(message, peer, self_id),
        text=body if not has_caption else None,
        caption=body if has_caption else None,
        message_type=kind,
        text_status=("caption" if has_caption else "text") if body is not None else "absent",
        url=f"https://t.me/c/{peer.channel_id}/{message.id}" if isinstance(peer, types.InputPeerChannel) else None,
    )


def _message_type(message: types.Message) -> str:
    media = message.media
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return "text"
    if isinstance(media, types.MessageMediaWebPage):
        return "link_preview"
    if isinstance(media, types.MessageMediaPhoto):
        return "photo"
    if isinstance(media, types.MessageMediaDocument):
        document = media.document
        if not isinstance(document, types.Document):
            return "document"
        for attribute in document.attributes:
            if isinstance(attribute, types.DocumentAttributeSticker):
                return "sticker"
            if isinstance(attribute, types.DocumentAttributeAudio):
                return "voice" if attribute.voice else "audio"
            if isinstance(attribute, types.DocumentAttributeVideo) and attribute.round_message:
                return "round_video"
        if any(isinstance(attribute, types.DocumentAttributeAnimated) for attribute in document.attributes):
            return "animation"
        if any(isinstance(attribute, types.DocumentAttributeVideo) for attribute in document.attributes):
            return "video"
        return "document"
    if isinstance(media, types.MessageMediaPoll):
        return "poll"
    if isinstance(media, types.MessageMediaContact):
        return "contact"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaGeoLive, types.MessageMediaVenue)):
        return "location"
    return "unsupported"


def _same_chat_reply(reply: types.MessageReplyHeader, chat_id: int) -> bool:
    return not reply.reply_to_scheduled and (
        reply.reply_to_peer_id is None or utils.get_peer_id(reply.reply_to_peer_id) == chat_id
    )


async def _get_exact_message(
    client: TelegramClient, peer: ChatPeer, message_id: int,
) -> types.Message | None:
    try:
        rows = await _get_history(client, peer, offset_id=message_id, add_offset=-1, limit=1)
    except (errors.MessageIdInvalidError, errors.MsgIdInvalidError):
        return None
    chat_id = utils.get_peer_id(peer)
    return next((
        row for row in rows
        if isinstance(row, types.Message) and row.id == message_id
        and row.peer_id is not None and utils.get_peer_id(row.peer_id) == chat_id
    ), None)


async def _reply_page(
    client: TelegramClient, peer: ChatPeer, message_id: int, limit: int,
    offset_id: int | None, use_history: bool,
    self_id: int | None = None,
) -> ReplyPage:
    history = use_history or not isinstance(peer, types.InputPeerChannel)
    offset = offset_id or 0
    chat_id = utils.get_peer_id(peer)
    if history:
        raw_rows = await _get_history(client, peer, offset_id=offset, limit=100)
    else:
        try:
            result = await client(functions.messages.GetRepliesRequest(
                peer=peer, msg_id=message_id, offset_id=offset, offset_date=None,
                add_offset=0, limit=100, max_id=0, min_id=0, hash=0,
            ))
        except errors.BadRequestError as exc:
            if not isinstance(exc, (
                errors.MsgIdInvalidError, errors.MessageIdInvalidError,
                errors.PeerIdInvalidError, errors.MethodInvalidError,
            )) and exc.message != "TOPIC_ID_INVALID":
                raise
            return ReplyPage([], offset_id, True, "more")
        raw_rows = result.messages
        # Ignore channel comments returned from a linked discussion chat. They use a different ID space.
        foreign = any(
            row.peer_id is not None and utils.get_peer_id(row.peer_id) != chat_id
            for row in raw_rows
        )
        if foreign or (not raw_rows and offset == 0):
            return ReplyPage([], offset_id, True, "more")

    rows = sorted(
        (row for row in raw_rows if row.id > 0 and (not offset or row.id < offset)),
        key=lambda row: row.id, reverse=True,
    )
    if not rows:
        if offset and any(row.id > 0 for row in raw_rows):
            raise TelegramSearchError("Telegram returned replies without advancing the cursor.", code="stalled_offset")
        return ReplyPage([], None, history, "complete")
    hits: list[RichMessage] = []
    for inspected, row in enumerate(rows, 1):
        if row.id <= message_id:
            return ReplyPage(hits, None, history, "complete", inspected)
        if not isinstance(row, types.Message) or row.peer_id is None:
            continue
        if utils.get_peer_id(row.peer_id) != chat_id:
            continue
        reply = row.reply_to
        if not isinstance(reply, types.MessageReplyHeader) or (
            reply.reply_to_msg_id != message_id or not _same_chat_reply(reply, chat_id)
        ):
            continue
        if hits and hits[-1].message_id == row.id:
            continue
        if len(hits) == limit:
            return ReplyPage(hits, hits[-1].message_id, history, "more", inspected)
        hits.append(_rich_message(row, peer, self_id))
    return ReplyPage(hits, rows[-1].id, history, "more", len(rows))
