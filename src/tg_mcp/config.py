import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG = Path("config.toml")
ChatReference = int | str


class ConfigurationError(ValueError):
    """A configuration or setup problem safe to show to the caller."""


@dataclass(frozen=True)
class TelegramSettings:
    api_id: int
    api_hash: str = field(repr=False)
    session_path: Path


@dataclass(frozen=True)
class HttpSettings:
    port: int
    token: str = field(repr=False)


@dataclass(frozen=True)
class Settings(TelegramSettings):
    chats: dict[str, ChatReference]
    http: HttpSettings


def _load_config(path: Path) -> tuple[TelegramSettings, dict[str, object]]:
    try:
        path = path.resolve(strict=True)
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("Cannot read the local TOML configuration.") from None
    if data.keys() - {"telegram", "chats", "http"}:
        raise ConfigurationError("Use only [telegram], [chats] and [http] in the configuration.")

    telegram = data.get("telegram")
    if not isinstance(telegram, dict) or telegram.keys() != {"api_id", "api_hash", "session"}:
        raise ConfigurationError("Set api_id, api_hash and session in [telegram].")
    api_id = telegram["api_id"]
    api_hash = telegram["api_hash"]
    if type(api_id) is not int or not 0 < api_id < 2**31:
        raise ConfigurationError("[telegram].api_id must be a positive Telegram API ID.")
    if not isinstance(api_hash, str) or not api_hash.strip():
        raise ConfigurationError("Set [telegram].api_hash from Telegram API development tools.")

    session = telegram["session"]
    if not isinstance(session, str) or not session.strip():
        raise ConfigurationError("[telegram].session must be a relative .session path.")
    relative = Path(session)
    if relative.anchor or relative.suffix != ".session":
        raise ConfigurationError("[telegram].session must be a relative .session path.")
    try:
        session_path = (path.parent / relative).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("Cannot resolve the Telegram session path.") from None
    if not session_path.is_relative_to(path.parent) or session_path.suffix != ".session":
        raise ConfigurationError("The session must stay in the configuration directory.")
    return TelegramSettings(api_id, api_hash.strip(), session_path), data


def load_setup_settings(
    path: Path, *, include_chats: bool = False,
) -> tuple[TelegramSettings, dict[str, ChatReference] | None]:
    settings, data = _load_config(path)
    chats = _load_chats(data.get("chats", {})) if include_chats else None
    return settings, chats


def load_settings(path: Path) -> Settings:
    settings, data = _load_config(path)
    chats = _load_chats(data.get("chats", {}))
    if not chats:
        raise ConfigurationError("Configure at least one allowed chat in [chats].")
    http = _load_http_settings(data.get("http", {}))
    return Settings(settings.api_id, settings.api_hash, settings.session_path, chats, http)


def _load_chats(chats: object) -> dict[str, ChatReference]:
    if not isinstance(chats, dict):
        raise ConfigurationError("Use [chats] to configure chat aliases.")
    used_ids = set()
    for alias, chat_id in chats.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alias):
            raise ConfigurationError("Use 1–64 ASCII letters, digits, underscores or hyphens for chat aliases.")
        numeric = type(chat_id) is int and -(2**63) < chat_id < 2**63 and chat_id != 0
        named = isinstance(chat_id, str) and (
            chat_id == "me" or re.fullmatch(r"@[A-Za-z0-9_]{1,32}", chat_id)
        )
        if not numeric and not named:
            raise ConfigurationError("Use a nonzero Telegram chat ID, a user @username, or 'me' for Saved Messages.")
        key = chat_id.casefold() if isinstance(chat_id, str) else chat_id
        if key in used_ids:
            raise ConfigurationError("Configure each Telegram chat ID only once.")
        used_ids.add(key)
    return chats


def _load_http_settings(http: object) -> HttpSettings:
    if not isinstance(http, dict) or http.keys() - {"token", "port"}:
        raise ConfigurationError("Use only token and port in [http].")
    token = http.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,}", token):
        raise ConfigurationError("Set [http].token to a random URL-safe token of at least 32 characters.")
    port = http.get("port", 8765)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ConfigurationError("Set [http].port to an integer from 1024 to 65535.")
    return HttpSettings(port, token)
