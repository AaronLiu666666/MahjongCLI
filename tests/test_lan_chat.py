from io import StringIO
from types import SimpleNamespace

import pytest
from rich.cells import cell_len
from rich.console import Console

from mahjong import lan
from mahjong.ui import lan_chat


def test_quick_replies_are_saved_and_used(monkeypatch, tmp_path):
    monkeypatch.setattr(lan_chat, "QUICK_CHAT_FILE", tmp_path / "quick-chat.json")
    console = Console(file=StringIO())
    choices = iter(["1", "再来一局！", "4", "好险！", "0"])
    monkeypatch.setattr(console, "input", lambda *args: next(choices))

    lan_chat.configure_quick_chat(console)
    replies = lan_chat.load_quick_chat()
    assert lan_chat.chat_command("/1", replies) == "再来一局！"
    assert lan_chat.chat_command("/4", replies) == "好险！"
    assert lan_chat.chat_command("/自由输入", replies) == "自由输入"
    assert lan_chat.chat_command("4", replies) is None


@pytest.mark.parametrize("width", [60, 65, 80, 160, 240])
def test_sidebar_chat_does_not_move_board_or_prompt(width):
    stream = StringIO()
    console = Console(file=stream, width=width)
    terminal = SimpleNamespace(edit_line="12")
    display = lan_chat.MatchDisplay(console, terminal, {"1": "承让！"})
    display.output("牌桌\n弃牌: [4m]\n手牌: [7m]", clear=True)
    display.set_prompt("出牌：")

    def snapshot():
        stream.seek(0)
        stream.truncate(0)
        display.redraw()
        return stream.getvalue().splitlines()

    before = snapshot()
    for i in range(20):
        display.notice(f"阿荣: 第 {i} 条消息")
    after = snapshot()

    assert before[-1] == after[-1] == "出牌：12"
    assert before[1].startswith("弃牌: [4m]")
    assert after[1].startswith("弃牌: [4m]")
    assert before[2].startswith("手牌: [7m]")
    assert after[2].startswith("手牌: [7m]")
    assert len(before) == len(after)
    sidebar_col = lan_chat.board_width(width) + 1
    assert cell_len(after[0].split("╭")[0]) == sidebar_col
    assert max(map(cell_len, after)) <= min(width, 69)
    assert any("第 19" in line for line in after if "│" in line)
    assert any("条消息" in line for line in after if "│" in line)


def test_lan_menu_remembers_nickname_for_host_and_guest(monkeypatch, tmp_path):
    monkeypatch.setattr(lan, "NICKNAME_FILE", tmp_path / "nickname.json")
    console = Console(file=StringIO())
    choices = iter(["阿荣", "1", "", "2", "127.0.0.1", "5", "新昵称", "1", ""])
    monkeypatch.setattr(console, "input", lambda *args: next(choices))
    hosts = []
    guests = []
    monkeypatch.setattr(lan, "host_room", lambda console, config, name, *args: hosts.append(name))
    monkeypatch.setattr(lan, "join_room", lambda console, address, port, name: guests.append(name))

    for _ in range(4):
        lan.show_lan_menu(console, None)

    assert hosts == ["阿荣", "新昵称"]
    assert guests == ["阿荣"]
    assert lan._load_nickname() == "新昵称"


@pytest.mark.parametrize("width", [60, 65, 80, 160])
def test_compact_board_preserves_every_numbered_tile(width, monkeypatch):
    from rich.text import Text

    from mahjong.core.player_state import PlayerState, Wind
    from mahjong.core.tile import Tile
    from mahjong.player.base import build_game_view
    from mahjong.ui.board_layout import render_board
    from mahjong.ui.i18n import t
    from mahjong.ui.tile_display import tile_to_display_str

    # Rich's forced-terminal consoles must respect their assigned width
    # even when the real terminal uses TERM=dumb (common in IDEs).
    monkeypatch.setenv("TERM", "dumb")
    players = [PlayerState(i, f"玩家{i}") for i in range(4)]
    for i, player in enumerate(players):
        player.seat_wind = Wind(i)
    for tile_id in (0, 4, 8, 16, 20, 36, 40, 52, 72, 76, 80, 108, 132, 124):
        players[0].hand.draw(Tile(tile_id))

    view = build_game_view(0, players, Wind.EAST, 0, 0, 69, [Tile(12)], "東一局")
    frame = lan._render_output(lambda out: render_board(out, view, compact=True),
                               lan_chat.board_width(width))
    plain = Text.from_ansi(frame).plain
    assert max(map(cell_len, plain.splitlines())) <= lan_chat.board_width(width)
    board_lines = plain.splitlines()
    for player in players:
        name_row = next(i for i, line in enumerate(board_lines) if player.name in line)
        assert board_lines[name_row].startswith("─ ")
        assert board_lines[name_row].endswith("─")
        assert t("label.discards") in board_lines[name_row + 1]
    hand_row = next(i for i, line in enumerate(board_lines) if t("label.your_hand") in line)
    assert board_lines[hand_row].startswith("─ ")
    assert len(board_lines) == 13  # two round lines, two per player, and three hand lines
    hand_lines = board_lines[hand_row + 1:]
    numbers = []
    tiles = []
    for index in range(0, len(hand_lines), 2):
        numbers.extend(map(int, hand_lines[index].split()))
        tiles.extend(hand_lines[index + 1].split())
    assert numbers == list(range(1, 15))
    expected = sorted(players[0].hand.closed_tiles[:-1]) + [players[0].hand.draw_tile]
    assert tiles == [tile_to_display_str(tile) for tile in expected]

    stream = StringIO()
    display = lan_chat.MatchDisplay(Console(file=stream, width=width),
                                    SimpleNamespace(edit_line=""), {"1": "好牌！"})
    display.output(frame, clear=True)
    layout = stream.getvalue()
    assert "…" not in layout
    assert "14" in layout
    assert "白" in layout


def test_sidebar_reflows_when_terminal_is_resized():
    stream = StringIO()
    console = Console(file=stream, width=160)
    display = lan_chat.MatchDisplay(console, SimpleNamespace(edit_line="12"), {"1": "好牌！"})
    display.output("牌桌\n你的手牌\n  1  14\n  1m 中", clear=True)
    display.set_prompt("出牌：")
    display.notice("阿荣: 好牌！")

    stream.seek(0)
    stream.truncate(0)
    console.width = 60
    display.refresh_input()

    lines = stream.getvalue().splitlines()
    assert cell_len(lines[0].split("╭")[0]) == lan_chat.BOARD_WIDTH + 1
    assert max(map(cell_len, lines)) <= 60
    assert lines[-1] == "出牌：12"
    assert any("1  14" in line for line in lines)
    assert any("1m 中" in line for line in lines)


@pytest.mark.parametrize("terminal_width", [80, 100, 160])
def test_sidebar_moves_right_for_long_discard_pool_then_resets(terminal_width):
    from rich.text import Text

    from mahjong.core.player_state import PlayerState, Wind
    from mahjong.core.tile import Tile
    from mahjong.player.base import build_game_view
    from mahjong.ui.board_layout import compact_discard_width, render_board
    from mahjong.ui.i18n import t
    from mahjong.ui.tile_display import format_discard_pool

    players = [PlayerState(i, f"玩家{i}") for i in range(4)]
    for i, player in enumerate(players):
        player.seat_wind = Wind(i)

    stream = StringIO()
    display = lan_chat.MatchDisplay(Console(file=stream, width=terminal_width),
                                    SimpleNamespace(edit_line="12"), {"1": "好牌！"})

    def render():
        view = build_game_view(0, players, Wind.EAST, 0, 0, 18, [Tile(12)], "東一局")
        width = max(lan_chat.BOARD_WIDTH, compact_discard_width(view))
        frame = lan._render_output(lambda out: render_board(out, view, compact=True), width)
        stream.seek(0)
        stream.truncate(0)
        display.output(frame, clear=True, chat=["阿荣: 好牌！"])
        return width, frame, stream.getvalue().splitlines()

    base, _, before = render()
    assert cell_len(before[0].split("╭")[0]) == base + 1

    river = players[1].hand
    river.discard_pool.extend(Tile(i * 4) for i in range(18))
    river.discard_called.extend([False] * 18)
    river.riichi_discard_index = 5
    wider, frame, after = render()
    assert wider > base
    expected = f"  {t('label.discards')} " + format_discard_pool(
        river.discard_pool, river.discard_called, river.riichi_discard_index, compact=True
    ).plain
    assert expected in Text.from_ansi(frame).plain.splitlines()
    assert cell_len(after[0].split("╭")[0]) == wider + 1
    assert any(line.startswith(expected) for line in after)

    river.discard_pool.clear()
    river.discard_called.clear()
    river.riichi_discard_index = -1
    reset_width, _, reset = render()
    assert reset_width == base
    assert cell_len(reset[0].split("╭")[0]) == base + 1
