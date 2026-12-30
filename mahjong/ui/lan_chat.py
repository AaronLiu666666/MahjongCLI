"""Local quick replies and a stable, side-by-side LAN match display."""

import json
from collections import deque
from pathlib import Path

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from mahjong.ui.i18n import t

QUICK_CHAT_FILE = Path.home() / ".riichi-s" / "quick-chat.json"
CHAT_LIMIT = 180
SLOTS = tuple(str(i) for i in range(1, 10))
BOARD_WIDTH = 44
MIN_CHAT_WIDTH = 15
MAX_CHAT_WIDTH = 24
SIDEBAR_MIN_WIDTH = BOARD_WIDTH + MIN_CHAT_WIDTH + 1


def load_quick_chat():
    replies = {str(i): t(f"lan.quick_{i}") for i in range(1, 4)}
    try:
        stored = json.loads(QUICK_CHAT_FILE.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            for slot, message in stored.items():
                if slot in SLOTS and isinstance(message, str) and valid_reply(message):
                    replies[slot] = message
    except (OSError, ValueError):
        pass
    return replies


def valid_reply(message):
    return 0 < len(message) <= CHAT_LIMIT and message.isprintable()


def configure_quick_chat(console):
    replies = load_quick_chat()
    while True:
        console.print(t("lan.quick_settings"), style="bold")
        for slot in SLOTS:
            console.print(Text(f"  /{slot}  {replies.get(slot, t('lan.quick_unset'))}"))
        console.print(t("lan.quick_select"))
        slot = console.input("> ").strip()
        if slot == "0" or not slot:
            return
        if slot not in SLOTS:
            continue
        message = console.input(t("lan.quick_edit", slot=slot) + " ").strip()
        if not message:
            continue
        if message == "-":
            replies.pop(slot, None)
            if slot in ("1", "2", "3"):
                replies[slot] = t(f"lan.quick_{slot}")
        elif valid_reply(message):
            replies[slot] = message
        else:
            console.print(t("prompt.invalid_input"))
            continue
        try:
            QUICK_CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
            QUICK_CHAT_FILE.write_text(json.dumps(replies, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            console.print(t("lan.quick_saved"))
        except OSError as exc:
            console.print(Text(str(exc), style="red"))


def chat_command(line, replies):
    if line.startswith("/"):
        message = line[1:].strip()
        return replies.get(message, message)
    return None


def board_width(width):
    return min(width, BOARD_WIDTH)


class MatchDisplay:
    """Keep the board and chat independent so incoming messages never append to it."""

    def __init__(self, console, terminal, replies):
        self.console = console
        self.terminal = terminal
        self.replies = replies
        self.frame = ""
        self.messages = deque(maxlen=32)
        self.prompt = ""
        self.active = False
        self.last_line = ""
        self.last_width = console.width

    def close(self):
        if self.active and self.console.is_terminal:
            self.terminal.stop_editing()
        self.active = False

    def output(self, text, clear=False, chat=()):
        if clear:
            if not self.active and self.console.is_terminal:
                self.terminal.start_editing()
            self.active = True
            self.frame = text
            self.prompt = ""
            self.messages.clear()
            self.messages.extend(chat)
        else:
            self.frame += text
        if self.active:
            self.redraw()
        elif text:
            self.console.print(Text.from_ansi(text), end="" if text.endswith("\n") else "\n")

    def notice(self, text):
        self.messages.append(text)
        if self.active:
            self.redraw()
        else:
            self.console.print(Text(f"  {text}", style="cyan"))

    def set_prompt(self, prompt):
        self.prompt = prompt
        if self.active:
            self.redraw()
        elif prompt:
            self.console.print(Text(prompt))

    def refresh_input(self):
        if self.active and (self.last_line != getattr(self.terminal, "edit_line", "")
                            or self.last_width != self.console.width):
            self.redraw()

    def redraw(self):
        width = self.console.width
        self.last_width = width
        board = Text.from_ansi(self.frame.rstrip("\n"))
        # The host sends complete discard rows. Move the sidebar only as far
        # as the longest rendered board line actually needs.
        longest_line = max((line.cell_len for line in board.split("\n")), default=0)
        left = max(board_width(width), longest_line)
        side_by_side = width >= left + MIN_CHAT_WIDTH + 1
        chat_width = min(MAX_CHAT_WIDTH, width - left - 1) if side_by_side else min(width, left)
        history_height = 7 if side_by_side else 5
        history_lines = []
        for message in self.messages:
            history_lines.extend(Text(message, style="cyan").wrap(self.console, max(1, chat_width - 2)))
        history = Panel(Group(*history_lines[-(history_height - 2):]),
                        title=t("lan.chat_title"), height=history_height,
                        width=chat_width, border_style="cyan", padding=0)
        quick = Text(t("lan.chat_compact_help"), style="dim")
        for slot, reply in sorted(self.replies.items()):
            # A single line per slot keeps the sidebar height stable.
            line = Text(f"/{slot} {reply}")
            line.truncate(max(1, chat_width - 2), overflow="ellipsis")
            quick.append("\n")
            quick.append_text(line)
        chat = Group(history, Panel(quick, width=chat_width, title=t("lan.quick_title"),
                                    border_style="dim", padding=0))
        if side_by_side:
            layout = Table.grid(padding=0)
            layout.width = left + 1 + chat_width
            layout.add_column(width=left, no_wrap=True)
            layout.add_column(width=1)
            layout.add_column(width=chat_width, no_wrap=True)
            layout.add_row(board, "", chat)
        else:
            layout = Group(chat, board)

        self.console.clear()
        self.console.print(layout)
        self.last_line = getattr(self.terminal, "edit_line", "")
        self.console.print(Text((self.prompt or "> ") + self.last_line), end="")
