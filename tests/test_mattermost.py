"""Unit tests for sb90_deploy.mattermost (bot creation, tokens, channels, commands)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from sb90_deploy import prompts
from sb90_deploy.mattermost import (
    Mattermost,
    MattermostError,
    configure_bot,
    team_and_channel_from_url,
    team_from_channel_url,
    token_from_cookie,
)


class FakeMattermost:
    """Minimal /api/v4 fake for bot, token, team/channel, and command flows."""

    def __init__(
        self,
        *,
        bots: dict[str, dict[str, Any]] | None = None,
        users: dict[str, dict[str, Any]] | None = None,
        commands: list[dict[str, Any]] | None = None,
    ) -> None:
        self.bots = bots or {}
        self.users = users or {}
        self.commands = commands or []
        self.team_members: list[tuple[str, str]] = []
        self.channel_members: list[tuple[str, str]] = []
        self.images: dict[str, bytes] = {}
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.next_token = 1

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, Any, dict[str, str]]:
        path = url.split("/api/v4", 1)[1]
        if headers.get("Content-Type", "").startswith("multipart/form-data"):
            payload = None
        else:
            payload = json.loads(body) if body else None
        self.calls.append((method, path, headers, payload))

        if path == "/users/login":
            if payload["password"] != "pw":
                return 401, {"message": "bad login"}, {}
            return 200, {"id": "admin1"}, {"token": "session-tok"}

        if headers.get("Authorization") not in ("Bearer session-tok", "Bearer pat"):
            return 401, {"message": "no session"}, {}

        if method == "POST" and path == "/bots":
            username = payload["username"]
            if username in self.bots or username in self.users:
                return 400, {"message": "bot already exists"}, {}
            bot = {
                "user_id": f"bot-{username}",
                "username": username,
                "display_name": payload.get("display_name", username),
                "description": payload.get("description", ""),
                "delete_at": 0,
            }
            self.bots[username] = bot
            self.users[username] = {
                "id": bot["user_id"],
                "username": username,
                "is_bot": True,
                "delete_at": 0,
            }
            return 201, bot, {}

        if method == "GET" and path.startswith("/users/username/"):
            username = path.rsplit("/", 1)[-1]
            user = self.users.get(username)
            if not user:
                return 404, {"message": "not found"}, {}
            return 200, user, {}

        if method == "GET" and path.startswith("/bots/"):
            bot_id = path.split("/")[2]
            for b in self.bots.values():
                if b["user_id"] == bot_id:
                    return 200, b, {}
            return 200, {"user_id": bot_id, "display_name": "", "description": ""}, {}

        if method == "PUT" and path.startswith("/bots/"):
            bot_id = path.split("/")[2]
            self.bots[payload["username"]] = {**payload, "user_id": bot_id}
            return 200, self.bots[payload["username"]], {}

        if method == "POST" and path.startswith("/bots/") and path.endswith("/enable"):
            bot_id = path.split("/")[2]
            for u in self.users.values():
                if u["id"] == bot_id:
                    u["delete_at"] = 0
                    return 200, {"user_id": bot_id, "delete_at": 0}, {}
            return 404, {"message": "not found"}, {}

        if method == "POST" and path.startswith("/users/") and path.endswith("/tokens"):
            user_id = path.split("/")[2]
            tok = f"bot-tok-{self.next_token}"
            self.next_token += 1
            return 200, {"id": "t1", "user_id": user_id, "token": tok}, {}

        if method == "GET" and path == "/teams/name/school":
            return 200, {"id": "team1"}, {}
        if method == "GET" and path.startswith("/teams/name/"):
            return 404, {"message": "no team"}, {}

        if method == "GET" and path == "/teams/team1/channels/name/tweets":
            return 200, {"id": "chan1"}, {}
        if method == "GET" and "/channels/name/" in path:
            return 404, {"message": "no channel"}, {}

        if method == "POST" and path == "/teams/team1/members":
            self.team_members.append((payload["team_id"], payload["user_id"]))
            return 201, payload, {}

        if method == "POST" and path == "/channels/chan1/members":
            self.channel_members.append(("chan1", payload["user_id"]))
            return 201, payload, {}

        if method == "POST" and path.startswith("/users/") and path.endswith("/image"):
            user_id = path.split("/")[2]
            self.images[user_id] = body or b""
            return 200, {"status": "OK"}, {}

        if method == "GET" and path.startswith("/commands?"):
            return 200, self.commands, {}
        if method == "POST" and path == "/commands":
            created = {**payload, "id": "c1", "token": "cmd-tok"}
            self.commands.append(created)
            return 201, created, {}
        if method == "PUT" and path.startswith("/commands/"):
            return 200, payload, {}

        return 404, None, {}

    def methods(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _, _ in self.calls]


class FakeWizard:
    def __init__(
        self,
        values: dict[str, str],
        *,
        existing: dict[str, str] | None = None,
        confirm: bool = True,
        defaults_only: bool = False,
    ) -> None:
        self.values = dict(values)
        self.existing = dict(existing or {})
        self.confirmed = confirm
        self.defaults_only = defaults_only
        self.secrets_asked: list[str] = []

    def set(self, key: str, value: str) -> str:
        self.values[key] = value
        return value

    def prev(self, key: str, default: str = "") -> str:
        return self.existing.get(key) or default

    def confirm(
        self, message: str, default: bool = False, key: str | None = None
    ) -> bool:
        return self.confirmed

    def ask_secret(self, key: str, message: str) -> str:
        self.secrets_asked.append(key)
        return self.set(key, self.prev(key) or "typed-tok")


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    given = {"select": "token", "secret": "pat", "text": "admin"}
    monkeypatch.setattr(prompts, "select", lambda *a, **k: given["select"])
    monkeypatch.setattr(prompts, "secret", lambda *a, **k: given["secret"])
    monkeypatch.setattr(prompts, "text", lambda *a, **k: given["text"])
    return given


BASE = {"MATTERMOST_URL": "https://mm.example"}


def test_creates_bot_and_token_with_pat(answers: dict[str, str]) -> None:
    mm_fake = FakeMattermost()
    w = FakeWizard(BASE)
    mm = configure_bot(
        w, username="dapi", display_name="Dapi", description="DMs", transport=mm_fake
    )
    assert isinstance(mm, Mattermost)
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"
    assert mm_fake.bots["dapi"]["display_name"] == "Dapi"
    assert mm_fake.team_members == []
    assert mm_fake.channel_members == []


def test_creates_bot_and_adds_to_team_and_channel(answers: dict[str, str]) -> None:
    mm_fake = FakeMattermost()
    w = FakeWizard(BASE)
    configure_bot(
        w,
        username="madash",
        display_name="madash",
        channel_url="https://mm.example/school/channels/tweets",
        transport=mm_fake,
    )
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"
    assert mm_fake.team_members == [("team1", "bot-madash")]
    assert mm_fake.channel_members == [("chan1", "bot-madash")]


def test_logs_in_with_password_and_cookie(answers: dict[str, str]) -> None:
    answers.update(select="password", secret="pw")
    mm_fake = FakeMattermost()
    w = FakeWizard(BASE)
    configure_bot(w, username="dapi", transport=mm_fake)
    assert mm_fake.methods()[0] == ("POST", "/users/login")
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"

    answers.update(
        select="cookie", secret="Cookie: MMUSERID=u; MMAUTHTOKEN=pat; MMCSRF=x"
    )
    w2 = FakeWizard(BASE)
    configure_bot(w2, username="dapi", transport=FakeMattermost())
    assert w2.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"


def test_reuses_existing_bot_and_enables_disabled_bot(answers: dict[str, str]) -> None:
    mm_fake = FakeMattermost(
        users={
            "dapi": {
                "id": "bot-dapi",
                "username": "dapi",
                "is_bot": True,
                "delete_at": 12345,
            }
        }
    )
    w = FakeWizard(BASE)
    configure_bot(w, username="dapi", transport=mm_fake)
    assert ("POST", "/bots/bot-dapi/enable") in mm_fake.methods()
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"


def test_existing_human_user_fails_and_falls_back(answers: dict[str, str]) -> None:
    mm_fake = FakeMattermost(
        users={
            "dapi": {
                "id": "human-1",
                "username": "dapi",
                "is_bot": False,
                "delete_at": 0,
            }
        }
    )
    w = FakeWizard(BASE)
    mm = configure_bot(w, username="dapi", transport=mm_fake)
    assert mm is None
    assert w.secrets_asked == ["MATTERMOST_ACCESS_TOKEN"]
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "typed-tok"


def test_no_url_clears_token_without_prompting(answers: dict[str, str]) -> None:
    mm_fake = FakeMattermost()
    w = FakeWizard({"MATTERMOST_URL": ""})
    mm = configure_bot(w, username="dapi", transport=mm_fake)
    assert mm is None
    assert mm_fake.calls == []
    assert w.secrets_asked == []
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == ""


def test_declining_or_defaults_only_falls_back_to_ask_secret(
    answers: dict[str, str],
) -> None:
    for w in (
        FakeWizard(BASE, confirm=False),
        FakeWizard(
            BASE, existing={"MATTERMOST_ACCESS_TOKEN": "old"}, defaults_only=True
        ),
    ):
        mm_fake = FakeMattermost()
        mm = configure_bot(w, username="dapi", transport=mm_fake)
        assert mm is None
        assert mm_fake.calls == []
        assert w.secrets_asked == ["MATTERMOST_ACCESS_TOKEN"]


def test_ensure_command_lifecycle() -> None:
    mm_fake = FakeMattermost()
    mm = Mattermost("https://mm.example", token="pat", send=mm_fake)
    tok, what = mm.ensure_command(
        "team1", "madash", "https://madash.example/api/mattermost/commands"
    )
    assert (tok, what) == ("cmd-tok", "created")
    tok2, what2 = mm.ensure_command(
        "team1", "madash", "https://madash.example/api/mattermost/commands"
    )
    assert (tok2, what2) == ("cmd-tok", "already up to date")
    tok3, what3 = mm.ensure_command(
        "team1", "madash", "https://new.example/api/mattermost/commands"
    )
    assert (tok3, what3) == ("cmd-tok", "updated")


def test_creates_bot_and_uploads_icon(answers: dict[str, str], tmp_path: Any) -> None:
    icon = tmp_path / "bot-icon.png"
    icon.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    mm_fake = FakeMattermost()
    w = FakeWizard(BASE)
    configure_bot(
        w,
        username="dapi",
        display_name="DAPI",
        description="Discipline API",
        icon_path=icon,
        transport=mm_fake,
    )
    assert "bot-dapi" in mm_fake.images
    assert b'name="image"; filename="bot-icon.png"' in mm_fake.images["bot-dapi"]
    assert b"\x89PNG\r\n\x1a\nfake" in mm_fake.images["bot-dapi"]
    assert w.values["MATTERMOST_ACCESS_TOKEN"] == "bot-tok-1"


def test_url_and_cookie_helpers() -> None:
    assert team_and_channel_from_url("https://mm.example/school/channels/tweets") == (
        "school",
        "tweets",
    )
    assert (
        team_from_channel_url("https://mm.example/school/channels/tweets") == "school"
    )
    assert team_and_channel_from_url("") == ("", "")
    assert token_from_cookie("bare-tok") == "bare-tok"
    with pytest.raises(MattermostError):
        token_from_cookie("MMUSERID=u; MMCSRF=x")
