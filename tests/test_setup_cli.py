import asyncio
import io
import tomllib
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, types

from tg_mcp.config import ConfigurationError, _load_chats, load_setup_settings
from tg_mcp.setup_cli import _list_chats, main


class SetupCliTests(TestCase):
    def test_chats_toml_preserves_aliases_and_can_be_pasted_into_config(self) -> None:
        telegram = '[telegram]\napi_id = 12345\napi_hash = "test"\nsession = "test.session"\n'
        client = AsyncMock(spec=TelegramClient)
        client.is_user_authorized.return_value = True
        client.disconnect = AsyncMock()

        async def dialogs():
            for chat_id, name, username, is_group in (
                (-202, "Housing\n[telegram]", "Housing", True),
                (-101, "Saved group", "Renamed", True),
                (-303, "Private group", None, True),
                (404, "Private message", "Contact", False),
            ):
                yield SimpleNamespace(
                    id=chat_id, name=name, entity=SimpleNamespace(username=username),
                    is_group=is_group, is_channel=False,
                )

        client.iter_dialogs.side_effect = dialogs
        project = Path(__file__).resolve().parents[1]
        with TemporaryDirectory(dir=project) as directory:
            config = Path(directory) / "config.toml"
            config.with_name("test.session").touch()
            config.write_text(telegram + "\n[chats]\nhousing = -101\narchive = -505\n", encoding="utf-8")
            with (
                chdir(directory),
                patch("sys.argv", ["tg-mcp-setup", "chats", "--toml"]),
                patch("tg_mcp.telegram_session.TelegramClient", return_value=client),
                redirect_stdout(io.StringIO()) as output,
            ):
                main()

            export = output.getvalue()
            expected = {"chats": {"housing": -101, "archive": -505, "housing_2": -202, "chat_303": -303}}
            self.assertEqual(tomllib.loads(export), expected)
            self.assertIn("# 'Housing\\n[telegram]'", export)
            config.write_text(telegram + "\n" + export, encoding="utf-8")
            _, configured_chats = load_setup_settings(config, include_chats=True)
            self.assertEqual(configured_chats, expected["chats"])
            client.get_me.assert_not_awaited()

    def test_chat_references_accept_private_ids_and_explicit_names(self) -> None:
        chats = {"group": -123, "person": 456, "saved": "me", "materials": "@Contact"}
        self.assertEqual(_load_chats(chats), chats)
        for value in (0, True, 1.5, 2**63, -(2**63), "", "Contact", "@wrong-name", "ME", []):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                _load_chats({"invalid": value})
        with self.assertRaises(ConfigurationError):
            _load_chats({"one": "@Contact", "two": "@contact"})

    def test_private_export_lists_saved_messages_and_preserves_named_references(self) -> None:
        client = AsyncMock(spec=TelegramClient)
        client.is_user_authorized.return_value = True
        client.get_me.return_value = types.InputPeerUser(505, 1)

        async def dialogs():
            for chat_id, title, username in (
                (-101, "Community", "Community"),
                (404, "Second account", "Contact"),
                (606, "Personal archive", None),
            ):
                yield SimpleNamespace(
                    id=chat_id, name=title, entity=SimpleNamespace(username=username),
                    is_group=chat_id < 0, is_channel=False,
                )

        client.iter_dialogs.side_effect = dialogs
        for configured, resolved, expected in (
            ({}, {}, {"community": -101, "contact": 404, "user_606": 606, "saved_messages": "me"}),
            (
                {"notes": "me", "materials": "@Contact"}, {"notes": 505, "materials": 404},
                {"notes": "me", "materials": "@Contact", "community": -101, "user_606": 606},
            ),
        ):
            with (
                self.subTest(configured=configured),
                patch("tg_mcp.setup_cli.resolve_chats", new_callable=AsyncMock, return_value=resolved),
                redirect_stdout(io.StringIO()) as output,
            ):
                asyncio.run(_list_chats(client, configured, include_private=True))
            self.assertEqual(tomllib.loads(output.getvalue())["chats"], expected)
            self.assertIn("# 'Saved Messages'", output.getvalue())
