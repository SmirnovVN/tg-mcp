import argparse
import asyncio
import re
import sqlite3
import sys
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient, errors, types

from .config import ChatReference, DEFAULT_CONFIG, ConfigurationError, TelegramSettings, load_setup_settings
from .telegram_session import open_session, resolve_chats


async def _login(client: TelegramClient) -> None:
    if await client.is_user_authorized():
        print("The Telegram session is already authorized.")
        return
    if not sys.stdin.isatty():
        raise ConfigurationError("Run login in an interactive terminal.")
    phone = input("Telegram phone number with country code: ").strip()
    if not phone.startswith("+") or not phone[1:].isdigit():
        raise ConfigurationError("Enter a phone number in international format, such as +1234567890.")
    await client.send_code_request(phone)
    code = getpass("Telegram login code: ").strip()
    try:
        await client.sign_in(phone=phone, code=code)
    except errors.SessionPasswordNeededError:
        await client.sign_in(password=getpass("Telegram two-step verification password: "))
    print("Telegram session saved.")


async def _list_chats(
    client: TelegramClient, configured_chats: dict[str, ChatReference] | None = None,
    *, include_private: bool = False,
) -> None:
    if not await client.is_user_authorized():
        raise ConfigurationError("Run tg-mcp-setup login first.")
    remaining = {
        dialog.id: (dialog.name, getattr(dialog.entity, "username", None))
        async for dialog in client.iter_dialogs()
        if (dialog.id < 0 and (dialog.is_group or dialog.is_channel))
        or (include_private and dialog.id > 0)
    }
    self_id = None
    if include_private:
        own_peer = await client.get_me(input_peer=True)
        if not isinstance(own_peer, types.InputPeerUser):
            raise ConfigurationError("Cannot identify the current Telegram account.")
        self_id = own_peer.user_id
        remaining[self_id] = ("Saved Messages", None)
    if configured_chats is None:
        print("Chat ID\tTitle")
        for chat_id, (title, _) in remaining.items():
            reference = "me" if chat_id == self_id else chat_id
            print(f"{reference}\t{title!r}")
        return

    resolved = await resolve_chats(client, configured_chats)
    lines = ["[chats]"]
    used_aliases = set(configured_chats)
    for alias, reference in configured_chats.items():
        dialog = remaining.pop(resolved[alias], None)
        comment = f"  # {dialog[0]!r}" if dialog is not None else ""
        value = repr(reference) if isinstance(reference, str) else str(reference)
        lines.append(f"{alias} = {value}{comment}")

    for chat_id, (title, username) in remaining.items():
        base = f"chat_{-chat_id}" if chat_id < 0 else f"user_{chat_id}"
        value = str(chat_id)
        if chat_id == self_id:
            base, value = "saved_messages", "'me'"
        elif username and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
            base = username.lower()
        alias = base
        suffix = 2
        while alias in used_aliases:
            alias = f"{base}_{suffix}"
            suffix += 1
        used_aliases.add(alias)
        lines.append(f"{alias} = {value}  # {title!r}")
    print("\n".join(lines))


async def _run(
    settings: TelegramSettings, command: str, configured_chats: dict[str, ChatReference] | None = None,
    *, include_private: bool = False,
) -> None:
    async with open_session(settings, create=command == "login") as client:
        if command == "login":
            await _login(client)
        else:
            await _list_chats(client, configured_chats, include_private=include_private)


def main() -> None:
    parser = argparse.ArgumentParser(description="Authorize a local Telegram session and choose chat IDs.")
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG,
        help="Path to the local TOML configuration (default: %(default)s in the working directory).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="Authorize the session interactively.").set_defaults(toml=False, include_private=False)
    chats = commands.add_parser("chats", help="List your groups and channels in this terminal.")
    chats.add_argument("--toml", action="store_true", help="Print a [chats] section ready to paste into the config.")
    chats.add_argument("--include-private", action="store_true", help="Include personal chats and Saved Messages.")
    args = parser.parse_args()
    try:
        settings, configured_chats = load_setup_settings(args.config, include_chats=args.toml)
        asyncio.run(_run(settings, args.command, configured_chats, include_private=args.include_private))
    except ConfigurationError as exc:
        parser.exit(1, f"tg-mcp-setup: {exc}\n")
    except errors.FloodWaitError as exc:
        parser.exit(1, f"tg-mcp-setup: Telegram asks you to wait {exc.seconds} seconds.\n")
    except errors.PhoneCodeInvalidError:
        parser.exit(1, "tg-mcp-setup: Incorrect login code. Run login again.\n")
    except errors.PasswordHashInvalidError:
        parser.exit(1, "tg-mcp-setup: Incorrect two-step verification password.\n")
    except sqlite3.Error:
        parser.exit(1, "tg-mcp-setup: Cannot read or write the Telegram session database.\n")
    except (errors.RPCError, OSError, ValueError):
        parser.exit(1, "tg-mcp-setup: Telegram setup failed. Check configuration and connection.\n")
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, "\ntg-mcp-setup: Cancelled.\n")


if __name__ == "__main__":
    main()
