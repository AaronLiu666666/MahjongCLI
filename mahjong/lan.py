"""Host-authoritative terminal multiplayer over IPv4 TCP."""

import json
import os
import secrets
import select
import socket
import time
from collections import deque
from dataclasses import dataclass
from io import StringIO
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from rich.console import Console
from rich.text import Text

from mahjong.engine.event import EventBus
from mahjong.engine.game import GameConfig, GameState
from mahjong.engine.game_logger import GameLogger
from mahjong.engine.round import run_round
from mahjong.lan_transport import Connection, NETWORK_TIMEOUT, TerminalInput, connect
from mahjong.player.base import build_game_view
from mahjong.player.greedy_ai import GreedyAI
from mahjong.ui.board_layout import (compact_discard_width, render_action_prompt, render_board, render_game_end,
                                     render_scores, show_round_result)
from mahjong.ui.i18n import t
from mahjong.ui.input_handler import get_player_input
from mahjong.ui.labels import round_label
from mahjong.ui.lan_chat import (CHAT_LIMIT, MatchDisplay, board_width, chat_command,
                                 configure_quick_chat, load_quick_chat)

DEFAULT_PORT = 8765
PROTOCOL_VERSION = 3
POLL_INTERVAL = 0.05
NAME_LIMIT = 24
HEARTBEAT_INTERVAL = 3
HEARTBEAT_TIMEOUT = 12
BENCHMARK_NETWORK = IPv4Network("198.18.0.0/15")
LAST_ROOM = Path.home() / ".riichi-s" / "last-room.json"
NICKNAME_FILE = Path.home() / ".riichi-s" / "nickname.json"


@dataclass
class Guest:
    name: str
    token: str
    connection: Connection | None
    width: int
    frame: str = ""
    last_chat: float = float("-inf")
    last_seen: float = 0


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


def _load_nickname():
    try:
        name = json.loads(NICKNAME_FILE.read_text(encoding="utf-8"))
        if _valid_name(name):
            return name
    except (OSError, ValueError):
        pass
    return None


def _save_nickname(name):
    NICKNAME_FILE.parent.mkdir(parents=True, exist_ok=True)
    NICKNAME_FILE.write_text(json.dumps(name, ensure_ascii=False), encoding="utf-8")


def show_lan_menu(console, ai_delay):
    try:
        name = _load_nickname()
        if name is None:
            name = _ask_name(console)
            _save_nickname(name)
        console.print(Text(t("lan.nickname_current", name=name or t("lan.nickname_default"))))
        console.print(f"\n    1. {t('lan.host')}\n    2. {t('lan.join')}"
                      f"\n    3. {t('lan.rejoin')}\n    4. {t('lan.quick_settings')}"
                      f"\n    5. {t('lan.nickname_settings')}\n    0. {t('settings.back')}")
        choice = _ask_number(console, t("prompt.choose_mode", n=5), 0, 5)
        if choice == 1:
            for mode, key in enumerate(("4p", "4p_tonpuu", "3p", "3p_tonpuu"), 1):
                console.print(f"    {mode}. {t(f'mode.{key}')}")
            mode = _ask_number(console, t("lan.mode"), 1, 4, default=2)
            config = GameConfig(is_sanma=mode in (3, 4), is_tonpuu=mode in (2, 4))
            host_room(console, config, name, DEFAULT_PORT, ai_delay)
        elif choice == 2:
            endpoint = _ask_endpoint(console)
            if endpoint:
                join_room(console, *endpoint, name)
        elif choice == 3:
            room = _last_room()
            if room:
                join_room(console, *room[:2], "", token=room[2])
            else:
                console.print(t("lan.no_room"))
        elif choice == 4:
            configure_quick_chat(console)
        elif choice == 5:
            _save_nickname(_ask_name(console))
            console.print(t("lan.nickname_saved"))
    except (KeyboardInterrupt, EOFError):
        console.print(f"\n  {t('lan.left')}")
    except OSError as exc:
        console.print(f"  {t('lan.network_error', error=exc)}", markup=False)


def _available_name(name, taken):
    candidate = name
    suffix = 2
    while candidate in taken:
        candidate = f"{name} ({suffix})"
        suffix += 1
    return candidate


def _render_output(render, width):
    buffer = StringIO()
    console = Console(file=buffer, width=width, height=1000, force_terminal=True,
                      color_system="256", legacy_windows=False)
    render(console)
    return buffer.getvalue()


class Room:
    """Run networking and decisions on the same thread as the game engine."""

    def __init__(self, console, listener, config, name):
        self.console = console
        self.terminal = TerminalInput(console)
        self.replies = load_quick_chat()
        self.display = MatchDisplay(console, self.terminal, self.replies)
        self.listener = listener
        self.config = config
        self.ai_names = [t("ai.name_a"), t("ai.name_b"), t("ai.name_c")]
        self.host_name = _available_name(name or t("label.player_n", n=1), self.ai_names)
        self.guests = []
        self.pending = {}
        self.chat = deque(maxlen=4)
        self.started = False
        self.prompt_id = 0
        self.active = None
        self.answer = None
        self.host_prompt = None
        self.host_answer = None

    def close(self):
        self.display.close()
        for connection in list(self.pending):
            connection.close()
        for guest in self.guests:
            if guest.connection:
                guest.connection.close()

    def send(self, guest, kind, **fields):
        if guest.connection:
            try:
                guest.connection.send(kind, **fields)
            except OSError:
                self.disconnect(guest)

    def disconnect(self, guest):
        if guest.connection:
            guest.connection.close()
            guest.connection = None
        if self.started:
            self.notice(t("lan.takeover", player=guest.name))
        else:
            self.guests.remove(guest)
            self.roster()

    def notice(self, text):
        self.chat.append(text)
        self.display.notice(text)
        for guest in list(self.guests):
            self.send(guest, "chat", text=text)

    def roster(self):
        names = [self.host_name, *(guest.name for guest in self.guests)]
        self.console.print(Text(t("lan.lobby", joined=len(names), total=self.config.num_players,
                                  players=", ".join(names))))
        self.console.print(t("lan.start"))

    def accept_hello(self, connection, packet):
        width = packet.get("width")
        name = packet.get("name")
        token = packet.get("token")
        if (packet["kind"] != "hello" or packet.get("version") != PROTOCOL_VERSION
                or type(width) is not int or not 20 <= width <= 250 or not _valid_name(name)):
            connection.send("end", text=t("lan.incompatible"))
            return

        if token:
            guest = next((guest for guest in self.guests if guest.token == token), None)
            if guest is None:
                connection.send("end", text=t("lan.room_gone"))
                return
            connection.send("joined", text=t("lan.resumed", name=guest.name), token=guest.token)
            if guest.connection:
                guest.connection.close()
            guest.connection = connection
            guest.last_seen = time.monotonic()
            guest.width = board_width(width)
            self.notice(t("lan.back", name=guest.name))
            if guest.frame:
                self.send(guest, "output", text=guest.frame, clear=True, chat=list(self.chat))
            if self.active and self.active[0] is guest and self.answer is None:
                self.send(guest, "prompt", id=self.prompt_id, text=self.active[1])
        elif self.started:
            connection.send("end", text=t("lan.already_started"))
        elif len(self.guests) >= self.config.num_players - 1:
            connection.send("end", text=t("lan.full"))
        else:
            taken = [self.host_name, *self.ai_names, *(guest.name for guest in self.guests)]
            name = name.strip() or t("label.player_n", n=len(self.guests) + 2)
            guest = Guest(_available_name(name, taken), secrets.token_urlsafe(24), connection, board_width(width))
            connection.send("joined", text=t("lan.joined", name=guest.name), token=guest.token)
            guest.last_seen = time.monotonic()
            self.guests.append(guest)
            self.roster()
            self.notice(t("lan.arrived", name=guest.name))

    def handle(self, guest, packet):
        guest.last_seen = time.monotonic()
        if packet["kind"] == "ping":
            self.send(guest, "pong")
            return
        text = packet.get("text")
        if not isinstance(text, str):
            return
        if packet["kind"] == "chat":
            now = time.monotonic()
            if now - guest.last_chat >= 0.4:
                guest.last_chat = now
                self.say(guest.name, text)
        elif (packet["kind"] == "input" and self.active and self.active[0] is guest
              and packet.get("id") == self.prompt_id and self.answer is None and len(text) <= 256):
            self.answer = text

    def say(self, name, text):
        text = text.strip()
        if text and len(text) <= CHAT_LIMIT and text.isprintable():
            self.notice(f"{name}: {text}")

    def tick(self):
        peers = {guest.connection.sock: (guest.connection, guest)
                 for guest in self.guests if guest.connection}
        peers.update({connection.sock: (connection, None) for connection in self.pending})
        ready, _, _ = select.select([self.listener, *peers], [], [], POLL_INTERVAL)
        for sock in ready:
            if sock is self.listener:
                sock, _ = self.listener.accept()
                sock.settimeout(NETWORK_TIMEOUT)
                self.pending[Connection(sock)] = time.monotonic() + NETWORK_TIMEOUT
                continue

            connection, guest = peers[sock]
            if guest and guest.connection is not connection:
                continue
            try:
                packets = connection.read_ready()
                if guest is None and packets:
                    self.accept_hello(connection, packets[0])
                    self.pending.pop(connection)
                    if not any(item.connection is connection for item in self.guests):
                        connection.close()
                elif guest:
                    for packet in packets:
                        self.handle(guest, packet)
            except OSError:
                if guest:
                    self.disconnect(guest)
                else:
                    self.pending.pop(connection, None)
                    connection.close()

        now = time.monotonic()
        for connection, deadline in list(self.pending.items()):
            if now >= deadline:
                self.pending.pop(connection)
                connection.close()

        for guest in list(self.guests):
            if guest.connection and now - guest.last_seen >= HEARTBEAT_TIMEOUT:
                self.disconnect(guest)

        line = self.terminal.poll()
        if line is not None:
            chat = chat_command(line, self.replies)
            if chat is not None:
                if chat:
                    self.say(self.host_name, chat)
                else:
                    self.display.notice(t("lan.chat_help"))
            elif self.host_prompt is not None:
                self.host_answer = line
            elif not self.started and not line.strip():
                self.started = True
        self.display.refresh_input()

    def read_host(self, prompt, deadline=None, base_end=None):
        self.display.set_prompt(prompt)
        self.host_prompt = prompt
        self.host_answer = None
        try:
            while self.host_answer is None:
                self.tick()
            return self.host_answer
        finally:
            self.host_prompt = None
            self.display.set_prompt("")

    def read_guest(self, guest, prompt):
        self.prompt_id += 1
        self.active = guest, prompt
        self.answer = None
        try:
            self.send(guest, "prompt", id=self.prompt_id, text=prompt)
            while self.answer is None and guest.connection:
                self.tick()
            if self.answer is None:
                raise ConnectionError("Player disconnected")
            return self.answer
        finally:
            self.active = None

    def output(self, guest, text, *, clear=False):
        guest.frame = text if clear else (guest.frame + text)[-12000:]
        self.send(guest, "output", text=text, clear=clear, chat=list(self.chat) if clear else [])

    def render_all(self, render):
        clear = self.display.active
        if clear:
            self.display.output(_render_output(render, board_width(self.console.width)),
                                clear=True, chat=self.chat)
        else:
            render(self.console)
        for guest in self.guests:
            self.output(guest, _render_output(render, guest.width), clear=clear)


def host_room(console, config, name, port, ai_delay):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", port))
        listener.listen()
        address = _lan_address() or t("lan.local_ip")
        console.print(t("lan.share", address=address, port=listener.getsockname()[1]))
        room = Room(console, listener, config, name)
        try:
            room.roster()
            console.print(t("lan.chat_help"))
            while not room.started:
                room.tick()
            _play_match(room, ai_delay)
        finally:
            room.close()


def _last_room():
    try:
        data = json.loads(LAST_ROOM.read_text(encoding="utf-8"))
        address, port, token = data
        if isinstance(address, str) and type(port) is int and isinstance(token, str):
            return address, port, token
    except (OSError, ValueError, TypeError):
        pass
    return None


def _save_room(address, port, token):
    try:
        LAST_ROOM.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = LAST_ROOM.with_name(f".{LAST_ROOM.name}.{secrets.token_hex(6)}")
        try:
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as file:
                json.dump([address, port, token], file)
            temporary.replace(LAST_ROOM)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        pass


def join_room(console, address, port, name, token=None):
    terminal = TerminalInput(console)
    replies = load_quick_chat()
    display = MatchDisplay(console, terminal, replies)
    try:
        _join_room(console, address, port, name, token, terminal, display, replies)
    finally:
        display.close()


def _join_room(console, address, port, name, token, terminal, display, replies):
    console.print(t("lan.chat_help"))
    attempts = 0
    while True:
        try:
            with connect(address, port) as connection:
                connection.send("hello", version=PROTOCOL_VERSION, token=token, name=name,
                                width=min(250, max(20, board_width(console.width))))
                prompt = None
                joined = False
                now = time.monotonic()
                deadline = now + NETWORK_TIMEOUT
                last_seen = now
                next_ping = now + HEARTBEAT_INTERVAL
                while True:
                    if select.select([connection.sock], [], [], POLL_INTERVAL)[0]:
                        for packet in connection.read_ready():
                            last_seen = time.monotonic()
                            kind = packet["kind"]
                            text = packet.get("text", "")
                            if kind == "joined":
                                token = packet["token"]
                                _save_room(address, port, token)
                                display.notice(text)
                                joined = True
                                attempts = 0
                            elif kind == "end":
                                if joined and _last_room() == (address, port, token):
                                    try:
                                        LAST_ROOM.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                if text:
                                    console.print(Text(text))
                                return
                            elif kind == "output":
                                display.output(text, clear=packet.get("clear", False), chat=packet.get("chat", ()))
                            elif kind == "chat":
                                display.notice(text)
                            elif kind == "prompt":
                                prompt = packet["id"]
                                display.set_prompt(text)

                    if not joined:
                        if time.monotonic() >= deadline:
                            raise ConnectionError(t("lan.host_closed"))
                        continue

                    now = time.monotonic()
                    if now - last_seen >= HEARTBEAT_TIMEOUT:
                        raise ConnectionError(t("lan.host_closed"))
                    if now >= next_ping:
                        connection.send("ping")
                        next_ping = now + HEARTBEAT_INTERVAL

                    line = terminal.poll()
                    if line is not None:
                        chat = chat_command(line, replies)
                        if chat is not None:
                            if chat:
                                connection.send("chat", text=chat[:CHAT_LIMIT])
                            else:
                                display.notice(t("lan.chat_help"))
                        elif prompt is not None:
                            connection.send("input", text=line[:256], id=prompt)
                            prompt = None
                            display.set_prompt("")
                    display.refresh_input()
        except OSError:
            if not token or attempts >= 3:
                raise
            attempts += 1
            display.notice(t("lan.retry", n=attempts))
            time.sleep(1)


def _play_match(room, ai_delay):
    config = room.config
    names = [room.host_name, *(guest.name for guest in room.guests)]
    names.extend(room.ai_names[:config.num_players - len(names)])
    bots = [GreedyAI(name) for name in names]
    game = GameState(config, names, EventBus())
    logger = GameLogger(names, {
        "num_players": config.num_players,
        "is_sanma": config.is_sanma,
        "is_tonpuu": config.is_tonpuu,
        "starting_score": config.starting_score,
    })
    logger.subscribe_events(game.event_bus)

    room.render_all(lambda out: render_scores(out, [(p.name, p.score) for p in game.players]))

    while not game.is_finished:
        state = game.setup_round()
        label = round_label(game.round_wind, game.round_number, game.honba)

        def view(seat):
            return build_game_view(seat, game.players, state.round_wind, state.honba,
                                   state.riichi_sticks, state.wall.remaining,
                                   state.wall.dora_indicators, label,
                                   state.last_discard, state.last_discard_player)

        def get_action(seat, available):
            room.tick()
            host_view = view(0)
            river_width = compact_discard_width(host_view)
            host_width = max(board_width(room.console.width), river_width)

            def render_host(out):
                render_board(out, host_view, compact=True)
                if seat == 0:
                    render_action_prompt(out, available)
                else:
                    out.print(t("lan.wait_turn"))

            room.display.output(_render_output(render_host, host_width),
                                clear=True, chat=room.chat)
            for other_seat, guest in enumerate(room.guests, 1):
                def render(out):
                    render_board(out, view(other_seat), compact=True)
                    if other_seat == seat:
                        render_action_prompt(out, available)
                    else:
                        out.print(t("lan.wait_turn"))

                room.output(guest, _render_output(render, max(guest.width, river_width)), clear=True)

            if seat == 0:
                buffer = StringIO()
                output = Console(file=buffer, width=host_width, height=1000,
                                 force_terminal=True, color_system="256", legacy_windows=False)

                def read_host(prompt, deadline, base_end=None):
                    room.display.output(buffer.getvalue())
                    buffer.seek(0)
                    buffer.truncate()
                    return room.read_host(prompt)

                return get_player_input(output, host_view, available, read_line=read_host)
            if seat <= len(room.guests):
                guest = room.guests[seat - 1]
                if guest.connection:
                    buffer = StringIO()
                    output = Console(file=buffer, width=max(guest.width, river_width), height=1000,
                                     force_terminal=True,
                                     color_system="256", legacy_windows=False)

                    def read_line(prompt, deadline, base_end=None):
                        room.output(guest, buffer.getvalue())
                        buffer.seek(0)
                        buffer.truncate()
                        return room.read_guest(guest, prompt)

                    try:
                        return get_player_input(output, view(seat), available, read_line=read_line)
                    except ConnectionError:
                        pass

            deadline = time.monotonic() + ai_delay.get_delay()
            while time.monotonic() < deadline:
                room.tick()
            return bots[seat].choose_action(view(seat), available)

        result = run_round(state, get_action)
        logger.end_round(result)
        room.render_all(lambda out: show_round_result(out, game, result, names))
        game.advance_round(result)
        if not game.is_finished:
            for guest in room.guests:
                room.output(guest, f"  {t('lan.wait_round')}\n")
            room.read_host(t("prompt.press_enter"))

    scores = [(p.name, p.score) for p in game.players]
    room.render_all(lambda out: render_game_end(out, scores))
    for guest in room.guests:
        room.send(guest, "end")
    log_path = logger.save(dict(scores))
    room.display.close()
    room.console.print(f"  [dim]{t('msg.log_saved', path=log_path)}[/dim]")
