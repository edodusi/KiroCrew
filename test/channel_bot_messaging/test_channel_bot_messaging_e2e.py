"""End to end over real HTTP: two fake Bots and one person in one channel.

Starts the server as its own process (``python -m kirocrew_channel_bot_messaging``) on
a free loopback port and talks MCP Streamable HTTP to it, as Kiro Crew's channel
host does. Each fake Bot holds an action key (its model tools) and an events key
(its ``events_poll``); the person acts through the UI key.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

#: The ``src`` folder holding ``kirocrew_channel_bot_messaging``.
PKG = Path(__file__).resolve().parents[2] / "src"
KEYS = {
    "action": {"act-momo": "momo", "act-rusty": "rusty"},
    "events": {"ev-momo": "momo", "ev-rusty": "rusty"},
    "ui": {"ui-key": "crew-api"},
}
BOT_TOOLS = {
    "list_conversations",
    "read_history",
    "send_message",
    "update_message",
    "add_reaction",
    "remove_reaction",
}
HARNESS_TOOLS = {"events_poll", "set_posting"}


class ToolFailed(Exception):
    pass


class Mcp:
    """A minimal MCP client: initialize, then tools/list and tools/call."""

    def __init__(self, url: str, key: str):
        self.url = url
        self.headers = {
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self.http = httpx.Client(timeout=FALLBACK_TIMEOUT_SECS)
        self.n = 0
        self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e", "version": "1"},
            },
        )
        self.headers["MCP-Protocol-Version"] = "2025-06-18"
        self.http.post(
            self.url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=self.headers,
        )

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.n += 1
        body = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
        r = self.http.post(self.url, json=body, headers=self.headers)
        r.raise_for_status()
        if "mcp-session-id" in r.headers:
            self.headers["Mcp-Session-Id"] = r.headers["mcp-session-id"]
        if r.headers.get("content-type", "").startswith("application/json"):
            return dict(r.json())
        for line in r.text.splitlines():
            if line.startswith("data:"):
                msg = json.loads(line[5:])
                if msg.get("id") == self.n:
                    return dict(msg)
        raise AssertionError(f"no answer to {method}: {r.text[:200]}")

    def tool_list(self) -> list[dict[str, Any]]:
        return list(self.request("tools/list", {})["result"]["tools"])

    def tools(self) -> set[str]:
        return {t["name"] for t in self.tool_list()}

    def invoke(self, tool: str, /, **args: Any) -> dict[str, Any]:
        r = self.request("tools/call", {"name": tool, "arguments": args})
        res = r.get("result") or {}
        text = (res.get("content") or [{}])[0].get("text", "")
        if "error" in r or res.get("isError"):
            raise ToolFailed(text or str(r.get("error")))
        return dict(res.get("structuredContent") or json.loads(text))


class FakeBot:
    """A Bot as the channel host runs it: model tools, plus a cursor-keeping poller."""

    def __init__(self, url: str, name: str, poll_name: str = "*"):
        self.name = name
        self.tools = Mcp(url, f"act-{name}")
        self.events = Mcp(url, f"ev-{name}")
        # The host says the policy lets this bot post, as it does at each start.
        self.events.invoke("set_posting", allowed=True)
        self.poll_name = poll_name
        self.cursor = "0"

    def poll(self, timeout_ms: int = 2_000) -> list[dict[str, Any]]:
        out = self.events.invoke(
            "events_poll", name=self.poll_name, cursor=self.cursor, timeoutMs=timeout_ms
        )
        self.cursor = out["cursor"]
        return list(out["events"])

    def poll_until(self, pred: Any, timeout_s: float = 10) -> list[dict[str, Any]]:
        got: list[dict[str, Any]] = []
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            got += self.poll(500)
            if pred(got):
                return got
        raise AssertionError(f"{self.name} never saw it; got {got}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start(state: Path) -> tuple[subprocess.Popen[bytes], str]:
    port = _free_port()
    env = {
        **os.environ,
        "PYTHONPATH": str(PKG),
        "CHANNEL_PORT": str(port),
        "CHANNEL_ACCOUNT": "test",
        "CHANNEL_STATE_DIR": str(state),
        "CHANNEL_ACTION_KEYS": json.dumps(KEYS["action"]),
        "CHANNEL_EVENT_KEYS": json.dumps(KEYS["events"]),
        "CHANNEL_UI_KEYS": json.dumps(KEYS["ui"]),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "kirocrew_channel_bot_messaging"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise AssertionError(proc.stderr.read().decode() if proc.stderr else "exited")
        try:
            Mcp(url, "ui-key")
            return proc, url
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    raise AssertionError("server did not start")


def _stop(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(10)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    proc, url = _start(tmp_path)
    try:
        yield url, tmp_path
    finally:
        _stop(proc)


def _channel(url: str) -> Mcp:
    ui = Mcp(url, "ui-key")
    ui.invoke("create_channel", conversation="team", title="Team")
    for member, kind in (("momo", "bot"), ("rusty", "bot"), ("zezhen", "person")):
        ui.invoke("add_member", conversation="team", member=member, kind=kind)
    return ui


def _named(events: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [e for e in events if e["name"] == name]


def test_each_key_lists_only_its_own_tools(server: tuple[str, Path]) -> None:
    url, _ = server
    assert Mcp(url, "act-momo").tools() == BOT_TOOLS
    assert Mcp(url, "ev-momo").tools() == HARNESS_TOOLS
    assert "post_as_person" in Mcp(url, "ui-key").tools()
    assert Mcp(url, "nobody").tools() == set()
    # A shared MCP gate must not serialize the long poll behind writers.
    poll = next(t for t in Mcp(url, "ev-momo").tool_list() if t["name"] == "events_poll")
    assert poll["annotations"]["readOnlyHint"] is True
    with pytest.raises(ToolFailed, match="no tool 'events_poll'"):
        Mcp(url, "act-momo").invoke("events_poll")
    with pytest.raises(ToolFailed, match="does not take thread_id"):
        Mcp(url, "act-momo").invoke("send_message", conversation="team", text="x", thread_id="1")


def test_two_bots_and_a_person_talk_and_a_removed_bot_cannot_send(
    server: tuple[str, Path],
) -> None:
    url, _ = server
    ui = _channel(url)
    momo, rusty = FakeBot(url, "momo"), FakeBot(url, "rusty")
    assert momo.tools.invoke("list_conversations")["conversations"] == [
        {"id": "team", "title": "Team", "member_count": 3}
    ]
    # Drain the join events.
    momo.poll(0)
    rusty.poll(0)

    # The person speaks; both bots hear it.
    asked = ui.invoke("post_as_person", person="zezhen", conversation="team", text="who is here?")
    for bot in (momo, rusty):
        [ev] = _named(bot.poll_until(lambda g: _named(g, "message.posted")), "message.posted")
        assert ev["data"]["user_id"] == "zezhen" and ev["data"]["sender_kind"] == "person"
        assert ev["data"]["message_id"] == asked["message_id"]
        assert ev["data"]["text"] == "who is here?"

    # momo answers and reacts; rusty hears both, momo hears neither of its own.
    reply = momo.tools.invoke("send_message", conversation="team", text="momo here")
    momo.tools.invoke(
        "add_reaction", conversation="team", message_id=asked["message_id"], emoji=":eyes:"
    )
    got = rusty.poll_until(lambda g: _named(g, "message.posted") and _named(g, "reaction.added"))
    assert _named(got, "message.posted")[0]["data"]["user_id"] == "momo"
    assert _named(got, "message.posted")[0]["data"]["sender_kind"] == "bot"
    assert _named(got, "reaction.added")[0]["data"]["emoji"] == "eyes"
    assert momo.poll(300) == []

    # rusty answers momo; the person reacts to rusty; momo hears both.
    answer = rusty.tools.invoke("send_message", conversation="team", text="rusty too")
    ui.invoke(
        "react_as_person",
        person="zezhen",
        conversation="team",
        message_id=answer["message_id"],
        emoji="tada",
    )
    got = momo.poll_until(lambda g: _named(g, "message.posted") and _named(g, "reaction.added"))
    assert _named(got, "message.posted")[0]["data"]["message_id"] == answer["message_id"]
    assert _named(got, "reaction.added")[0]["data"]["user_id"] == "zezhen"

    # Everyone's view of the channel agrees.
    history = rusty.tools.invoke("read_history", conversation="team")["messages"]
    assert [(m["user"], m["text"]) for m in history] == [
        ("rusty", "rusty too"),
        ("momo", "momo here"),
        ("zezhen", "who is here?"),
    ]
    assert history[0]["reactions"] == [{"name": "tada", "users": ["zezhen"], "count": 1}]
    momo.tools.invoke(
        "update_message", conversation="team", message_id=reply["message_id"], text="momo!"
    )
    with pytest.raises(ToolFailed, match="only your own"):
        rusty.tools.invoke(
            "update_message", conversation="team", message_id=reply["message_id"], text="x"
        )

    # The owner removes rusty: rusty is told, then every tool refuses it.
    ui.invoke("remove_member", conversation="team", member="rusty")
    got = rusty.poll_until(lambda g: _named(g, "member.changed"))
    assert _named(got, "member.changed")[0]["data"]["change"] == "removed"
    with pytest.raises(ToolFailed, match="rusty is not a member of team"):
        rusty.tools.invoke("send_message", conversation="team", text="still here?")
    with pytest.raises(ToolFailed, match="not a member"):
        rusty.tools.invoke("read_history", conversation="team")
    with pytest.raises(ToolFailed, match="not a member"):
        rusty.tools.invoke(
            "add_reaction", conversation="team", message_id=asked["message_id"], emoji="eyes"
        )
    assert rusty.tools.invoke("list_conversations")["conversations"] == []

    # Nothing it tried was written, and it does not hear the channel now.
    ui.invoke("post_as_person", person="zezhen", conversation="team", text="bye rusty")
    momo.poll_until(lambda g: any(e["data"].get("text") == "bye rusty" for e in g))
    assert _named(rusty.poll(300), "message.posted") == []
    status = ui.invoke("channel_status", conversation="team")
    assert [m["id"] for m in status["members"]] == ["momo", "zezhen"]
    assert "still here?" not in [m["text"] for m in status["messages"]]
    assert status["cursors"]["momo"] > 0


def test_a_long_poll_wakes_when_a_message_lands(server: tuple[str, Path]) -> None:
    url, _ = server
    ui = _channel(url)
    momo = FakeBot(url, "momo")
    momo.poll(0)
    out: list[list[dict[str, Any]]] = []
    # A 60 s poll: it returning within the join below means the message ended it,
    # not its timeout, whether the post lands before or during the wait.
    t = threading.Thread(target=lambda: out.append(momo.poll(60_000)))
    t.start()
    ui.invoke("post_as_person", person="zezhen", conversation="team", text="ping")
    t.join(30)
    assert not t.is_alive()
    assert out and out[0][0]["data"]["text"] == "ping"


def test_the_shims_legacy_poll_gets_every_kind_under_one_name(server: tuple[str, Path]) -> None:
    url, _ = server
    ui = _channel(url)
    momo = FakeBot(url, "momo", poll_name="message.received")
    momo.poll(0)
    msg = ui.invoke("post_as_person", person="zezhen", conversation="team", text="hi")
    ui.invoke(
        "react_as_person",
        person="zezhen",
        conversation="team",
        message_id=msg["message_id"],
        emoji="eyes",
    )
    got = momo.poll_until(lambda g: len(g) >= 2)
    assert {e["name"] for e in got} == {"message.received"}
    assert [e["data"]["kind"] for e in got] == ["message", "reaction"]


def test_a_bot_posts_only_once_the_host_says_so(server: tuple[str, Path]) -> None:
    url, _ = server
    _channel(url)
    momo = Mcp(url, "act-momo")
    with pytest.raises(ToolFailed, match="policy does not let this bot"):
        momo.invoke("send_message", conversation="team", text="early")
    events = Mcp(url, "ev-momo")
    events.invoke("set_posting", allowed=True)
    assert momo.invoke("send_message", conversation="team", text="now")["message_id"]
    events.invoke("set_posting", allowed=False)
    with pytest.raises(ToolFailed, match="policy does not let this bot"):
        momo.invoke("list_conversations")
    with pytest.raises(ToolFailed, match="no tool 'set_posting'"):
        momo.invoke("set_posting", allowed=True)


def test_a_second_process_on_the_same_store_sees_and_writes_the_same_chat(
    server: tuple[str, Path],
) -> None:
    url, state = server
    ui = _channel(url)
    momo = FakeBot(url, "momo")
    momo.poll(0)
    proc, url2 = _start(state)
    try:
        # A message written through the second process reaches a poll on the first.
        Mcp(url2, "ui-key").invoke(
            "post_as_person", person="zezhen", conversation="team", text="from two"
        )
        got = momo.poll_until(lambda g: _named(g, "message.posted"))
        assert got[0]["data"]["text"] == "from two"
        # A removal written through the first is enforced by the second.
        ui.invoke("remove_member", conversation="team", member="rusty")
        Mcp(url2, "ev-rusty").invoke("set_posting", allowed=True)
        with pytest.raises(ToolFailed, match="not a member"):
            Mcp(url2, "act-rusty").invoke("send_message", conversation="team", text="x")
    finally:
        _stop(proc)


def test_the_ui_tools_list_channels_unread_listen_modes_and_a_timeline(
    server: tuple[str, Path],
) -> None:
    url, _ = server
    ui = _channel(url)
    momo, rusty = FakeBot(url, "momo"), FakeBot(url, "rusty")
    momo.poll(0)
    rusty.poll(0)
    ui.invoke("set_listen_mode", conversation="team", bot="rusty", mode="mentions")
    with pytest.raises(ToolFailed, match="mode must be"):
        ui.invoke("set_listen_mode", conversation="team", bot="rusty", mode="loud")
    ui.invoke("post_as_person", person="zezhen", conversation="team", text="hi all")
    ui.invoke("post_as_person", person="zezhen", conversation="team", text="@rusty look")
    got = momo.poll_until(lambda g: len(_named(g, "message.posted")) == 2)
    assert [e["data"]["is_mention"] for e in _named(got, "message.posted")] == ["false", "false"]
    heard = _named(rusty.poll_until(lambda g: _named(g, "message.posted")), "message.posted")
    assert [(e["data"]["text"], e["data"]["is_mention"]) for e in heard] == [
        ("@rusty look", "true")
    ]

    momo.tools.invoke("send_message", conversation="team", text="from momo")
    [row] = ui.invoke("list_channels", person="zezhen")["channels"]
    assert row["unread"] == 1 and row["listen"] == {"momo": "all", "rusty": "mentions"}
    ui.invoke("mark_read", person="zezhen", conversation="team")
    assert ui.invoke("list_channels", person="zezhen")["channels"][0]["unread"] == 0

    rows = ui.invoke("list_messages", conversation="team")["messages"]
    assert [r["event"] for r in rows if r["system"]][:4] == ["channel.created"] + [
        "member.added"
    ] * 3
    assert rows[-1]["text"] == "from momo" and rows[-1]["system"] is False
