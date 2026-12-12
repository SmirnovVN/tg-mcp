import asyncio
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from mcp import Client
from telethon import types

from tg_mcp.global_search import GlobalSearch
from tg_mcp.server import create_server
from tg_mcp.telegram_search import (
    GlobalSearchHit, GlobalSearchOffset, GlobalSearchPage, MessageContext, ReplyPage,
    RichMessage, RichSearchPage, SearchHit, SearchPage, StoryAnchor, TelegramSearch, TelegramSearchError,
)


DATE = datetime(2026, 11, 10, tzinfo=UTC)
KNOWN_CHAT = -1001234567890
OTHER_CHAT = -1009876543210


def global_hit(
    chat_id: int = KNOWN_CHAT, message_id: int = 42, *, text: str | None = "UGC story",
    caption: str | None = None,
) -> GlobalSearchHit:
    return GlobalSearchHit(
        message_id=message_id, date=DATE, sender_id=123, text=text, caption=caption,
        message_type="text" if text is not None else "photo",
        text_status="text" if text is not None else "caption" if caption is not None else "absent",
        url=None, chat_id=chat_id, chat_title="Creator stories", chat_username="creators",
    )


def rich_message(message_id: int = 42) -> RichMessage:
    return RichMessage(message_id, DATE, 123, "UGC story", None, "text", "text", None)


class GlobalSearchTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.backend = AsyncMock(spec=TelegramSearch)
        self.search = GlobalSearch(self.backend, asyncio.Semaphore(4), {"community": KNOWN_CHAT})
        self.offset = GlobalSearchOffset(123, types.InputPeerChannel(1234567890, 7), 42)

    async def start(self, **kwargs):
        arguments = dict(query="UGC", since=None, until=DATE, limit=20)
        arguments.update(kwargs)
        return await self.search.search(**arguments)

    async def test_alias_mapping_and_media_previews_preserve_source_identity(self) -> None:
        self.backend.search_global.return_value = GlobalSearchPage([
            global_hit(text=None, caption="UGC photo caption"),
            global_hit(OTHER_CHAT, text=None),
        ], None)

        result = await self.start(max_text_chars=3)

        known, other = result.hits
        self.assertEqual((known.chat_id, known.chat_alias), (KNOWN_CHAT, "community"))
        self.assertEqual((known.chat_title, known.chat_username), ("Creator stories", "creators"))
        self.assertEqual((known.text, known.caption, known.text_status), (None, "UGC", "caption"))
        self.assertTrue(known.content_truncated)
        self.assertEqual((other.chat_id, other.chat_alias), (OTHER_CHAT, None))
        self.assertEqual((other.message_type, other.text_status), ("photo", "absent"))
        self.assertFalse(other.content_truncated)
        self.assertEqual(known.message_id, other.message_id)
        self.assertIsNone(result.next_cursor)

    async def test_zero_preview_keeps_metadata_and_marks_omitted_content(self) -> None:
        self.backend.search_global.return_value = GlobalSearchPage([global_hit()], None)

        result = await self.start(max_text_chars=0)

        self.assertIsNone(result.hits[0].text)
        self.assertIsNone(result.hits[0].caption)
        self.assertTrue(result.hits[0].content_truncated)
        self.assertEqual(result.hits[0].text_status, "text")

    async def test_empty_page_continues_and_concurrent_cursor_replay_reads_once(self) -> None:
        self.backend.search_global.side_effect = [
            GlobalSearchPage([], self.offset, True),
            GlobalSearchPage([global_hit(OTHER_CHAT, 41)], None),
        ]

        first = await self.start(limit=2)
        self.assertEqual(first.hits, [])
        self.assertIsNotNone(first.next_cursor)
        second, replay = await asyncio.gather(
            self.search.resume(first.next_cursor), self.search.resume(first.next_cursor),
        )

        self.assertEqual(second, replay)
        self.assertEqual([hit.message_id for hit in second.hits], [41])
        self.assertIsNone(second.next_cursor)
        self.assertTrue(second.inexact)
        self.assertEqual(self.backend.search_global.await_count, 2)
        self.assertEqual(self.backend.search_global.await_args.kwargs["offset"], self.offset)
        self.assertEqual(self.backend.search_global.await_args.kwargs["until"], DATE)
        self.assertEqual(self.backend.search_global.await_args.kwargs["limit"], 2)

    async def test_temporary_failure_retries_same_native_position(self) -> None:
        self.backend.search_global.side_effect = [
            GlobalSearchPage([global_hit()], self.offset),
            TelegramSearchError("Wait.", code="rate_limited", retry_after_seconds=12),
            GlobalSearchPage([global_hit(message_id=41)], None),
        ]
        first = await self.start()

        with self.assertRaises(TelegramSearchError) as raised:
            await self.search.resume(first.next_cursor)

        self.assertEqual(raised.exception.retry_cursor, first.next_cursor)
        recovered = await self.search.resume(raised.exception.retry_cursor)
        self.assertEqual([hit.message_id for hit in recovered.hits], [41])
        self.assertEqual(await self.search.resume(first.next_cursor), recovered)
        calls = self.backend.search_global.await_args_list
        self.assertEqual([call.kwargs["offset"] for call in calls], [None, self.offset, self.offset])
        self.assertEqual({call.kwargs["until"] for call in calls}, {DATE})


class GlobalSearchProtocolTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.backend = AsyncMock(spec=TelegramSearch)
        self.server = create_server({"community": KNOWN_CHAT}, self.backend)

    async def call(self, client: Client, tool: str, arguments: dict) -> dict:
        result = await client.call_tool(tool, arguments)
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def test_global_search_defaults_and_cursor_only_continuation(self) -> None:
        offset = GlobalSearchOffset(123, types.InputPeerChannel(1234567890, 7), 42)
        self.backend.search_global.side_effect = [
            GlobalSearchPage([global_hit(text="X" * 500)], offset),
            GlobalSearchPage([], None),
        ]
        async with Client(self.server) as client:
            page = await self.call(client, "search_messages_global", {
                "query": " UGC ", "since": "2026-11-01T00:00:00+03:00",
                "until": "2026-11-11T00:00:00+03:00",
            })
            self.assertEqual(page["hits"][0]["chat_alias"], "community")
            self.assertEqual(len(page["hits"][0]["text"]), 400)
            self.assertTrue(page["hits"][0]["content_truncated"])
            await self.call(client, "search_messages_global", {"cursor": page["next_cursor"]})

        first, second = self.backend.search_global.await_args_list
        self.assertEqual(first.kwargs["query"], "UGC")
        self.assertEqual(first.kwargs["limit"], 20)
        self.assertEqual(first.kwargs["since"], datetime(2026, 10, 31, 21, tzinfo=UTC))
        self.assertEqual(first.kwargs["until"], datetime(2026, 11, 10, 21, tzinfo=UTC))
        self.assertEqual(second.kwargs["offset"], offset)
        self.assertEqual(second.kwargs["until"], first.kwargs["until"])

    async def test_global_validation_and_expired_cursor_are_structured(self) -> None:
        async with Client(self.server) as client:
            for arguments in (
                {}, {"query": " "}, {"query": "X" * 513},
                {"query": "UGC", "limit": 0}, {"query": "UGC", "limit": True},
                {"query": "UGC", "max_text_chars": -1},
                {"query": "UGC", "since": "2026-11-01T00:00:00"},
                {"query": "UGC", "since": "2026-11-02T00:00:00Z", "until": "2026-11-01T00:00:00Z"},
                {"cursor": "a" * 32, "query": "UGC"},
            ):
                with self.subTest(arguments=arguments):
                    result = await client.call_tool("search_messages_global", arguments)
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.structured_content["code"], "invalid_arguments")
            expired = await client.call_tool("search_messages_global", {"cursor": "a" * 32})
        self.assertTrue(expired.is_error)
        self.assertEqual(expired.structured_content["code"], "cursor_expired")
        self.backend.search_global.assert_not_awaited()

    async def test_initial_global_failure_has_cross_client_retry_and_json_fallback(self) -> None:
        self.backend.search_global.side_effect = [
            TelegramSearchError("Wait.", code="rate_limited", retry_after_seconds=9),
            GlobalSearchPage([global_hit(OTHER_CHAT)], None),
        ]
        async with Client(self.server, mode="legacy") as first, Client(self.server) as other:
            failure = await first.call_tool("search_messages_global", {"query": "UGC"})
            self.assertTrue(failure.is_error)
            details = failure.structured_content
            self.assertEqual((details["code"], details["retry_after_seconds"]), ("rate_limited", 9))
            self.assertIn('"rate_limited"', failure.content[0].text)
            self.assertIsNotNone(details["retry_cursor"])
            recovered = await self.call(other, "search_messages_global", {"cursor": details["retry_cursor"]})
        self.assertEqual(recovered["hits"][0]["chat_id"], OTHER_CHAT)
        self.assertIsNone(recovered["hits"][0]["chat_alias"])
        initial, repeated = self.backend.search_global.await_args_list
        self.assertEqual(initial.kwargs, repeated.kwargs)

    async def test_numeric_external_chat_can_be_searched_and_opened_without_registration(self) -> None:
        anchor = rich_message()
        self.backend.get_context.return_value = MessageContext(
            SearchHit(42, DATE, 123, "UGC story", None), [], [], None,
        )
        self.backend.get_story_anchor.return_value = StoryAnchor(anchor, None, "none", True)
        self.backend.get_story_replies.return_value = ReplyPage([], None, False, "complete")
        self.backend.search.return_value = SearchPage([], None)
        self.backend.get_search_start.return_value = 0
        self.backend.search_rich.return_value = RichSearchPage([anchor], None)

        async with Client(self.server) as client:
            search = await self.call(client, "search_messages", {"chat": OTHER_CHAT, "query": "UGC"})
            await self.call(client, "get_message_context", {"chat": search["chat"], "message_id": 42})
            story = await self.call(client, "get_message_story", {"chat": search["chat"], "message_id": 42})
            multi = await self.call(client, "search_messages_multi", {"chats": [story["chat"]], "queries": ["UGC"]})
            hit = multi["hits"][0]
            await self.call(client, "get_message_context", {"chat": hit["chat"], "message_id": hit["message_id"]})
            aliases = await self.call(client, "list_search_chats", {})

        self.assertEqual((story["chat"], search["chat"]), (OTHER_CHAT, OTHER_CHAT))
        self.assertEqual(hit["chat"], OTHER_CHAT)
        self.assertEqual(aliases["result"], ["community"])
        self.backend.get_context.assert_awaited_with(OTHER_CHAT, 42, before=5, after=5)
        self.assertEqual(self.backend.get_context.await_count, 2)
        self.backend.get_story_anchor.assert_awaited_once_with(OTHER_CHAT, 42)
        self.assertEqual(self.backend.search.await_args.args, (OTHER_CHAT,))
        self.assertEqual(self.backend.search_rich.await_args.args, (OTHER_CHAT,))

    async def test_known_numeric_chat_uses_existing_alias_and_multi_deduplicates_it(self) -> None:
        self.backend.search.return_value = SearchPage([], None)
        self.backend.get_search_start.return_value = 0
        self.backend.search_rich.return_value = RichSearchPage([rich_message()], None)

        async with Client(self.server) as client:
            search = await self.call(client, "search_messages", {"chat": str(KNOWN_CHAT), "query": "UGC"})
            multi = await self.call(client, "search_messages_multi", {
                "chats": ["community", KNOWN_CHAT, str(KNOWN_CHAT)], "queries": ["UGC"],
            })

        self.assertEqual(search["chat"], "community")
        self.assertEqual(multi["hits"][0]["chat"], "community")
        self.backend.search_rich.assert_awaited_once()

    async def test_multi_merges_alias_and_numeric_chat_at_same_timestamp_without_collapsing_ids(self) -> None:
        self.backend.get_search_start.return_value = 0
        self.backend.search_rich.return_value = RichSearchPage([rich_message()], None)
        self.backend.get_context.return_value = MessageContext(
            SearchHit(42, DATE, 123, "UGC story", None), [], [], None,
        )

        async with Client(self.server) as client:
            multi = await self.call(client, "search_messages_multi", {
                "chats": ["community", OTHER_CHAT], "queries": ["UGC"], "limit": 2,
            })
            for hit in multi["hits"]:
                await self.call(client, "get_message_context", {
                    "chat": hit["chat"], "message_id": hit["message_id"],
                })

        self.assertEqual(
            {(type(hit["chat"]), hit["chat"], hit["message_id"]) for hit in multi["hits"]},
            {(str, "community", 42), (int, OTHER_CHAT, 42)},
        )
        self.assertEqual(len(multi["hits"]), 2)
        self.assertIsNone(multi["next_cursor"])
        self.assertEqual(
            {call.args[0] for call in self.backend.get_context.await_args_list},
            {KNOWN_CHAT, OTHER_CHAT},
        )

    async def test_numeric_looking_alias_and_raw_id_round_trip_to_distinct_chats(self) -> None:
        self.backend.search.return_value = SearchPage([], None)
        self.backend.get_context.return_value = MessageContext(
            SearchHit(42, DATE, 123, "UGC story", None), [], [], None,
        )
        server = create_server({"123": KNOWN_CHAT}, self.backend)

        async with Client(server) as client:
            raw = await self.call(client, "search_messages", {"chat": 123, "query": "UGC"})
            await self.call(client, "get_message_context", {"chat": raw["chat"], "message_id": 42})
            alias = await self.call(client, "search_messages", {"chat": "123", "query": "UGC"})
            await self.call(client, "get_message_context", {"chat": alias["chat"], "message_id": 42})

        self.assertEqual((raw["chat"], alias["chat"]), (123, "123"))
        self.assertIsInstance(raw["chat"], int)
        self.assertEqual([call.args[0] for call in self.backend.search.await_args_list], [123, KNOWN_CHAT])
        self.assertEqual([call.args[0] for call in self.backend.get_context.await_args_list], [123, KNOWN_CHAT])

    async def test_invalid_chat_ids_do_not_reach_backend(self) -> None:
        async with Client(self.server) as client:
            for chat in (
                0, True, 2**63, -(2**63) - 1,
                "0", "-0", str(2**63), str(-(2**63) - 1), "not_configured",
            ):
                with self.subTest(chat=chat):
                    result = await client.call_tool("get_message_context", {"chat": chat, "message_id": 42})
                    self.assertTrue(result.is_error)
        self.backend.get_context.assert_not_awaited()
