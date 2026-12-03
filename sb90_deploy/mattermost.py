"""Mattermost bot and slash-command setup helpers for app wizards.

Given Mattermost admin credentials (personal access token, username/password, or
browser MMAUTHTOKEN cookie), creates or re-enables the app's bot account, issues
a bot access token, and optionally adds the bot to a team and channel.
"""

from __future__ import annotations

import json
import mimetypes
import secrets
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from . import prompts
from .console import paint, say


class MattermostError(Exception):
    """A Mattermost API call failed; the message says which and why."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


# (method, url, headers, body) -> (status, parsed JSON or None, response headers)
Transport = Callable[
    [str, str, dict[str, str], bytes | None], tuple[int, Any, dict[str, str]]
]


def urllib_transport(verify: bool = True) -> Transport:
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE

    def send(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, Any, dict[str, str]]:
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, context=context, timeout=15) as resp:
                raw = resp.read()
                status, resp_headers = resp.status, dict(resp.headers)
        except urllib.error.HTTPError as error:
            raw, status, resp_headers = error.read(), error.code, dict(error.headers)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        return status, data, {k.lower(): v for k, v in resp_headers.items()}

    return send


def token_from_cookie(cookie: str) -> str:
    """The session token in a pasted Cookie header (or a bare MMAUTHTOKEN value).

    Mattermost accepts a session token as a bearer token, so no CSRF dance.
    """
    cookie = cookie.strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie[len("cookie:") :]
    if "=" not in cookie:
        return cookie.strip()
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "MMAUTHTOKEN":
            return value.strip()
    raise MattermostError("The cookie has no MMAUTHTOKEN.")


def team_and_channel_from_url(channel_url: str) -> tuple[str, str]:
    """'https://mm.example.com/my-team/channels/tweets' -> ('my-team', 'tweets')."""
    parts = [p for p in urlsplit(channel_url.strip()).path.split("/") if p]
    if len(parts) >= 3 and parts[-2] == "channels":
        return parts[-3], parts[-1]
    return "", ""


def team_from_channel_url(channel_url: str) -> str:
    """'https://mm.example.com/my-team/channels/tweets' -> 'my-team'."""
    team, _ = team_and_channel_from_url(channel_url)
    return team


@dataclass
class Mattermost:
    url: str
    token: str = ""
    send: Transport = field(default_factory=urllib_transport)

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str = "",
    ) -> Any:
        headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        status, data, resp_headers = self.send(
            method, f"{self.url.rstrip('/')}/api/v4{path}", headers, body
        )
        if status >= 400:
            detail = data.get("message") if isinstance(data, dict) else ""
            raise MattermostError(
                f"{method} {path}: HTTP {status} {detail}".strip(), status=status
            )
        self._last_headers = resp_headers
        return data

    def _call(self, method: str, path: str, payload: Any = None) -> Any:
        body = json.dumps(payload).encode() if payload is not None else None
        content_type = "application/json" if payload is not None else ""
        return self._request(method, path, body=body, content_type=content_type)

    def login(self, username: str, password: str) -> None:
        self._call("POST", "/users/login", {"login_id": username, "password": password})
        token = self._last_headers.get("token", "")
        if not token:
            raise MattermostError("Mattermost logged in but returned no session token.")
        self.token = token

    def team_id(self, name: str) -> str:
        return self._call("GET", f"/teams/name/{quote(name)}")["id"]

    def channel_id(self, team_id: str, name: str) -> str:
        return self._call(
            "GET", f"/teams/{quote(team_id)}/channels/name/{quote(name)}"
        )["id"]

    def ensure_bot(
        self, username: str, display_name: str = "", description: str = ""
    ) -> tuple[str, str]:
        """Create a bot account (or find and re-enable an existing one).

        Returns (bot_user_id, what_happened).
        """
        payload = {
            "username": username,
            "display_name": display_name or username,
            "description": description,
        }
        try:
            created = self._call("POST", "/bots", payload)
            return created["user_id"], "created"
        except MattermostError as error:
            if error.status not in (400, 409):
                raise
        user = self._call("GET", f"/users/username/{quote(username)}")
        if not user.get("is_bot"):
            raise MattermostError(
                f"User '{username}' already exists in Mattermost and is not a bot."
            )
        user_id = user["id"]
        if user.get("delete_at"):
            self._call("POST", f"/bots/{quote(user_id)}/enable")
            status = "enabled"
        else:
            status = "existing"
        bot = self._call("GET", f"/bots/{quote(user_id)}")
        wanted_display = display_name or username
        if (
            bot.get("display_name", "") != wanted_display
            or bot.get("description", "") != description
        ):
            self._call(
                "PUT",
                f"/bots/{quote(user_id)}",
                {
                    "username": username,
                    "display_name": wanted_display,
                    "description": description,
                },
            )
            if status == "existing":
                status = "updated"
        return user_id, status

    def create_token(self, user_id: str, description: str = "") -> str:
        created = self._call(
            "POST",
            f"/users/{quote(user_id)}/tokens",
            {"description": description or "bot access token"},
        )
        token = created.get("token", "") if isinstance(created, dict) else ""
        if not token:
            raise MattermostError(
                "Mattermost created the token but returned no secret."
            )
        return token

    def add_to_team(self, team_id: str, user_id: str) -> None:
        self._call(
            "POST",
            f"/teams/{quote(team_id)}/members",
            {"team_id": team_id, "user_id": user_id},
        )

    def add_to_channel(self, channel_id: str, user_id: str) -> None:
        self._call(
            "POST",
            f"/channels/{quote(channel_id)}/members",
            {"user_id": user_id},
        )

    def set_profile_image(self, user_id: str, image_path: str | Path) -> None:
        """Upload a profile picture for `user_id` via POST /users/{id}/image."""
        path = Path(image_path)
        data = path.read_bytes()
        mime, _ = mimetypes.guess_type(path.name)
        content_type = mime or "application/octet-stream"
        boundary = f"----sb90-deploy-{secrets.token_hex(12)}"
        body = (
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="image"; filename="{path.name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("ascii")
            + data
            + f"\r\n--{boundary}--\r\n".encode("ascii")
        )
        self._request(
            "POST",
            f"/users/{quote(user_id)}/image",
            body=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )

    def ensure_command(
        self,
        team_id: str,
        trigger: str,
        request_url: str,
        *,
        display_name: str = "",
        description: str = "",
        auto_complete: bool = True,
        auto_complete_hint: str = "",
        auto_complete_desc: str = "",
    ) -> tuple[str, str]:
        """Create or update a team's slash command so it POSTs to `request_url`.

        Returns (token, what_happened).
        """
        wanted = {
            "trigger": trigger,
            "url": request_url,
            "method": "P",
            "display_name": display_name or trigger,
            "description": description or trigger,
            "auto_complete": auto_complete,
            "auto_complete_hint": auto_complete_hint,
            "auto_complete_desc": auto_complete_desc,
        }
        commands = (
            self._call("GET", f"/commands?team_id={quote(team_id)}&custom_only=true")
            or []
        )
        existing = next(
            (
                c
                for c in commands
                if c.get("trigger") == trigger and not c.get("delete_at")
            ),
            None,
        )
        if existing is None:
            created = self._call("POST", "/commands", {"team_id": team_id, **wanted})
            return created["token"], "created"
        if all(existing.get(k) == v for k, v in wanted.items()):
            return existing["token"], "already up to date"
        updated = self._call(
            "PUT", f"/commands/{existing['id']}", {**existing, **wanted}
        )
        return updated.get("token") or existing["token"], "updated"


def authenticate_admin(mm_url: str, transport: Transport | None = None) -> Mattermost:
    """Prompt for Mattermost admin credentials and return an authenticated client."""
    mm = Mattermost(mm_url, send=transport or urllib_transport())
    how = prompts.select(
        "Mattermost admin credentials",
        [
            ("token", "Personal access token"),
            ("password", "Username and password"),
            ("cookie", "Browser cookie (MMAUTHTOKEN)"),
        ],
        "token",
    )
    if how == "token":
        mm.token = prompts.secret("Admin personal access token").strip()
    elif how == "password":
        mm.login(
            prompts.text("Admin username or email"),
            prompts.secret("Admin password"),
        )
    else:
        mm.token = token_from_cookie(
            prompts.secret("Cookie header or MMAUTHTOKEN value")
        )
    return mm


def configure_bot(
    w: Any,
    *,
    username: str,
    display_name: str = "",
    description: str = "",
    channel_url: str = "",
    icon_path: str | Path | None = None,
    token_key: str = "MATTERMOST_ACCESS_TOKEN",
    url_key: str = "MATTERMOST_URL",
    transport: Transport | None = None,
) -> Mattermost | None:
    """Wizard step: create/configure a Mattermost bot and save its access token.

    Returns the authenticated Mattermost client when admin credentials were used,
    so callers can reuse the session for further Mattermost setup (e.g. slash
    commands), or None when skipped/manual.
    """
    mm_url = w.values.get(url_key, "").strip()
    if not mm_url:
        w.set(token_key, "")
        return None

    manual_message = f"Mattermost bot access token ({token_key}, blank to skip)"
    if getattr(w, "defaults_only", False) or not w.confirm(
        f"Create and configure Mattermost bot @{username} now "
        "(needs admin credentials)?",
        default=not w.prev(token_key),
        key=token_key,
    ):
        w.ask_secret(token_key, manual_message)
        return None

    try:
        mm = authenticate_admin(mm_url, transport=transport)
        bot_id, what = mm.ensure_bot(
            username,
            display_name=display_name or username,
            description=description,
        )
        if icon_path and Path(icon_path).is_file():
            mm.set_profile_image(bot_id, icon_path)
        team, channel = team_and_channel_from_url(channel_url)
        if team and channel:
            tid = mm.team_id(team)
            cid = mm.channel_id(tid, channel)
            mm.add_to_team(tid, bot_id)
            mm.add_to_channel(cid, bot_id)
            say(f"  Added @{username} to #{channel} in team {team}.")
        token = mm.create_token(bot_id, description=f"{display_name or username} setup")
    except (MattermostError, OSError) as error:
        say(paint("yellow", f"  Could not configure Mattermost bot: {error}"))
        w.ask_secret(token_key, manual_message)
        return None

    say(
        paint(
            "green", f"  Mattermost bot @{username} {what}; token saved to {token_key}."
        )
    )
    w.set(token_key, token)
    return mm
