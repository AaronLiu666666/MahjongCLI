"""Check seat privacy, server-side input validation, and guest disconnects."""

import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from io import StringIO
from queue import Queue
from threading import Event

from rich.console import Console
from rich.text import Text

from mahjong import lan
from mahjong.core.tile import Tile
from mahjong.engine.action import Action, ActionType, AvailableActions
from mahjong.engine.ai_delay import AIDelay
from mahjong.engine.event import EventBus
from mahjong.engine.game import GameConfig
from mahjong.engine.round import RoundResult
from mahjong.ui.i18n import t


def test_guest_sees_own_hand_and_ai_takes_over_after_disconnect(monkeypatch, tmp_path):
    monkeypatch.setattr("mahjong.engine.game_logger.LOG_DIR", str(tmp_path))
    host_console = Console(file=StringIO(), width=100)
    tiles = {}

    def play_one_hand(state, get_action):
        dora_types = {tile.index34 for tile in state.wall.dora_indicators}
        host_tile, guest_tile = [Tile(i) for i in (0, 4, 8) if i // 4 not in dora_types][:2]
        tiles.update(host=host_tile, guest=guest_tile)
        state.players[0].hand.draw(host_tile)
        state.players[1].hand.draw(guest_tile)
        available = AvailableActions(player=1, can_discard=[guest_tile])
        expected = Action(ActionType.DISCARD, 1, tile=guest_tile)
        assert get_action(1, available) == expected
        assert get_action(1, available) == expected

        result = RoundResult(state.num_players)
        result.score_changes = [-26000, 26000, 0]
        return result

    monkeypatch.setattr(lan, "run_round", play_one_hand)
    server_socket, guest_socket = socket.socketpair()
    server_socket.settimeout(5)
    guest_socket.settimeout(5)
    with ThreadPoolExecutor(max_workers=1) as executor, lan.Connection(server_socket) as server:
        bus = EventBus()
        guest = lan.RemoteSeat(server, 100, bus, seat=1)
        with lan.Connection(guest_socket) as client:
            match = executor.submit(lan._play_match, host_console, GameConfig(is_sanma=True),
                                    bus, {1: guest}, ["房主", "牌友", "AI"], AIDelay("test", 0))

            assert client.receive()["kind"] == "output"  # Starting scores.
            frame = client.receive()
            assert frame["clear"]
            board = Text.from_ansi(frame["text"]).plain
            assert f"[{tiles['guest'].name}]" in board
            assert f"[{tiles['host'].name}]" not in board
            assert client.receive()["kind"] == "prompt"

            client.send("input", text="99")
            retry = client.receive()
            assert t("prompt.invalid_input") in retry["text"]
            assert client.receive()["kind"] == "prompt"
            client.send("input", text="1")

            assert client.receive()["kind"] == "output"
            assert client.receive()["kind"] == "prompt"
            # Disconnect so the host must resolve this turn without more input.

        match.result(timeout=5)
    assert t("lan.takeover", player="牌友") in host_console.file.getvalue()


def test_lobby_waits_for_host_and_fills_empty_seats(monkeypatch):
    port = Queue()
    start = Event()
    result = Queue()
    remaining = Queue()

    class HostConsole(Console):
        def print(self, *objects, **kwargs):
            super().print(*objects, **kwargs)
            if not objects:
                return
            line = str(objects[0]).strip()
            if "127.0.0.1:" in line:
                port.put(int(line.split("127.0.0.1:")[1]))
            if line.startswith("2/3 "):
                remaining.put(line)

        def input(self):
            assert start.wait(5)
            return ""

    def record_match(console, config, bus, guests, names, ai_delay):
        result.put((list(guests), names))

    def connect(stack, port_number, name):
        client = stack.enter_context(lan.Connection(
            socket.create_connection(("127.0.0.1", port_number), timeout=5)
        ))
        client.send("hello", version=lan.PROTOCOL_VERSION, width=100, name=name)
        return client, client.receive()

    monkeypatch.setattr(lan, "_lan_address", lambda: "127.0.0.1")
    monkeypatch.setattr(lan, "_play_match", record_match)
    # Expose an unambiguous endpoint and roster in this test regardless of locale.
    translate = lan.t

    def lobby_strings(key, **kwargs):
        if key == "lan.share":
            return "{address}:{port}".format(**kwargs)
        if key == "lan.lobby":
            return "{joined}/{total} {players}".format(**kwargs)
        return translate(key, **kwargs)

    monkeypatch.setattr(lan, "t", lobby_strings)
    host_console = HostConsole(file=StringIO(), width=100)
    with ThreadPoolExecutor(max_workers=1) as executor, ExitStack() as clients:
        hosting = executor.submit(lan.host_room, host_console, GameConfig(is_sanma=True),
                                  "房主", 0, AIDelay("test", 0))
        try:
            port_number = port.get(timeout=5)
            first, joined = connect(clients, port_number, "房主")
            assert joined == {"kind": "joined", "text": t("lan.joined", name="房主 (2)")}
            _, joined = connect(clients, port_number, "牌友")
            assert joined == {"kind": "joined", "text": t("lan.joined", name="牌友")}
            assert result.empty()
            _, full = connect(clients, port_number, "候补")
            assert full == {"kind": "end", "text": t("lan.full")}

            first.close()
            # Give the lobby a chance to process the departure before starting.
            while "房主 (2)" in remaining.get(timeout=5):
                pass
        finally:
            start.set()
        hosting.result(timeout=5)

    assert result.get_nowait() == ([1], ["房主", "牌友", t("ai.name_a")])


def test_lan_address_ignores_vpn_benchmark_address(monkeypatch):
    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def connect(self, address):
            pass

        def getsockname(self):
            return "198.18.0.1", 12345

    monkeypatch.setattr(lan.socket, "socket", lambda *args: Probe())
    monkeypatch.setattr(lan.socket, "getaddrinfo", lambda *args: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.1.22", 0)),
    ])
    assert lan._lan_address() == "192.168.1.22"
