"""Host-authoritative terminal multiplayer over IPv4 TCP."""

import json
import socket
import time
from contextlib import ExitStack
from io import StringIO

from rich.console import Console
from rich.text import Text

from mahjong.engine.event import EventBus
from mahjong.engine.game import GameConfig, GameState
from mahjong.engine.game_logger import GameLogger
from mahjong.engine.round import run_round
from mahjong.player.base import build_game_view
from mahjong.player.greedy_ai import GreedyAI
from mahjong.player.human import HumanPlayer
from mahjong.ui.board_layout import render_game_end, render_scores, show_round_result
from mahjong.ui.i18n import t
from mahjong.ui.input_handler import get_player_input
from mahjong.ui.labels import round_label
from mahjong.ui.renderer import Renderer

DEFAULT_PORT = 8765
PROTOCOL_VERSION = 1
PACKET_LIMIT = 65536
NETWORK_TIMEOUT = 5


class Connection:
    """One newline-delimited JSON stream. The host accepts only text input."""

    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.reader.close()
        self.sock.close()

    def send(self, kind, **fields):
        data = json.dumps({"kind": kind, **fields}, ensure_ascii=False).encode("utf-8")
        if len(data) >= PACKET_LIMIT:
            raise ConnectionError("LAN packet too large")
        previous_timeout = self.sock.gettimeout()
        self.sock.settimeout(NETWORK_TIMEOUT)
        try:
            self.sock.sendall(data + b"\n")
        finally:
            self.sock.settimeout(previous_timeout)

    def receive(self):
        data = self.reader.readline(PACKET_LIMIT)
        if not data:
            raise ConnectionError(t("lan.host_closed"))
        if not data.endswith(b"\n"):
            raise ConnectionError("Incomplete or oversized LAN packet")
        try:
            packet = json.loads(data)
        except (ValueError, RecursionError) as exc:
            raise ConnectionError("Invalid LAN packet") from exc
        if not isinstance(packet, dict) or not isinstance(packet.get("kind"), str):
            raise ConnectionError("Invalid LAN packet")
        return packet


class RemoteSeat:
    """Render and prompt using the same terminal UI as the host."""

    def __init__(self, connection, width, event_bus, seat):
        self.connection = connection
        self.buffer = StringIO()
        self.console = Console(file=self.buffer, width=width, force_terminal=True,
                               color_system="standard", legacy_windows=False)
        self.renderer = Renderer(self.console, event_bus, human_seat=seat)

    def flush(self, clear=False):
        output = self.buffer.getvalue()
        self.buffer.seek(0)
        self.buffer.truncate()
        if output or clear:
            self.connection.send("output", text=output, clear=clear)

    def read_line(self, prompt, deadline, base_end=None):
        self.flush()
        self.connection.send("prompt", text=prompt)
        packet = self.connection.receive()
        line = packet.get("text")
        if packet["kind"] != "input" or not isinstance(line, str) or len(line) > 256:
            raise ConnectionError("Invalid LAN input")
        return line

    def choose_action(self, view, available):
        self.renderer.render_actions(available)
        return get_player_input(self.console, view, available, read_line=self.read_line)


def _lan_address():
    """Find the outbound IPv4 address without sending any packets."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 1))
            return probe.getsockname()[0]
        except OSError:
            try:
                return socket.gethostbyname(socket.gethostname())
            except OSError:
                return None


def _ask_number(console, prompt, lower, upper, default=None):
    while True:
        raw = console.input(f"  > {prompt} ").strip()
        if not raw and default is not None:
            return default
        try:
            number = int(raw)
            if lower <= number <= upper:
                return number
        except ValueError:
            pass
        console.print(f"  [red]{t('prompt.invalid_input')}[/red]")


def show_lan_menu(console, ai_delay):
    console.print(f"\n    1. {t('lan.host')}\n    2. {t('lan.join')}\n    0. {t('settings.back')}")
    try:
        choice = _ask_number(console, t("prompt.choose_mode", n=2), 0, 2)
        if choice == 1:
            for mode, key in enumerate(("4p", "4p_tonpuu", "3p", "3p_tonpuu"), 1):
                console.print(f"    {mode}. {t(f'mode.{key}')}")
            mode = _ask_number(console, t("prompt.choose_mode", n=4), 1, 4)
            config = GameConfig(is_sanma=mode in (3, 4), is_tonpuu=mode in (2, 4))
            count = _ask_number(console, t("lan.humans", max=config.num_players),
                                2, config.num_players)
            port = _ask_number(console, t("lan.port", port=DEFAULT_PORT), 1, 65535,
                               default=DEFAULT_PORT)
            host_room(console, config, count, port, ai_delay)
        elif choice == 2:
            address = console.input(f"  > {t('lan.address')} ").strip()
            if address:
                port = _ask_number(console, t("lan.port", port=DEFAULT_PORT), 1, 65535,
                                   default=DEFAULT_PORT)
                join_room(console, address, port)
    except (KeyboardInterrupt, EOFError):
        console.print(f"\n  {t('lan.left')}")
    except OSError as exc:
        console.print(f"  {t('lan.network_error', error=exc)}", markup=False)


def host_room(console, config, count, port, ai_delay):
    event_bus = EventBus()
    guests = {}
    with ExitStack() as connections:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("0.0.0.0", port))
            listener.listen()
            address = _lan_address() or t("lan.local_ip")
            console.print(f"  {t('lan.share', address=address, port=listener.getsockname()[1])}")
            while len(guests) < count - 1:
                console.print(f"  {t('lan.lobby', joined=1 + len(guests), total=count)}")
                sock, _ = listener.accept()
                with ExitStack() as pending:
                    connection = pending.enter_context(Connection(sock))
                    try:
                        sock.settimeout(NETWORK_TIMEOUT)
                        hello = connection.receive()
                        width = hello.get("width")
                        if (hello["kind"] != "hello" or hello.get("version") != PROTOCOL_VERSION
                                or type(width) is not int or not 20 <= width <= 250):
                            connection.send("end", text=t("lan.incompatible"))
                            continue
                        seat = 1 + len(guests)
                        connection.send("joined", text=t("lan.joined", seat=seat + 1))
                        sock.settimeout(None)
                    except OSError:
                        continue
                    guests[seat] = RemoteSeat(connection, width, event_bus, seat)
                    connections.enter_context(pending.pop_all())

        _play_match(console, config, event_bus, guests, ai_delay)


def join_room(console, address, port):
    with Connection(socket.create_connection((address, port), NETWORK_TIMEOUT)) as connection:
        connection.send("hello", version=PROTOCOL_VERSION, width=min(250, max(20, console.width)))
        packet = connection.receive()
        if packet["kind"] == "joined" and isinstance(packet.get("text"), str):
            console.print(packet["text"], markup=False)
            connection.sock.settimeout(None)
            packet = connection.receive()

        while packet["kind"] != "end":
            text = packet.get("text")
            if not isinstance(text, str):
                raise ConnectionError("Invalid LAN output")
            if packet["kind"] == "output":
                if packet.get("clear"):
                    console.clear()
                # Decode Rich's colors locally, including on terminals without ANSI support.
                if text:
                    console.print(Text.from_ansi(text), end="\n" if text.endswith("\n") else "",
                                  soft_wrap=True)
            elif packet["kind"] == "prompt":
                line = console.input(Text(text))
                connection.send("input", text=line[:256])
            else:
                raise ConnectionError("Unexpected LAN packet")
            packet = connection.receive()
        if packet.get("text"):
            console.print(packet["text"], markup=False)


def _play_match(console, config, bus, guests, ai_delay):
    names = [t("label.player_n", n=seat + 1) for seat in range(len(guests) + 1)]
    ai_names = [t("ai.name_a"), t("ai.name_b"), t("ai.name_c")]
    names.extend(ai_names[:config.num_players - len(names)])
    bots = [GreedyAI(name) for name in names]
    renderer = Renderer(console, bus)
    host = HumanPlayer(names[0], console, renderer)
    game = GameState(config, names, bus)

    logger = GameLogger(names, {
        "num_players": config.num_players,
        "is_sanma": config.is_sanma,
        "is_tonpuu": config.is_tonpuu,
        "starting_score": config.starting_score,
    })
    logger.subscribe_events(bus)

    def remove_guest(seat):
        guests.pop(seat).connection.close()
        console.print(f"  [yellow]{t('lan.takeover', player=names[seat])}[/yellow]")

    def broadcast(render, *, include_host=True):
        if include_host:
            render(console)
        for seat, guest in list(guests.items()):
            try:
                render(guest.console)
                guest.flush()
            except OSError:
                remove_guest(seat)

    broadcast(lambda out: render_scores(out, [(p.name, p.score) for p in game.players]))

    while not game.is_finished:
        state = game.setup_round()
        label = round_label(game.round_wind, game.round_number, game.honba)

        def view(seat):
            return build_game_view(seat, game.players, state.round_wind, state.honba,
                                   state.riichi_sticks, state.wall.remaining,
                                   state.wall.dora_indicators, label,
                                   state.last_discard, state.last_discard_player)

        def get_action(seat, available):
            if seat != 0:
                renderer.render_game_view(view(0))
                console.print(f"  {t('lan.wait_turn')}")
            for other_seat, guest in list(guests.items()):
                try:
                    guest.renderer.render_game_view(view(other_seat))
                    if other_seat != seat:
                        guest.console.print(f"  {t('lan.wait_turn')}")
                    guest.flush(clear=True)
                except OSError:
                    remove_guest(other_seat)

            if seat == 0:
                return host.choose_action(view(0), available)
            if seat in guests:
                try:
                    return guests[seat].choose_action(view(seat), available)
                except OSError:
                    remove_guest(seat)

            time.sleep(ai_delay.get_delay())
            return bots[seat].choose_action(view(seat), available)

        result = run_round(state, get_action)
        logger.end_round(result)
        broadcast(lambda out: show_round_result(out, game, result, names))
        game.advance_round(result)
        if not game.is_finished:
            broadcast(lambda out: out.print(f"  {t('lan.wait_round')}"), include_host=False)
            renderer.pause()

    scores = [(p.name, p.score) for p in game.players]
    broadcast(lambda out: render_game_end(out, scores))
    for guest in guests.values():
        try:
            guest.connection.send("end")
        except OSError:
            pass

    log_path = logger.save(dict(scores))
    console.print(f"  [dim]{t('msg.log_saved', path=log_path)}[/dim]")
