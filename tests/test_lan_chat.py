from io import StringIO
from types import SimpleNamespace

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


def test_sidebar_chat_does_not_move_board_or_prompt():
    stream = StringIO()
    console = Console(file=stream, width=160)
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
    assert any("阿荣: 第 19 条消息" in line[126:] for line in after)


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
