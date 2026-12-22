"""A TCP relay in front of a test server, for fault injection inside the tests.

Modes (set at any time with `relay.mode = ...`):

* "forward": bytes pass both ways.
* "refuse": nothing listens on the relay's port (connections are refused).
* "cut": every open connection is closed, and each new one at once.
* "silent": connections are accepted, and nothing passes either way any more.
* "fatal:CODE": a new connection gets PostgreSQL's FATAL error CODE (57P03 starting up,
  53300 too many connections) after its startup message, and is closed.

`turns` counts the client's turns: the times it sends after the server has answered, which
are its round trips to the server.
"""

import socket
import struct
import threading
import time

MESSAGES = {
    "57P03": "the database system is starting up",
    "53300": "sorry, too many clients already",
}


def error_response(code):
    fields = b"".join(
        tag + value.encode() + b"\0"
        for tag, value in (
            (b"S", "FATAL"),
            (b"V", "FATAL"),
            (b"C", code),
            (b"M", MESSAGES.get(code, "injected fault")),
        )
    )
    body = fields + b"\0"
    return b"E" + struct.pack("!i", len(body) + 4) + body


class Relay:  # pylint: disable=too-many-instance-attributes
    def __init__(self, target_host, target_port, mode="forward"):
        self.target = (target_host, int(target_port))
        self._mode = mode
        self.lock = threading.Lock()
        self.connections = []  # (client, server) socket pairs
        self.turns = 0
        self.accepted = 0
        self.closed = False
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.listener = None
        if mode != "refuse":
            self._listen()
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    # ---------------------------------------------------------------- control

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, value):
        with self.lock:
            self._mode = value
            pairs = list(self.connections) if value in ("cut", "refuse") else []
            if value == "refuse" and self.listener is not None:
                self.listener.close()
                self.listener = None
            elif value != "refuse" and self.listener is None:
                self._listen()
        for pair in pairs:
            self._close_pair(pair)

    def reset_count(self):
        with self.lock:
            self.turns = 0

    def close(self):
        self.closed = True
        self.mode = "cut"
        with self.lock:
            if self.listener is not None:
                self.listener.close()
                self.listener = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ---------------------------------------------------------------- internals

    def _listen(self):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(64)
        listener.settimeout(0.05)
        self.listener = listener

    def _accept_loop(self):
        while not self.closed:
            listener = self.listener
            if listener is None:
                time.sleep(0.02)
                continue
            try:
                client, _ = listener.accept()
            except (socket.timeout, OSError):
                continue
            client.settimeout(None)
            self.accepted += 1
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        mode = self._mode
        if mode in ("cut", "refuse"):
            client.close()
            return
        if mode == "silent":
            with self.lock:
                self.connections.append((client, None))
            return  # never answered; closed by a later cut or close()
        if mode.startswith("fatal:"):
            try:
                self._read_startup(client)
                client.sendall(error_response(mode.split(":", 1)[1]))
            except OSError:
                pass
            client.close()
            return
        try:
            server = socket.create_connection(self.target, timeout=5)
        except OSError:
            client.close()
            return
        server.settimeout(None)
        pair = (client, server)
        with self.lock:
            self.connections.append(pair)
        state = {"last": None}
        threading.Thread(
            target=self._pump, args=(client, server, pair, "c2s", state), daemon=True
        ).start()
        threading.Thread(
            target=self._pump, args=(server, client, pair, "s2c", state), daemon=True
        ).start()

    @staticmethod
    def _read_startup(client):
        client.settimeout(5)
        header = b""
        while len(header) < 4:
            chunk = client.recv(4 - len(header))
            if not chunk:
                return
            header += chunk
        (length,) = struct.unpack("!i", header)
        remaining = length - 4
        while remaining > 0:
            chunk = client.recv(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def _pump(self, source, dest, pair, direction, state):
        while True:
            try:
                data = source.recv(65536)
            except OSError:
                data = b""
            if not data:
                break
            while self._mode == "silent":
                time.sleep(0.01)  # hold the bytes: the peer sees no answer
            if self._mode in ("cut", "refuse") or self.closed:
                break
            with self.lock:
                if direction == "c2s" and state["last"] != "c2s":
                    self.turns += 1
                state["last"] = direction
            try:
                dest.sendall(data)
            except OSError:
                break
        self._close_pair(pair)

    def _close_pair(self, pair):
        with self.lock:
            if pair in self.connections:
                self.connections.remove(pair)
        for sock in pair:
            if sock is None:
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
