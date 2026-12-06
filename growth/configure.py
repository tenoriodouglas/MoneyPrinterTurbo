"""Set API keys in config.toml without hand-editing TOML.

config.toml is 600 lines of commented examples, and the keys that matter sit
on three of them. Editing by hand goes wrong in small ways that produce a
parse error or, worse, a silently ignored value: a missing bracket around the
Pexels list, a smart quote pasted from a browser, the key written under the
wrong provider.

This rewrites just the lines it is told to, as text, so every comment and
unrelated setting in the file survives.
"""

from __future__ import annotations

import re
import shutil
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config.toml"
# Every key this sets lives in the [app] table.
TARGET_SECTION = "app"


class ConfigError(ValueError):
    """Raised when the config cannot be read or a value is unusable."""


def _toml_string(value: str) -> str:
    """Quote a value as a TOML basic string."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_value(value: str | bool | list[str]) -> str:
    # bool before the list check and before _toml_string: quoted, `false`
    # becomes the string "false", which every truthiness test in the engine
    # reads as ON. A flag that cannot be switched off is worse than no flag.
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_string(item) for item in value) + "]"
    return _toml_string(value)


# Config key, in the [app] table, deciding whether unattended production is on
# when there is no saved schedule state yet. Default on; see growth/bot.py.
AUTO_PRODUCE_KEY = "auto_produce"
# The same reading of a hand-typed flag the rest of the package uses, so
# "false" cannot mean one thing in one file and another somewhere else.
FALSE_WORDS = frozenset({"0", "false", "no", "off", "nao", "não"})


def as_bool(value: Any, default: bool = True) -> bool:
    """Read a config flag. TOML gives a real bool; a hand-typed "false" is a
    string, and treating that as on would act against what was written."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in FALSE_WORDS


def auto_produce_default(config_path: Path | None = None) -> bool:
    """Whether a schedule with no saved state starts enabled.

    Lives here rather than in growth/bot.py so `growth auto` can ask without
    importing the Telegram client and requests along with it.

    An unreadable config fails to ON, which is the opposite direction from the
    deletion setting and deliberately so: the cost of guessing wrong here is
    one render nobody asked for, against a video deleted that nobody can get
    back.
    """
    return as_bool((load_app_config(config_path) or {}).get(AUTO_PRODUCE_KEY))


def load_app_config(config_path: Path | None = None) -> dict[str, Any] | None:
    """Read the [app] table from disk, ignoring the process's own snapshot.

    app/config builds its config dict once at import and never re-reads it, so
    a long-lived process keeps whatever config.toml said when it started. The
    bot is exactly that: an operator who fixes config.toml would be refused by
    the same stale check forever, and the only way out would be a restart —
    a trip to the terminal, which is what the bot exists to avoid.

    None on any failure, because every consumer already reads that as "use the
    in-process snapshot". Refusing a render over a stray byte would be worse
    than the staleness this fixes.
    """
    path = config_path or CONFIG_PATH
    try:
        # utf-8-sig and the lstrip mirror app/config/config.py: a BOM the
        # engine renders from happily is a parse error to bare tomllib.
        text = path.read_text(encoding="utf-8-sig").lstrip("﻿")
        table = tomllib.loads(text).get("app", {})
    except (OSError, ValueError, AttributeError):
        # ValueError rather than TOMLDecodeError alone: a config.toml saved by
        # a latin-1 or UTF-16 editor raises UnicodeDecodeError, which is a
        # ValueError and used to escape. It escaped into the bot's delete
        # decision and into /disk, so a file in the wrong encoding silently
        # turned a successful batch into a reported failure and left /disk
        # mute. TOMLDecodeError is a ValueError too, so this still covers it.
        return None
    return table if isinstance(table, dict) else None


def clean_key(raw: str, field: str) -> str:
    """Strip what copy-paste adds to an API key.

    Browsers and chat clients hand over smart quotes, wrapping quotes and
    stray whitespace. Each of those is accepted by TOML and then rejected by
    the provider, which reports it as an invalid key rather than a typo.
    """
    value = raw.strip().strip("“”‘’\"'").strip()
    if not value:
        raise ConfigError(f"{field}: the key is empty")
    if any(char.isspace() for char in value):
        raise ConfigError(f"{field}: the key contains whitespace; check the paste")
    if _looks_like_a_placeholder(value):
        raise ConfigError(
            f"{field}: {value!r} looks like the example from an instruction, "
            "not a key. Paste the real one."
        )
    return value


# Words that only ever appear in a placeholder. Accepting one writes a value
# the provider rejects later with an unrelated-looking 401, several commands
# away from the paste that caused it.
_PLACEHOLDER_WORDS = (
    "sua_chave",
    "suachave",
    "your_key",
    "yourkey",
    "your-api-key",
    "api_key_here",
    "chave_aqui",
    "cole_",
    "paste_",
    "replace_",
    "xxxx",
    "...",
    "example",
    "placeholder",
    "changeme",
)


def _looks_like_a_placeholder(value: str) -> bool:
    """Whether this is example text rather than a credential."""
    lowered = value.lower()
    if lowered.startswith("<") and lowered.endswith(">"):
        return True
    return any(word in lowered for word in _PLACEHOLDER_WORDS)


def set_app_values(text: str, updates: dict[str, str | bool | list[str]]) -> str:
    """Rewrite the given keys inside [app], leaving the rest of the file alone."""
    if not updates:
        return text

    lines = text.splitlines()
    section = ""
    written: set[str] = set()
    out: list[str] = []
    app_end = -1

    for line in lines:
        header = re.match(r"^[ \t]*\[([^\]]+)\][ \t]*$", line)
        if header:
            # Remember where [app] ended so missing keys can be appended there.
            if section == TARGET_SECTION and app_end == -1:
                app_end = len(out)
            section = header.group(1).strip()
            out.append(line)
            continue

        if section == TARGET_SECTION:
            assignment = re.match(r"^[ \t]*([A-Za-z0-9_]+)[ \t]*=", line)
            if assignment:
                key = assignment.group(1)
                if key in updates:
                    if key in written:
                        # A duplicate would shadow the value we just wrote.
                        continue
                    out.append(f"{key} = {_toml_value(updates[key])}")
                    written.add(key)
                    continue
        out.append(line)

    if section == TARGET_SECTION and app_end == -1:
        app_end = len(out)

    missing = [key for key in updates if key not in written]
    if missing:
        insert_at = app_end if app_end != -1 else len(out)
        block = [f"{key} = {_toml_value(updates[key])}" for key in missing]
        out[insert_at:insert_at] = block

    return "\n".join(out) + "\n"


def mask(value: str) -> str:
    """Show enough of a key to recognise it, never enough to use it."""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * 8}{value[-4:]}"


def apply_updates(
    updates: dict[str, str | bool | list[str]], config_path: Path | None = None
) -> Path:
    """Back up config.toml, rewrite the given keys, and verify it still parses."""
    path = config_path or CONFIG_PATH
    if not path.is_file():
        raise ConfigError(
            f"{path} does not exist; run deploy/bootstrap-ubuntu.sh or "
            "cp config.example.toml config.toml"
        )
    original = path.read_text(encoding="utf-8")
    updated = set_app_values(original, updates)

    try:
        tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"the result would not be valid TOML: {exc}") from exc

    backup = path.with_suffix(f".toml.bak.{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    path.write_text(updated, encoding="utf-8")
    # The file now holds credentials; keep it to the owner.
    path.chmod(0o600)
    return backup


def build_updates(
    pexels: str | None = None,
    pixabay: str | None = None,
    provider: str | None = None,
    provider_key: str | None = None,
    provider_model: str | None = None,
    niche: str | None = None,
    image_key: str | None = None,
    telegram_token: str | None = None,
    telegram_users: list[str] | None = None,
    publish_key: str | None = None,
    publish_user: str | None = None,
    publish_platforms: list[str] | None = None,
) -> dict[str, str | bool | list[str]]:
    """Validate the requested changes and map them to config keys."""
    updates: dict[str, str | bool | list[str]] = {}

    if pexels:
        updates["pexels_api_keys"] = [clean_key(pexels, "pexels")]
    if pixabay:
        updates["pixabay_api_keys"] = [clean_key(pixabay, "pixabay")]

    if (provider_key or provider_model) and not provider:
        raise ConfigError(
            "--llm-key and --llm-model need --llm to say which provider they belong to"
        )

    if provider:
        from app.models.llm_provider import LLM_PROVIDERS

        name = provider.strip().lower()
        if name not in LLM_PROVIDERS:
            known = ", ".join(sorted(LLM_PROVIDERS))
            raise ConfigError(f"unknown llm provider {provider!r}; known: {known}")
        updates["llm_provider"] = name
        if provider_key:
            updates[f"{name}_api_key"] = clean_key(provider_key, name)
        if provider_model:
            # Registry defaults can point at a model the account cannot call,
            # so an explicit name has to be settable without editing the file.
            updates[f"{name}_model_name"] = clean_key(provider_model, f"{name} model")

    if telegram_token:
        updates["telegram_bot_token"] = clean_key(telegram_token, "telegram token")
    if telegram_users:
        ids: list[str] = []
        for value in telegram_users:
            cleaned = str(value).strip()
            try:
                # Stored as strings so the TOML writer stays one code path;
                # the bot parses them back to ints.
                ids.append(str(int(cleaned)))
            except ValueError as exc:
                raise ConfigError(
                    f"telegram user id must be a number, got {cleaned!r}"
                ) from exc
        updates["telegram_allowed_users"] = ids

    if image_key and not niche:
        raise ConfigError("--image-key needs --niche to say which style it serves")

    if niche:
        # The engine reads image settings from global config rather than from
        # the task, so a pack that wants generated visuals has to publish its
        # style here before a batch runs.
        from growth.niche import load_niche

        pack = load_niche(niche.strip())
        if not pack.images.configured:
            raise ConfigError(
                f"niche {pack.id!r} does not declare [images]; only packs that "
                "generate their visuals need this"
            )
        updates["openai_image_base_url"] = pack.images.base_url
        updates["openai_image_model"] = pack.images.model
        if pack.images.size:
            updates["openai_image_size"] = pack.images.size
        if pack.images.prompt_template:
            updates["openai_image_prompt_template"] = pack.images.prompt_template
        if image_key:
            updates["openai_image_api_keys"] = [clean_key(image_key, "image")]

    # Publishing. The engine already cross-posts a finished render when these
    # are set (app/services/task.py), so this is the last human step in the
    # whole pipeline -- and it is one, because an api key tied to the owner's
    # own TikTok, Instagram and YouTube accounts is authorisation, not
    # configuration. Nothing else can grant it on his behalf.
    if publish_user and not publish_key:
        raise ConfigError("--publish-user needs --publish-key")
    if publish_platforms and not publish_key:
        raise ConfigError("--publish-platforms needs --publish-key")
    if publish_key and not publish_user:
        # Required, not optional. UploadPostService.is_configured() tests
        # api_key AND username AND enabled, so a key with no profile name
        # posts nothing and says only "not configured" in a log -- while
        # everything the owner can see reports that publishing is on. The
        # profile is created on upload-post.com and its name cannot be
        # guessed, so it has to be asked for.
        raise ConfigError(
            "--publish-key needs --publish-user: the profile name you created "
            "at app.upload-post.com/manage-users. Without it the engine "
            "silently posts nothing."
        )
    if publish_key:
        updates["upload_post_api_key"] = clean_key(publish_key, "upload-post")
        # Both flags together, because either alone does nothing: the engine
        # checks is_configured() AND auto_upload before it posts anything.
        updates["upload_post_enabled"] = True
        updates["upload_post_auto_upload"] = True
        if publish_user:
            updates["upload_post_username"] = publish_user.strip()
        if publish_platforms:
            known = {"tiktok", "instagram", "youtube", "facebook", "linkedin", "threads", "x"}
            wanted = [p.strip().lower() for p in publish_platforms if p.strip()]
            unknown = sorted(set(wanted) - known)
            if unknown:
                raise ConfigError(
                    f"unknown platform(s): {', '.join(unknown)}; "
                    f"known: {', '.join(sorted(known))}"
                )
            updates["upload_post_platforms"] = wanted

    if not updates:
        raise ConfigError(
            "nothing to set; pass --pexels, --llm, --llm-key, --llm-model, "
            "--niche, --telegram-token or --publish-key"
        )
    return updates
