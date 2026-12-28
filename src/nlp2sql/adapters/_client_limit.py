"""Stop waiting for a PostgreSQL or Redshift server that does not answer (#189).

statement_timeout is applied by the server, so it ends nothing when the server, or a pooler
or a proxy in front of it, keeps the connection open and says nothing. libpq has no limit for
that wait: keepalives and tcp_user_timeout act only when packets are not acknowledged. Here a
thread shuts the connection's socket down when the client's own limit passes, and the driver's
wait ends with an error, on a client cursor or a named one, with or without SSL.

psycopg2 offers two other ways. Its wait callback is one for the whole process, so it would
change the application's own connections, which could no longer COPY. Its asynchronous
connections have no named cursors and no set_session().
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import psycopg2

from ..core.statement_timeout import schema_not_answered_error
from ..exceptions import SchemaException
from ._timeouts import SchemaLimit, client_timeout

if TYPE_CHECKING:
    from psycopg2.extensions import connection


class ServerNotAnsweringError(Exception):
    """The client stopped waiting for the server's answer after ``waited_seconds``."""

    def __init__(self, waited_seconds: float) -> None:
        super().__init__(f"the server did not finish its answer in {waited_seconds} s")
        self.waited_seconds = waited_seconds


def no_limit() -> None:
    """What client_limit() yields without a limit: there is nothing to start again."""


@contextmanager
def client_limit(conn: connection, seconds: float | None) -> Iterator[Callable[[], None]]:
    """Give up a statement on ``conn`` whose whole answer takes more than ``seconds``.

    Yields a function that starts the limit again, to call before each further statement: the
    time counts from there, whether or not a part of the answer arrives. ``seconds`` None sets
    no limit. Enter it on an open connection and leave it before the connection is closed; a
    connection that was given up can only be closed.

    Raises:
        ServerNotAnsweringError: The limit passed, in place of the driver's error, which says that
            the server closed the connection. An error that the server sent is kept.
    """
    if seconds is None:
        yield no_limit
        return
    watch = _Watch(conn, seconds)
    try:
        yield watch.restart
    except psycopg2.Error as e:
        if watch.stop() and e.pgcode is None:
            raise ServerNotAnsweringError(seconds) from e
        raise
    finally:
        watch.stop()


@contextmanager
def schema_read_limit(conn: connection, limit: SchemaLimit) -> Iterator[Callable[[], None]]:
    """client_limit() for a schema read that the server stops at ``limit``.

    Raises:
        SchemaException: The server did not answer; the message names the limit.
    """
    try:
        with client_limit(conn, client_timeout(limit.seconds)) as restart:
            yield restart
    except ServerNotAnsweringError as e:
        raise SchemaException(schema_not_answered_error(limit.seconds, limit.name, e.waited_seconds)) from e


class _Watch:
    """A thread that shuts the socket of ``conn`` down unless stop() comes within ``seconds``."""

    def __init__(self, conn: connection, seconds: float) -> None:
        self._seconds = seconds
        self._deadline = time.monotonic() + seconds
        self._changed = threading.Condition()
        self._stopped = False
        self._fired = False
        # A duplicate of its own: once the connection closes, its descriptor's number goes to
        # the next one the process opens. fromfd() also duplicates a socket on Windows, and
        # shutdown() works on a Unix socket whatever family it is opened with
        self._socket = socket.fromfd(conn.fileno(), socket.AF_INET, socket.SOCK_STREAM)
        # A daemon only when the thread that waits is one: neither keeps a program from ending
        self._thread = threading.Thread(target=self._run, name="nlp2sql-client-limit")
        try:
            self._thread.start()
        except BaseException:
            self._socket.close()
            raise

    def _run(self) -> None:
        with self._changed:
            while not self._stopped:
                left = self._deadline - time.monotonic()
                if left <= 0:
                    self._fired = True
                    # Not connected any more: the driver's wait has ended by itself
                    with suppress(OSError):
                        self._socket.shutdown(socket.SHUT_RDWR)
                    return
                # A longer wait is an OverflowError: TIMEOUT_MAX is 49 days on Windows
                self._changed.wait(min(left, threading.TIMEOUT_MAX))

    def restart(self) -> None:
        # The thread is not woken: it looks at the deadline when the earlier one passes
        with self._changed:
            self._deadline = time.monotonic() + self._seconds

    def stop(self) -> bool:
        """End the thread and close its socket; whether the limit passed. It can be called twice."""
        with self._changed:
            self._stopped = True
            self._changed.notify()
        self._thread.join()
        self._socket.close()
        return self._fired
