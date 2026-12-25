"""Host-authoritative terminal multiplayer over IPv4 TCP."""

import json
import select
import socket
import time
from io import StringIO
from ipaddress import IPv4Address, IPv4Network
from threading import Event, Thread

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
PROTOCOL_VERSION = 2
PACKET_LIMIT = 65536
NETWORK_TIMEOUT = 5
LOBBY_POLL = 0.1
NAME_LIMIT = 24
BENCHMARK_NETWORK = IPv4Network("198.18.0.0/15")


def _decode_packet(data):
    if not data.endswith(b"\n"):
        raise ConnectionError("Incomplete or oversized LAN packet")
    try:
        packet = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise ConnectionError("Invalid LAN packet") from exc
    if not isinstance(packet, dict) or not isinstance(packet.get("kind"), str):
        raise ConnectionError("Invalid LAN packet")
    return packet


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
        return _decode_packet(data)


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
    """Find an IPv4 address peers can use, ignoring virtual benchmark addresses."""
    addresses = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            # Connecting a UDP socket selects an interface without sending a packet.
            probe.connect(("192.0.2.1", 1))
            addresses.append(probe.getsockname()[0])
        except OSError:
            pass

    try:
        interfaces = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
        addresses.extend(info[4][0] for info in interfaces)
    except OSError:
        pass

    for address in map(IPv4Address, addresses):
        if not address.is_loopback and address not in BENCHMARK_NETWORK:
            return str(address)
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


def _valid_name(name):
    return (isinstance(name, str) and len(name) <= NAME_LIMIT
            and (not name or name.isprintable()) and not any(c in name for c in "[]\\"))


def _ask_name(console):
    while True:
        name = console.input(f"  > {t('lan.name')} ").strip()
        if _valid_name(name):
            return name
        console.print(f"  [red]{t('lan.invalid_name', limit=NAME_LIMIT)}[/red]")


def _ask_endpoint(console):
    while True:
        endpoint = console.input(f"  > {t('lan.address')} ").strip()
        if not endpoint:
            return None
        address, separator, port_text = endpoint.partition(":")
        if not separator:
            return address, DEFAULT_PORT
        if address and port_text.isdecimal() and len(port_text) <= 5:
            port = int(port_text)
            if 1 <= port <= 65535:
                return address, port
        console.print(f"  [red]{t('prompt.invalid_input')}[/red]")


def show_lan_menu(console, ai_delay):
    console.print(f"\n    1. {t('lan.host')}\n    2. {t('lan.join')}\n    0. {t('settings.back')}")
    try:
        choice = _ask_number(console, t("prompt.choose_mode", n=2), 0, 2)
        if choice == 1:
            for mode, key in enumerate(("4p", "4p_tonpuu", "3p", "3p_tonpuu"), 1):
                console.print(f"    {mode}. {t(f'mode.{key}')}")
            mode = _ask_number(console, t("lan.mode"), 1, 4, default=2)
            config = GameConfig(is_sanma=mode in (3, 4), is_tonpuu=mode in (2, 4))
            host_room(console, config, _ask_name(console), DEFAULT_PORT, ai_delay)
        elif choice == 2:
            endpoint = _ask_endpoint(console)
            if endpoint:
                join_room(console, *endpoint, _ask_name(console))
    except (KeyboardInterrupt, EOFError):
        console.print(f"\n  {t('lan.left')}")
    except OSError as exc:
        console.print(f"  {t('lan.network_error', error=exc)}", markup=False)


def _read_hello(sock, stopped):
    """Read the first packet while allowing the host to start immediately."""
    deadline = time.monotonic() + NETWORK_TIMEOUT
    data = bytearray()
    while not stopped.is_set() and time.monotonic() < deadline:
        if not select.select([sock], [], [], LOBBY_POLL)[0]:
            continue
        chunk = sock.recv(4096)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > 4096:
            break
        if b"\n" in chunk:
            return _decode_packet(data)
    raise ConnectionError("Incomplete LAN handshake")


def _available_name(name, taken):
    candidate = name
    suffix = 2
    while candidate in taken:
        candidate = f"{name} ({suffix})"
        suffix += 1
    return candidate


def _show_lobby(console, players, capacity):
    console.print(f"\n  {t('lan.lobby', joined=len(players), total=capacity, players=', '.join(players))}",
                  markup=False)
    console.print(f"  {t('lan.start')}")


def _accept_guests(listener, console, stopped, waiting, host_name, capacity, ai_names):
    # The lobby thread owns the waiting list until the host starts the match.
    while not stopped.is_set():
        peers = {connection.sock: connection for connection in waiting}
        readable, _, _ = select.select([listener, *peers], [], [], LOBBY_POLL)
        updated = False
        for sock in readable:
            if sock is not listener:
                # Guests only send input after the match starts. A readable lobby
                # socket has either closed or sent unexpected data.
                connection = peers[sock]
                waiting.pop(connection)
                connection.close()
                updated = True

        if listener in readable and not stopped.is_set():
            sock, _ = listener.accept()
            connection = Connection(sock)
            try:
                hello = _read_hello(sock, stopped)
                width = hello.get("width")
                name = hello.get("name")
                if (hello["kind"] != "hello" or hello.get("version") != PROTOCOL_VERSION
                        or type(width) is not int or not 20 <= width <= 250 or not _valid_name(name)):
                    connection.send("end", text=t("lan.incompatible"))
                elif len(waiting) >= capacity - 1:
                    connection.send("end", text=t("lan.full"))
                elif not stopped.is_set():
                    name = name.strip() or t("label.player_n", n=len(waiting) + 2)
                    taken = [host_name, *ai_names, *(name for name, _ in waiting.values())]
                    name = _available_name(name, taken)
                    connection.send("joined", text=t("lan.joined", name=name))
                    waiting[connection] = (name, width)
                    updated = True
            except OSError:
                pass
            finally:
                if connection not in waiting:
                    connection.close()

        if updated and not stopped.is_set():
            players = [host_name, *(name for name, _ in waiting.values())]
            _show_lobby(console, players, capacity)


def host_room(console, config, name, port, ai_delay):
    bus = EventBus()
    ai_names = [t("ai.name_a"), t("ai.name_b"), t("ai.name_c")]
    host_name = _available_name(name or t("label.player_n", n=1), ai_names)
    waiting = {}
    stopped = Event()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("0.0.0.0", port))
            listener.listen()
            address = _lan_address() or t("lan.local_ip")
            console.print(f"  {t('lan.share', address=address, port=listener.getsockname()[1])}")
            _show_lobby(console, [host_name], config.num_players)
            lobby = Thread(target=_accept_guests,
                           args=(listener, console, stopped, waiting, host_name,
                                 config.num_players, ai_names))
            lobby.start()
            try:
                while console.input().strip():
                    console.print(f"  {t('lan.start')}")
            finally:
                stopped.set()
                lobby.join()

        names = [host_name]
        guests = {}
        for seat, (connection, (guest_name, width)) in enumerate(waiting.items(), start=1):
            names.append(guest_name)
            guests[seat] = RemoteSeat(connection, width, bus, seat)
        names.extend(ai_names[:config.num_players - len(names)])
        _play_match(console, config, bus, guests, names, ai_delay)
    finally:
        for connection in waiting:
            connection.close()


def join_room(console, address, port, name):
    with Connection(socket.create_connection((address, port), NETWORK_TIMEOUT)) as connection:
        connection.send("hello", version=PROTOCOL_VERSION,
                        width=min(250, max(20, console.width)), name=name)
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


def _play_match(console, config, bus, guests, names, ai_delay):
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
