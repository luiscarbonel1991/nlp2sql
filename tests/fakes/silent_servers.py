"""Servers that keep a connection open and stop answering (#189).

FakePostgresServer speaks enough of PostgreSQL's protocol for psycopg2: the login, with or
without TLS, and an answer to each query, late or never when the test says so. It needs no
database. Relay stands between a repository and a real server, and stops forwarding when the
test says so, as a pooler or a proxy that hangs does.
"""

import socket
import ssl
import struct
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path

SSL_REQUEST = 80877103
GSS_REQUEST = 80877104
INT4 = 23

# Seconds after which a silent server or relay hangs up, so that a client without a limit
# fails its test instead of hanging the run
HOLD_SECONDS = 15


def _message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


def _text(value: str) -> bytes:
    return value.encode() + b"\0"


def _row(value: int) -> bytes:
    data = str(value).encode()
    return _message(b"D", struct.pack("!HI", 1, len(data)) + data)


def _done(tag: str) -> bytes:
    return _message(b"C", _text(tag))


def server_error(code: str, words: str) -> bytes:
    fields = ((b"S", "ERROR"), (b"C", code), (b"M", words))
    return _message(b"E", b"".join(field + _text(value) for field, value in fields) + b"\0")


STATEMENT_TIMEOUT = server_error("57014", "canceling statement due to statement timeout")


class FakePostgresServer:
    """A PostgreSQL server on a local port whose queries all return ``rows`` integers, 1 for the first.

    ``silent_on``: a statement that holds this text is never answered, nor is anything after it.
    ``delays``: seconds to wait before the answer to a statement that holds the text.
    ``errors``: the message sent in place of the rows of a statement that holds the text.
    ``seconds_per_row``: the wait before each row, as on a slow link.
    """

    def __init__(self, certificate: Path | None = None) -> None:
        self.silent_on: str | None = None
        self.delays: dict[str, float] = {}
        self.errors: dict[str, bytes] = {}
        self.rows = 1
        self.column = "n"
        self.seconds_per_row = 0.0
        self.statements: list[str] = []
        # Connections that signed in, and those of them whose client has gone
        self.opened = 0
        self.closed = 0
        self._tls: ssl.SSLContext | None = None
        if certificate is not None:
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._tls.load_cert_chain(certificate)
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, scheme: str = "postgresql", parameters: str = "") -> str:
        return f"{scheme}://reader:s3cret@127.0.0.1:{self.port}/shop{parameters}"

    def stop(self) -> None:
        # shutdown() too: on Linux, close() alone leaves accept() waiting
        with suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        try:
            client = self._sign_in(client)
            self.opened += 1
            try:
                self._answer_queries(client)
            finally:
                self.closed += 1
        except (OSError, EOFError):
            pass  # The client has gone
        finally:
            client.close()

    def _sign_in(self, client: socket.socket) -> socket.socket:
        while True:
            length = struct.unpack("!I", _read(client, 4))[0]
            code = struct.unpack("!I", _read(client, length - 4)[:4])[0]
            if code == SSL_REQUEST and self._tls is not None:
                client.sendall(b"S")
                client = self._tls.wrap_socket(client, server_side=True)
            elif code in (SSL_REQUEST, GSS_REQUEST):
                client.sendall(b"N")
            else:
                break
        settings = {"server_version": "16.0", "client_encoding": "UTF8", "DateStyle": "ISO, MDY"}
        settings |= {"standard_conforming_strings": "on", "integer_datetimes": "on"}
        client.sendall(
            _message(b"R", struct.pack("!I", 0))
            + b"".join(_message(b"S", _text(name) + _text(value)) for name, value in settings.items())
            + _message(b"K", struct.pack("!II", 1, 1))
            + _message(b"Z", b"I")
        )
        return client

    def _answer_queries(self, client: socket.socket) -> None:
        while True:
            kind, length = struct.unpack("!cI", _read(client, 5))
            body = _read(client, length - 4)
            if kind != b"Q":
                return
            sql = body.rstrip(b"\0").decode()
            self.statements.append(sql)
            if self.silent_on is not None and self.silent_on in sql:
                # Until the client gives the connection up
                client.settimeout(HOLD_SECONDS)
                while client.recv(65536):
                    pass
                return
            time.sleep(sum(seconds for text, seconds in self.delays.items() if text in sql))
            for part in self._answer(sql):
                client.sendall(part)
            client.sendall(_message(b"Z", b"T"))

    def _answer(self, sql: str) -> Iterable[bytes]:
        while sql.startswith("SET ") and "; " in sql:
            yield _done("SET")
            sql = sql.split("; ", 1)[1]
        for text, error in self.errors.items():
            if text in sql:
                yield error
                return
        first = sql.split(None, 1)[0].upper()
        if first in ("SET", "BEGIN", "DECLARE"):
            yield _done("DECLARE CURSOR" if first == "DECLARE" else first)
            return
        yield _message(
            b"T", struct.pack("!H", 1) + _text(self.column) + struct.pack("!IHIHIH", 0, 0, INT4, 4, 0xFFFFFFFF, 0)
        )
        for number in range(1, self.rows + 1):
            time.sleep(self.seconds_per_row)
            yield _row(number)
        yield _done(f"SELECT {self.rows}")


def _read(client: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        part = client.recv(size - len(data))
        if not part:
            raise EOFError
        data += part
    return data


class Relay:
    """A TCP relay to ``host:port`` that forwards nothing while ``silent`` is set.

    The connections stay open, and packets are still acknowledged: neither the client nor its
    system can see that nobody answers. ``bytes_per_second`` makes the way from the server slow.
    """

    def __init__(self, host: str, port: int) -> None:
        self._server = (host, port)
        self.silent = threading.Event()
        self.bytes_per_second = 0
        self._stopped = False
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self) -> None:
        self._stopped = True
        with suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()

    def silent_after_login(self, connect: Callable[..., object]) -> Callable[..., object]:
        """``connect``, a repository's _get_connection, on a relay that goes silent once it returns."""

        def connected(*args: object, **kwargs: object) -> object:
            self.silent.clear()
            connection = connect(*args, **kwargs)
            self.silent.set()
            return connection

        return connected

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            server = socket.create_connection(self._server)
            for source, target, slow in ((client, server, False), (server, client, True)):
                threading.Thread(target=self._forward, args=(source, target, slow), daemon=True).start()

    def _forward(self, source: socket.socket, target: socket.socket, slow: bool) -> None:
        with suppress(OSError):
            while data := source.recv(16384):
                hangs_up = time.monotonic() + HOLD_SECONDS
                while self.silent.is_set() and not self._stopped:
                    if time.monotonic() > hangs_up:
                        raise TimeoutError
                    time.sleep(0.02)
                if slow and self.bytes_per_second:
                    time.sleep(len(data) / self.bytes_per_second)
                target.sendall(data)
        # Closes both ways: the other thread's recv() ends too
        for end in (source, target):
            with suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
            end.close()
