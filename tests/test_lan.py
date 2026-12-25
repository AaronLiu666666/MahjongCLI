"""Check seat privacy, server-side input validation, and guest disconnects."""

import socket
from concurrent.futures import ThreadPoolExecutor
from io import StringIO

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
                                    bus, {1: guest}, AIDelay("test", 0))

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
    assert t("lan.takeover", player=t("label.player_n", n=2)) in host_console.file.getvalue()
