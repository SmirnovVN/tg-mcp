from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from telethon import errors, functions, types
from telethon.sessions import MemorySession

from tg_mcp.telegram_search import GlobalSearchOffset, TelegramSearch, TelegramSearchError


class GlobalSearchBackendTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.date = datetime(2026, 12, 1, tzinfo=UTC)
        self.until = self.date + timedelta(days=1)
        self.channel = types.Channel(
            id=77, title="Creator tools", photo=types.ChatPhotoEmpty(), date=self.date,
            access_hash=123, username="creator_tools", broadcast=True,
        )
        self.own = types.User(id=999, access_hash=456, first_name="Me", is_self=True)
        self.client = AsyncMock()
        self.client.session = MemorySession()
        self.client.get_input_entity.side_effect = self.client.session.get_input_entity
        self.client.get_me.return_value = types.InputPeerUser(self.own.id, self.own.access_hash)
        self.responses = []

        async def rpc(request):
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            # Match Telethon's automatic entity processing in TelegramClient.__call__.
            self.client.session.process_entities(response)
            return response

        self.client.side_effect = rpc
        self.backend = TelegramSearch(self.client)

    def message(self, message_id=42, *, peer=None, date=None, **kwargs):
        return types.Message(
            id=message_id, peer_id=peer or types.PeerChannel(self.channel.id),
            date=date or self.date, message=kwargs.pop("message", "UGC creator"), **kwargs,
        )

    def page(self, messages, *, chats=None, users=None, terminal=False, **kwargs):
        payload = dict(
            messages=messages, topics=[], chats=[self.channel] if chats is None else chats,
            users=[self.own] if users is None else users,
        )
        if terminal:
            return types.messages.Messages(**payload)
        return types.messages.MessagesSlice(count=100, **payload, **kwargs)

    async def search(self, **kwargs):
        return await self.backend.search_global(
            query="UGC", since=kwargs.pop("since", None), until=kwargs.pop("until", self.until),
            limit=kwargs.pop("limit", 20), **kwargs,
        )

    async def test_native_search_keeps_peer_types_and_media_and_deduplicates(self):
        user = types.User(id=77, access_hash=321, first_name="Alice", username="alice")
        group = types.Chat(id=77, title="Creators", photo=types.ChatPhotoEmpty(), participants_count=3,
                           date=self.date, version=1)
        channel_message = self.message(media=types.MessageMediaPhoto(photo=types.PhotoEmpty(1)))
        self.responses = [self.page([
            channel_message, channel_message, self.message(peer=types.PeerChat(77)),
            self.message(peer=types.PeerUser(77)),
        ], chats=[self.channel, group], users=[user], next_rate=314, inexact=True)]

        page = await self.search()

        self.assertEqual([hit.chat_id for hit in page.hits], [-1000000000077, -77, 77])
        self.assertEqual([hit.chat_title for hit in page.hits], ["Creator tools", "Creators", "Alice"])
        self.assertEqual(page.hits[0].chat_username, "creator_tools")
        self.assertEqual(page.hits[0].caption, "UGC creator")
        self.assertIsNone(page.hits[0].text)
        self.assertEqual(page.hits[0].url, "https://t.me/c/77/42")
        self.assertTrue(page.inexact)
        self.assertEqual(page.next_offset.rate, 314)
        self.assertEqual(page.next_offset.peer, types.InputPeerUser(77, 321))
        self.assertEqual(page.next_offset.message_id, 42)
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.messages.SearchGlobalRequest)
        self.assertEqual((request.q, request.limit, request.offset_rate, request.offset_id), ("UGC", 20, 0, 0))
        self.assertIsInstance(request.offset_peer, types.InputPeerEmpty)
        self.assertIsInstance(request.filter, types.InputMessagesFilterEmpty)

    async def test_short_pages_keep_native_cursor_and_fallback_rate_until_empty(self):
        self.responses = [
            self.page([self.message(100)], next_rate=123),
            self.page([self.message(99)]),
            self.page([]),
        ]
        first = await self.search()
        second = await self.search(offset=first.next_offset)
        third = await self.search(offset=second.next_offset)

        self.assertEqual(first.next_offset.rate, 123)
        self.assertEqual(second.next_offset.rate, int(self.date.timestamp()))
        self.assertIsNone(third.next_offset)
        requests = [call.args[0] for call in self.client.await_args_list]
        self.assertEqual([request.offset_id for request in requests], [0, 100, 99])
        self.assertEqual([request.offset_rate for request in requests], [0, 123, int(self.date.timestamp())])
        self.assertEqual(requests[1].offset_peer, types.InputPeerChannel(77, 123))

    async def test_media_without_visible_text_is_preserved(self):
        self.responses = [self.page([
            self.message(message="", media=types.MessageMediaPhoto(photo=types.PhotoEmpty(1))),
        ], terminal=True)]
        page = await self.search()
        self.assertEqual(len(page.hits), 1)
        self.assertEqual(page.hits[0].message_type, "photo")
        self.assertEqual(page.hits[0].text_status, "absent")
        self.assertIsNone(page.hits[0].text)
        self.assertIsNone(page.hits[0].caption)

    async def test_raw_frontier_advances_past_filtered_and_service_messages(self):
        since = self.date
        service = types.MessageService(
            id=39, peer_id=types.PeerChannel(77), date=self.date - timedelta(seconds=1),
            action=types.MessageActionPinMessage(),
        )
        self.responses = [self.page([
            self.message(42, date=self.until), self.message(41), service,
        ], next_rate=123)]

        page = await self.search(since=since)

        self.assertEqual([hit.message_id for hit in page.hits], [41])
        self.assertEqual(page.next_offset.message_id, 39)
        request = self.client.await_args.args[0]
        self.assertEqual(request.min_date, int(since.timestamp()) - 1)
        self.assertEqual(request.max_date, int(self.until.timestamp()))

    async def test_fractional_date_bounds_and_empty_filtered_page_keep_continuation(self):
        since = self.date + timedelta(microseconds=100)
        until = self.until + timedelta(microseconds=100)
        self.responses = [self.page([self.message()], next_rate=123)]
        page = await self.search(since=since, until=until)
        self.assertEqual(page.hits, [])
        self.assertIsNotNone(page.next_offset)
        request = self.client.await_args.args[0]
        self.assertEqual(request.min_date, int(self.date.timestamp()))
        self.assertEqual(request.max_date, int(self.until.timestamp()) + 1)

    async def test_terminal_response_does_not_repeat_and_boundary_is_not_emitted_again(self):
        offset = GlobalSearchOffset(123, types.InputPeerChannel(77, 123), 42)
        self.responses = [self.page([self.message(), self.message(41)], terminal=True)]
        page = await self.search(offset=offset)
        self.assertEqual([hit.message_id for hit in page.hits], [41])
        self.assertIsNone(page.next_offset)

    async def test_repeated_or_unusable_native_frontier_is_an_error(self):
        offset = GlobalSearchOffset(123, types.InputPeerChannel(77, 123), 42)
        for rows, cursor in (([self.message()], offset), ([types.MessageEmpty(id=9, peer_id=None)], None)):
            with self.subTest(rows=rows):
                self.responses = [self.page(rows, next_rate=123)]
                with self.assertRaises(TelegramSearchError) as caught:
                    await self.search(offset=cursor)
                self.assertEqual(caught.exception.code, "stalled_offset")

    async def test_new_channel_is_available_for_context_through_the_session_cache(self):
        anchor = self.message()
        self.responses = [self.page([anchor]), SimpleNamespace(messages=[anchor])]
        page = await self.search()
        context = await self.backend.get_context(page.hits[0].chat_id, anchor.id, before=0, after=0)
        self.assertEqual(context.message.message_id, anchor.id)
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.messages.GetHistoryRequest)
        self.assertEqual(request.peer, types.InputPeerChannel(77, 123))

    async def test_follow_up_disambiguates_user_and_channel_with_the_same_bare_id(self):
        contact = types.User(id=77, access_hash=321, first_name="Alice")
        private_message = self.message(peer=types.PeerUser(77))
        channel_message = self.message()
        self.responses = [
            self.page([channel_message, private_message], users=[contact, self.own], terminal=True),
            SimpleNamespace(messages=[private_message]),
            SimpleNamespace(messages=[channel_message]),
        ]

        page = await self.search()
        channel, private = page.hits
        private_context = await self.backend.get_context(private.chat_id, 42, before=0, after=0)
        channel_context = await self.backend.get_context(channel.chat_id, 42, before=0, after=0)

        self.assertEqual(private_context.message.sender_id, contact.id)
        self.assertIsNone(private_context.message.url)
        self.assertEqual(channel_context.message.url, "https://t.me/c/77/42")
        requests = [call.args[0] for call in self.client.await_args_list]
        self.assertEqual(requests[1].peer, types.InputPeerUser(77, 321))
        self.assertEqual(requests[2].peer, types.InputPeerChannel(77, 123))

    async def test_minimal_entity_uses_a_cached_full_peer_and_never_its_restricted_hash(self):
        self.client.session.process_entities([self.channel])
        minimal = types.Channel(
            id=77, title="Creator tools", photo=types.ChatPhotoEmpty(), date=self.date,
            access_hash=9999, min=True,
        )
        self.responses = [self.page([self.message()], chats=[minimal])]
        page = await self.search()
        self.assertEqual(page.next_offset.peer.access_hash, 123)
        self.assertEqual(page.hits[0].chat_title, "Creator tools")

        self.client.session = MemorySession()
        self.client.get_input_entity.side_effect = self.client.session.get_input_entity
        self.responses = [self.page([self.message()], chats=[minimal])]
        with self.assertRaises(TelegramSearchError) as caught:
            await self.search()
        self.assertEqual(caught.exception.code, "chat_unavailable")

    async def test_private_and_saved_authors_use_dialog_peers_not_forward_origins(self):
        contact = types.User(id=78, access_hash=321, first_name="Alice")
        forwarded = types.MessageFwdHeader(date=self.date, from_id=types.PeerChannel(12345))
        self.responses = [self.page([
            self.message(peer=types.PeerUser(78), out=False),
            self.message(43, peer=types.PeerUser(78), out=True),
            self.message(44, peer=types.PeerUser(999), out=True, fwd_from=forwarded),
        ], chats=[], users=[contact, self.own], terminal=True)]
        page = await self.search()
        self.assertEqual([hit.sender_id for hit in page.hits], [78, 999, 999])
        self.assertEqual([hit.chat_id for hit in page.hits], [78, 78, 999])
        self.assertTrue(all(hit.url is None for hit in page.hits))
        self.client.get_me.assert_not_awaited()

    async def test_outgoing_private_message_fetches_self_when_missing_from_entities(self):
        contact = types.User(id=78, access_hash=321, first_name="Alice")
        self.responses = [self.page(
            [self.message(peer=types.PeerUser(78), out=True)], users=[contact], terminal=True,
        )]
        page = await self.search()
        self.assertEqual(page.hits[0].sender_id, 999)
        self.client.get_me.assert_awaited_once_with(input_peer=True)

    async def test_telegram_errors_keep_rate_limit_details_and_timeout(self):
        for failure, code in ((errors.FloodWaitError(request=None, capture=15), "rate_limited"),
                              (OSError("connection failed"), "telegram_error")):
            with self.subTest(code=code):
                self.responses = [failure]
                with self.assertRaises(TelegramSearchError) as caught:
                    await self.search()
                self.assertEqual(caught.exception.code, code)
                if code == "rate_limited":
                    self.assertEqual(caught.exception.retry_after_seconds, 15)
        self.responses = [TimeoutError()]
        with self.assertRaises(TimeoutError):
            await self.search()
