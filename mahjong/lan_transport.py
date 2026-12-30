"""Framing and terminal input for the LAN event loops."""

import json
import select
import socket
import sys

PACKET_LIMIT = 65536
NETWORK_TIMEOUT = 3


class Connection:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.sock.close()

    def send(self, kind, **fields):
        data = json.dumps({"kind": kind, **fields}, ensure_ascii=False).encode("utf-8")
        if len(data) >= PACKET_LIMIT:
            raise ConnectionError("LAN packet too large")
        self.sock.sendall(data + b"\n")

    def read_ready(self):
        """Consume one readable socket chunk and return the completed packets."""
        chunk = self.sock.recv(8192)
        if not chunk:
            raise ConnectionError("LAN connection closed")
        self.buffer.extend(chunk)
        packets = []
        while (end := self.buffer.find(b"\n")) >= 0:
            if end >= PACKET_LIMIT:
                raise ConnectionError("LAN packet too large")
            data = bytes(self.buffer[:end])
            del self.buffer[:end + 1]
            try:
                packet = json.loads(data)
            except (ValueError, RecursionError) as exc:
                raise ConnectionError("Invalid LAN packet") from exc
            if not isinstance(packet, dict) or not isinstance(packet.get("kind"), str):
                raise ConnectionError("Invalid LAN packet")
            packets.append(packet)
        if len(self.buffer) >= PACKET_LIMIT:
            raise ConnectionError("LAN packet too large")
        return packets


class TerminalInput:
    """Read submitted lines without a background stdin reader."""

    def __init__(self, console):
        self.console = console
        self.windows_line = ""
        self.skip_windows_key = False

    def poll(self):
        if sys.platform == "win32":
            if not sys.stdin.isatty():
                return self.console.input()
            return self._poll_windows()
        if select.select([sys.stdin], [], [], 0)[0]:
            return self.console.input()
        return None

    def _poll_windows(self):
        import msvcrt

        while msvcrt.kbhit():
            char = msvcrt.getwch()
            if self.skip_windows_key:
                self.skip_windows_key = False
            elif char in ("\0", "\xe0"):
                self.skip_windows_key = True
            elif char == "\r":
                line, self.windows_line = self.windows_line, ""
                self.console.print()
                return line
            elif char == "\x1a":
                raise EOFError
            elif char == "\b":
                if self.windows_line:
                    self.windows_line = self.windows_line[:-1]
                    msvcrt.putwch("\b")
                    msvcrt.putwch(" ")
                    msvcrt.putwch("\b")
            elif char.isprintable():
                self.windows_line += char
                msvcrt.putwch(char)
        return None


def connect(address, port):
    sock = socket.create_connection((address, port), NETWORK_TIMEOUT)
    return Connection(sock)
