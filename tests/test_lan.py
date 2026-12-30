"""Check seat privacy, server-side input validation, and guest disconnects."""

import select
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from io import StringIO
from queue import Empty, Queue

from rich.console import Console
from rich.text import Text

from mahjong import lan
from mahjong.core.tile import Tile
from mahjong.engine.action import Action, ActionType, AvailableActions
from mahjong.engine.ai_delay import AIDelay
from mahjong.engine.game import GameConfig
from mahjong.engine.round import RoundResult
from mahjong.ui.i18n import t


class Client(lan.Connection):
    def __init__(self, port, name="", token=None):
        super().__init__(socket.create_connection(("127.0.0.1", port), timeout=3))
        self.packets = []
        self.send("hello", version=lan.PROTOCOL_VERSION, width=100, name=name, token=token)

    def until(self, kind, predicate=lambda packet: True):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            while self.packets:
                packet = self.packets.pop(0)
                if packet["kind"] == kind and predicate(packet):
                    return packet
            if select.select([self.sock], [], [], deadline - time.monotonic())[0]:
                self.packets.extend(self.read_ready())
        raise AssertionError(f"Missing {kind} packet")


def run_host(monkeypatch, executor):
    inputs = Queue()
    ports = Queue()

    class HostConsole(Console):
        def print(self, *objects, **kwargs):
            super().print(*objects, **kwargs)
            if objects and str(objects[0]).startswith("TEST PORT "):
                ports.put(int(str(objects[0]).split()[-1]))

    class TestInput:
        def __init__(self, console):
            pass

        def poll(self):
            try:
                return inputs.get_nowait()
            except Empty:
                return None

    original = lan.t

    def translate(key, **kwargs):
        if key == "lan.share":
            return f"TEST PORT {kwargs['port']}"
        return original(key, **kwargs)

    monkeypatch.setattr(lan, "TerminalInput", TestInput)
    monkeypatch.setattr(lan, "t", translate)
    console = HostConsole(file=StringIO(), width=100)
    match = executor.submit(lan.host_room, console, GameConfig(is_sanma=True),
                            "房主", 0, AIDelay("test", 0))
    return ports.get(timeout=3), inputs, match, console


def test_lobby_waits_for_host_and_fills_empty_seats(monkeypatch):
    def record_match(room, ai_delay):
        return [guest.name for guest in room.guests]

    monkeypatch.setattr(lan, "_play_match", record_match)
    with ThreadPoolExecutor(max_workers=1) as executor, ExitStack() as clients:
        port, inputs, host, _ = run_host(monkeypatch, executor)
        try:
            first = clients.enter_context(Client(port, "房主"))
            assert first.until("joined")["text"] == t("lan.joined", name="房主 (2)")
            second = clients.enter_context(Client(port, "牌友"))
            assert second.until("joined")["text"] == t("lan.joined", name="牌友")
            assert not host.done()
            extra = clients.enter_context(Client(port, "候补"))
            assert extra.until("end")["text"] == t("lan.full")
            first.close()
            replacement = clients.enter_context(Client(port, "替补"))
            assert replacement.until("joined")["token"]
        finally:
            inputs.put("")
        host.result(timeout=3)


def test_chat_and_reconnect_restore_only_the_original_seat(monkeypatch, tmp_path):
    monkeypatch.setattr("mahjong.engine.game_logger.LOG_DIR", str(tmp_path))
    next_turn = Queue()
    tiles = {}

    def play_one_hand(state, get_action):
        dora_types = {tile.index34 for tile in state.wall.dora_indicators}
        host_tile, guest_tile = [Tile(i) for i in (0, 4, 8) if i // 4 not in dora_types][:2]
        tiles.update(host=host_tile, guest=guest_tile)
        state.players[0].hand.draw(host_tile)
        state.players[1].hand.draw(guest_tile)
        state.players[2].hand.discard_pool.extend(Tile(i * 4) for i in range(18))
        state.players[2].hand.discard_called.extend([False] * 18)
        guest_options = AvailableActions(player=1, can_discard=[guest_tile])
        host_options = AvailableActions(player=0, can_discard=[host_tile])
        expected = Action(ActionType.DISCARD, 1, tile=guest_tile)
        assert get_action(1, guest_options) == expected  # AI after disconnect.
        next_turn.put(True)
        assert get_action(0, host_options).tile == host_tile
        assert get_action(1, guest_options) == expected  # Reconnected player.

        result = RoundResult(state.num_players)
        result.score_changes = [-26000, 26000, 0]
        return result

    monkeypatch.setattr(lan, "run_round", play_one_hand)
    with ThreadPoolExecutor(max_workers=1) as executor, ExitStack() as clients:
        port, inputs, host, console = run_host(monkeypatch, executor)
        try:
            first = clients.enter_context(Client(port, "牌友"))
            token = first.until("joined")["token"]
            inputs.put("")
            frame = first.until("output", lambda packet: packet["clear"])
            board = Text.from_ansi(frame["text"]).plain
            assert f"牌友 ({t('label.you')})" in board
            assert f"房主 ({t('label.you')})" not in board
            river_line = next(line for line in board.splitlines() if "1m 2m 3m 4m" in line)
            assert "6p 7p 8p 9p" in river_line
            assert len(river_line.split()) == 19
            hand = board.split(t("label.your_hand"), 1)[1]
            assert tiles["guest"].name in hand.split()
            assert tiles["host"].name not in hand.split()
            prompt = first.until("prompt")
            first.send("input", text="99", id=prompt["id"])
            assert t("prompt.invalid_input") in first.until("output")["text"]
            first.until("prompt")

            first.send("chat", text="还有谁？")
            assert "还有谁？" in first.until("chat", lambda p: "还有谁？" in p["text"])["text"]
            inputs.put("/收到")
            first.until("chat", lambda p: "收到" in p["text"])
            first.close()
            next_turn.get(timeout=3)

            stranger = clients.enter_context(Client(port, "牌友", token="invalid"))
            assert stranger.until("end")["text"] == t("lan.room_gone")
            resumed = clients.enter_context(Client(port, token=token))
            assert resumed.until("joined")["text"] == t("lan.resumed", name="牌友")
            restored = resumed.until("output", lambda packet: packet["clear"])
            board = Text.from_ansi(restored["text"]).plain
            assert f"牌友 ({t('label.you')})" in board
            assert f"房主 ({t('label.you')})" not in board
            hand = board.split(t("label.your_hand"), 1)[1]
            assert tiles["guest"].name in hand.split()
            assert tiles["host"].name not in hand.split()

            inputs.put("1")
            current = resumed.until("prompt")
            resumed.send("input", text="99", id=prompt["id"])
            resumed.send("input", text="1", id=current["id"])
            resumed.until("end")
            host.result(timeout=3)
        finally:
            # Ensure failed assertions cannot leave the host waiting on stdin.
            if not host.done():
                inputs.put("1")
    assert "牌友 已断开" in console.file.getvalue()
    assert "AI" in console.file.getvalue()
    assert f"房主 ({t('label.you')})" in console.file.getvalue()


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


def test_client_remembers_room_and_automatically_reconnects(monkeypatch, tmp_path):
    room_file = tmp_path / "last-room.json"
    monkeypatch.setattr(lan, "LAST_ROOM", room_file)
    monkeypatch.setattr(lan.time, "sleep", lambda seconds: None)
    console = Console(file=StringIO(), width=100)

    class IdleInput:
        def __init__(self, console):
            pass

        def poll(self):
            return None

    monkeypatch.setattr(lan, "TerminalInput", IdleInput)

    def handshake(listener, expected_token):
        sock, _ = listener.accept()
        sock.settimeout(3)
        with lan.Connection(sock) as connection:
            packets = connection.read_ready()
            while not packets:
                packets = connection.read_ready()
            assert packets[0]["token"] == expected_token
            connection.send("joined", text="connected", token="seat-token")
            if expected_token:
                connection.send("end")

    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as executor:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        port = listener.getsockname()[1]

        def server():
            handshake(listener, None)
            handshake(listener, "seat-token")

        host = executor.submit(server)
        lan.join_room(console, "127.0.0.1", port, "牌友")
        host.result(timeout=3)

    assert t("lan.retry", n=1) in console.file.getvalue()
    assert not room_file.exists()
