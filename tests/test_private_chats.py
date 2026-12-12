from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from mcp import Client
from telethon import functions, types

from tg_mcp.server import create_server
from tg_mcp.telegram_search import TelegramSearch, TelegramSearchError


class PrivateChatTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.own = types.InputPeerUser(12345, 1)
        self.contact = types.InputPeerUser(67890, 2)
        self.client = AsyncMock()
        self.client.get_me.return_value = self.own
        self.client.get_input_entity.return_value = self.contact
        self.backend = TelegramSearch(self.client)

    def message(self, message_id: int, *, peer=None, out=False, parent=None, **kwargs):
        return types.Message(
            id=message_id, peer_id=types.PeerUser(peer or self.contact.user_id),
            date=datetime(2026, 12, 1, tzinfo=UTC), message="saved material", out=out,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=parent) if parent else None, **kwargs,
        )

    async def test_private_search_identifies_both_authors_and_filters_foreign_rows(self) -> None:
        incoming, outgoing = self.message(90), self.message(80, out=True)
        foreign = self.message(100, peer=999, from_id=types.PeerUser(self.contact.user_id))
        self.client.return_value = SimpleNamespace(messages=[foreign, incoming, outgoing])
        for author, expected in ((None, [67890, 12345]), (67890, [67890]), (12345, [12345])):
            with self.subTest(author=author):
                self.client.get_input_entity.side_effect = (
                    [self.contact, self.contact if author == 67890 else self.own] if author else None
                )
                page = await self.backend.search_rich(
                    self.contact.user_id, query="material", author=author, since=None, until=None,
                    limit=10, offset_id=0,
                )
                self.assertEqual([hit.sender_id for hit in page.hits], expected)
                self.assertTrue(all(hit.url is None for hit in page.hits))

    async def test_private_context_and_replies_remain_in_the_configured_dialog(self) -> None:
        anchor, parent = self.message(90), self.message(70, out=True)
        anchor.reply_to = types.MessageReplyHeader(reply_to_msg_id=70)
        foreign = self.message(100, peer=999, parent=90, from_id=types.PeerUser(self.contact.user_id))
        self.client.return_value = SimpleNamespace(messages=[foreign, anchor, parent])
        context = await self.backend.get_context(self.contact.user_id, 90, before=1, after=1)
        self.assertEqual(context.message.sender_id, 67890)
        self.assertEqual(context.replied_to.sender_id, 12345)
        self.assertEqual(context.after, [])
        self.client.return_value = SimpleNamespace(messages=[foreign, self.message(95, out=True, parent=90), anchor])
        replies = await self.backend.get_story_replies(self.contact.user_id, 90, limit=3, offset_id=None)
        self.assertEqual([hit.message_id for hit in replies.hits], [95])
        self.assertEqual(replies.hits[0].sender_id, 12345)
        self.assertEqual(replies.status, "complete")
        self.assertTrue(replies.use_history)
        self.assertTrue(all(isinstance(call.args[0], functions.messages.GetHistoryRequest)
                            for call in self.client.await_args_list))

    async def test_saved_messages_ignores_forward_origin_and_verifies_self_id(self) -> None:
        self.client.get_input_entity.return_value = types.InputPeerSelf()
        saved = self.message(
            90, peer=self.own.user_id, out=True,
            fwd_from=types.MessageFwdHeader(date=datetime(2026, 11, 1, tzinfo=UTC),
                                          from_id=types.PeerChannel(777)),
        )
        self.client.return_value = SimpleNamespace(messages=[saved])
        anchor = await self.backend.get_story_anchor(self.own.user_id, 90)
        self.assertEqual(anchor.message.sender_id, self.own.user_id)
        self.assertTrue(anchor.is_user_author)
        self.assertTrue(anchor.use_history)
        self.client.get_me.assert_awaited_once_with(input_peer=True)
        with self.assertRaises(TelegramSearchError):
            await self.backend.get_story_anchor(999, 90)

    async def test_foreign_private_anchor_is_unavailable(self) -> None:
        self.client.return_value = SimpleNamespace(messages=[self.message(90, peer=999)])
        with self.assertRaises(TelegramSearchError):
            await self.backend.get_story_anchor(self.contact.user_id, 90)

    async def test_private_story_follow_up_works_through_mcp(self) -> None:
        anchor, later = self.message(90), self.message(100)

        async def rpc(request):
            if isinstance(request, functions.messages.SearchRequest) or request.offset_date:
                rows = [later]
            elif request.offset_id == 90:
                rows = [anchor]
            else:
                rows = [later, anchor]
            return SimpleNamespace(messages=rows)

        self.client.side_effect = rpc
        server = create_server({"materials": self.contact.user_id}, self.backend)
        async with Client(server) as client:
            response = await client.call_tool("get_message_story", {
                "chat": "materials", "message_id": 90, "replies_limit": 3,
                "follow_up": {"queries": ["material"]},
            })
        self.assertFalse(response.is_error, response.content)
        story = response.structured_content
        self.assertEqual(story["message"]["sender_id"], self.contact.user_id)
        self.assertEqual(story["replies"]["status"], "complete")
        self.assertEqual(story["replies"]["scan_mode"], "chat_history")
        self.assertEqual(story["follow_up"]["relationship"], "same_author_and_query")
        self.assertEqual(story["follow_up"]["result"]["hits"][0]["message_id"], 100)
