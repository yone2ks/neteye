"""Shared pool of device sessions.

Safety rule: a session stays in the pool only while it sits at a normal CLI
prompt. Three things keep that true:

* Each pooled session has its own lock, held from checkout until the command
  returns, so one request never writes into a session another request is
  still using (for example while a ``reload`` waits at ``[confirm]``).
* If the driver call raises (a timeout included), the session is removed and
  its socket is closed without sending anything. A polite close would type
  ``exit`` or Enter into whatever prompt the device is showing.
* Sessions in use are never closed by LRU eviction or by the admin page.

The pool-wide lock only guards the dictionary; it is never held during
network I/O.

Before a session is reused, whether it is alive is checked with an SSH-level
request that never reaches the CLI (see ``ssh_alive``). Telnet sessions,
napalm API drivers and devices that do not answer that request fall back to
sending Enter to the CLI, which is safe only because of the rule above.
The same rule covers netmiko's own Enter before each command (its
send_command looks for the prompt first) and napalm getters over netmiko.
A session checked or used within RECENTLY_VERIFIED_SECONDS is reused
without a check; if it died in that window, the next command fails and the
session is dropped.
"""

import contextlib
import logging
import socket
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from ssh2.exceptions import SocketRecvError

from neteye.lib.connection_pool import ssh_alive

logger = logging.getLogger(__name__)

DEFAULT_POOL_SIZE = 50
# Default for the CONNECTION_POOL_IS_ALIVE_TIMEOUT setting: seconds to wait
# for a pooled session to answer the check made before it is reused.
DEFAULT_IS_ALIVE_TIMEOUT = 2
# A session that passed a check or finished a command this recently is
# trusted without another check. It must be at least
# LIBSSH2_MIN_GAP_SECONDS so that two libssh2 checks are never sent closer
# together than libssh2 allows. (A session that failed a check is the
# exception: checked again within the gap, libssh2 may send nothing and the
# check fails again, which only confirms it is dropped.)
RECENTLY_VERIFIED_SECONDS = ssh_alive.LIBSSH2_MIN_GAP_SECONDS + 0.5


class ConnectionBusyError(Exception):
    """Another request is still using the session for this device."""


class ConnectionKey(NamedTuple):
    ip_address: str
    driver_type: str


class ConnectionAdaptor():
    connection: object
    driver_type: str

    def __init__(self, connection, driver_type, is_alive_timeout=DEFAULT_IS_ALIVE_TIMEOUT):
        self.connection = connection
        self.driver_type = driver_type
        self.is_alive_timeout = is_alive_timeout
        self.uses_ssh_check = False
        self.last_verified = 0.0

    def choose_alive_check(self):
        """Pick the check for a new session: SSH request if the device answers it."""
        result = ssh_alive.is_alive(self.connection, self.driver_type, self.is_alive_timeout)
        self.uses_ssh_check = result is True
        if result is False:
            logger.info(
                "%s session does not answer SSH keepalive requests; checking it through the CLI",
                self.driver_type,
            )
        self.mark_verified()  # it has just connected

    def mark_verified(self):
        self.last_verified = time.monotonic()

    def is_alive(self):
        if time.monotonic() - self.last_verified < RECENTLY_VERIFIED_SECONDS:
            return True
        alive = self._check_ssh() if self.uses_ssh_check else self._check_cli()
        if alive:
            self.mark_verified()
        return alive

    def _check_ssh(self):
        return ssh_alive.is_alive(self.connection, self.driver_type, self.is_alive_timeout) is True

    def _check_cli(self):  # netmiko/scrapli/napalm's own is_alive does not reach the device
        try:
            if self.driver_type == "napalm":
                device = getattr(self.connection, "device", None)
                if hasattr(device, "send_command"):  # napalm over netmiko
                    device.send_command('\n', read_timeout=self.is_alive_timeout)
                else:
                    self.connection.cli(['\n'])
            elif self.driver_type == "scrapli":
                self.connection.send_command('\n', timeout_ops=self.is_alive_timeout)
            else:
                self.connection.send_command('\n', read_timeout=self.is_alive_timeout)
            return True
        except Exception:  # any failure means the session cannot be trusted
            return False

    def close(self):
        """Log out politely. Only for a session known to be at a prompt."""
        if self.driver_type == "napalm":
            self.connection.close()
        elif self.driver_type == "scrapli":
            try:
                self.connection.close()
            except SocketRecvError:
                self.connection.transport.close()
                self.connection.channel.close()
        else:
            self.connection.disconnect()

    def abort(self):
        """Drop the session without sending anything to the device.

        Used when the session may be waiting at a prompt such as ``[confirm]``:
        netmiko's disconnect() types ``exit`` and scrapli's close() types its
        on_close commands, either of which could answer that prompt.
        """
        try:
            if self.driver_type == "scrapli":
                _abort_scrapli(self.connection)
            elif self.driver_type == "napalm":
                _abort_napalm(self.connection)
            else:
                _abort_netmiko(self.connection)
        except Exception:
            logger.exception("Error while aborting %s session", self.driver_type)


def _abort_scrapli(conn):
    # shutdown() ends the TCP connection without sending SSH or telnet data
    # and wakes a thread blocked in recv(). The file descriptor is left for
    # garbage collection: closing it here would let a new connection reuse
    # the number while the old libssh2 session can still write to it.
    sock_wrapper = getattr(conn.transport, "socket", None)
    raw_sock = getattr(sock_wrapper, "sock", None)
    if raw_sock is not None:
        try:
            raw_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already disconnected


def _abort_netmiko(conn):
    remote_conn = getattr(conn, "remote_conn", None)
    get_transport = getattr(remote_conn, "get_transport", None)
    if get_transport is not None:  # SSH: paramiko Transport.close() sends no data
        transport = get_transport()
        if transport is not None:
            transport.close()
    elif remote_conn is not None:  # telnet / serial
        remote_conn.close()


def _abort_napalm(conn):
    device = getattr(conn, "device", None)
    if device is not None and hasattr(device, "remote_conn"):
        _abort_netmiko(device)  # ios / nxos_ssh run over netmiko
    else:
        # API drivers (eos/nxos over HTTPS, junos over NETCONF, iosxr XML):
        # their close() may send protocol messages but there is no CLI
        # prompt to answer.
        conn.close()


def checkout_timeouts_from_settings(settings):
    """How long a request waits for a session another request is using.

    The other request holds the session for at most: a failed alive
    check, connecting, the check on the new session and one command with
    the default timeout. A longer command (e.g. a ping with many probes)
    makes later requests get ConnectionBusyError instead of waiting for it.
    """
    checks = 2 * settings.CONNECTION_POOL_IS_ALIVE_TIMEOUT
    return {
        "scrapli": settings.SCRAPLI_TIMEOUT_SOCKET + settings.SCRAPLI_TIMEOUT_TRANSPORT
        + checks + settings.SCRAPLI_TIMEOUT_OPS,
        "netmiko": settings.NETMIKO_CONN_TIMEOUT + settings.NETMIKO_AUTH_TIMEOUT
        + settings.NETMIKO_BANNER_TIMEOUT + checks + settings.NETMIKO_READ_TIMEOUT,
        "napalm": settings.NAPALM_TIMEOUT + checks + settings.NAPALM_TIMEOUT,
    }


@dataclass(eq=False)
class PoolEntry:
    """One pooled session. Whoever holds ``lock`` owns the session."""
    adaptor: Optional[ConnectionAdaptor] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    removed: bool = False  # deleted while in use; the owner disposes of it


class ConnectionPool:
    def __init__(self, pool_size=DEFAULT_POOL_SIZE, checkout_timeouts=None, default_checkout_timeout=30,
                 is_alive_timeout=DEFAULT_IS_ALIVE_TIMEOUT):
        # checkout_timeouts: {driver_type: seconds} a request waits for a
        # session another request is using before ConnectionBusyError.
        # is_alive_timeout: seconds a pooled session may take to answer the
        # check made before it is reused.
        self.is_alive_timeout = is_alive_timeout
        self.pool = OrderedDict()
        self.pool_size = pool_size
        self.checkout_timeouts = dict(checkout_timeouts or {})
        self.default_checkout_timeout = default_checkout_timeout
        self._lock = threading.Lock()

    @staticmethod
    def _key(node, driver_type):
        return ConnectionKey(ip_address=node.ip_address, driver_type=driver_type)

    def _get_or_create_entry(self, key):
        with self._lock:
            entry = self.pool.get(key)
            if entry is None:
                entry = PoolEntry()
                self.pool[key] = entry
            self.pool.move_to_end(key)
            return entry

    def _is_current(self, key, entry):
        with self._lock:
            return self.pool.get(key) is entry and not entry.removed

    def _remove(self, key, entry):
        with self._lock:
            if self.pool.get(key) is entry:
                del self.pool[key]

    def _evict_over_capacity(self):
        """Log out of idle sessions beyond pool_size, oldest first. Busy ones are skipped."""
        with self._lock:
            candidates = list(self.pool.items())
            excess = len(candidates) - self.pool_size
        for key, entry in candidates:
            if excess <= 0:
                break
            if not entry.lock.acquire(blocking=False):
                continue  # in use: never touch a session someone else owns
            try:
                with self._lock:
                    if self.pool.get(key) is not entry or len(self.pool) <= self.pool_size:
                        continue
                    del self.pool[key]
                excess -= 1
                adaptor, entry.adaptor = entry.adaptor, None
                if adaptor is not None:
                    logger.info("Closing idle session %s (pool full)", key)
                    try:
                        adaptor.close()
                    except Exception:
                        logger.exception("Error closing evicted session %s", key)
            finally:
                entry.lock.release()

    @contextlib.contextmanager
    def connection(self, node, driver_type):
        """Check out the session for (node, driver_type) for one command.

        Usage::

            with connection_pool.connection(node, "scrapli") as conn:
                result = conn.send_command(command)

        The session is locked for the whole block. Keep only the driver call
        inside it. If the block raises, the session is dropped without
        sending anything and the exception propagates; the command is never
        retried, because it may already have reached the device.
        """
        key = self._key(node, driver_type)
        while True:
            entry = self._get_or_create_entry(key)
            wait = self.checkout_timeouts.get(driver_type, self.default_checkout_timeout)
            if not entry.lock.acquire(timeout=wait):
                raise ConnectionBusyError(
                    f"{node.ip_address} ({driver_type}) is busy with another request; try again later"
                )
            if self._is_current(key, entry):
                break
            entry.lock.release()  # removed while we waited; take the new entry

        try:
            try:
                if entry.adaptor is not None and not entry.adaptor.is_alive():
                    logger.info("Session %s failed its alive check; reconnecting", key)
                    self._discard(entry)
                if entry.removed:
                    raise ConnectionBusyError(
                        f"The {driver_type} session to {node.ip_address} was deleted; try again"
                    )
                if entry.adaptor is None:
                    entry.adaptor = ConnectionAdaptor(
                        connection=node.gen_connection(driver_type), driver_type=driver_type,
                        is_alive_timeout=self.is_alive_timeout,
                    )
                    entry.adaptor.choose_alive_check()
                if entry.removed:
                    raise ConnectionBusyError(
                        f"The {driver_type} session to {node.ip_address} was deleted; try again"
                    )
            except BaseException:
                self._remove(key, entry)
                self._discard(entry)
                raise

            try:
                yield entry.adaptor.connection
            except BaseException as err:
                logger.warning(
                    "Dropping session %s without logout after %s", key, type(err).__name__
                )
                self._remove(key, entry)
                self._discard(entry)
                raise
            entry.adaptor.mark_verified()
            if entry.removed:
                self._discard(entry)  # deleted from the admin page while in use
        finally:
            entry.lock.release()

        self._evict_over_capacity()

    @staticmethod
    def _discard(entry):
        """Abort the entry's session. Caller must own the entry lock."""
        adaptor, entry.adaptor = entry.adaptor, None
        if adaptor is not None:
            adaptor.abort()

    def delete_connection(self, node, driver_type):
        """Remove a session. An idle one is logged out; a busy one is cut off."""
        key = self._key(node, driver_type)
        with self._lock:
            entry = self.pool.pop(key, None)
            if entry is None:
                return
            entry.removed = True
        if entry.lock.acquire(blocking=False):
            try:
                adaptor, entry.adaptor = entry.adaptor, None
                if adaptor is not None:
                    adaptor.close()
            finally:
                entry.lock.release()
            return
        # Busy: interrupt the command without sending anything. The owner
        # sees ``removed`` and disposes of the session when it finishes.
        adaptor = entry.adaptor
        logger.warning("Deleting busy session %s without logout", key)
        if adaptor is not None:
            adaptor.abort()

    def recreate_connection(self, node, driver_type):
        """Replace an idle session with a fresh one. Refuses a busy session."""
        key = self._key(node, driver_type)
        with self._lock:
            entry = self.pool.get(key)
        if entry is not None:
            if not entry.lock.acquire(blocking=False):
                raise ConnectionBusyError(f"{node.ip_address} ({driver_type}) is in use; try again later")
            try:
                with self._lock:
                    if self.pool.get(key) is entry:
                        del self.pool[key]
                adaptor, entry.adaptor = entry.adaptor, None
                if adaptor is not None:
                    adaptor.close()
            finally:
                entry.lock.release()
        with self.connection(node, driver_type):
            pass

    def exists(self, node, driver_type):
        with self._lock:
            entry = self.pool.get(self._key(node, driver_type))
            return entry is not None and entry.adaptor is not None

    def snapshot(self):
        """List of (key, is_alive) for the admin page.

        A session in use is reported alive without touching it: its command
        is running, and if the command fails the session leaves the pool. An
        idle session is checked while holding its lock, so the check never
        lands in a session another request is using.
        """
        with self._lock:
            entries = list(self.pool.items())
        rows = []
        for key, entry in entries:
            if not entry.lock.acquire(blocking=False):
                if entry.adaptor is not None:
                    rows.append((key, True))
                continue
            try:
                if entry.adaptor is not None:
                    rows.append((key, entry.adaptor.is_alive()))
            finally:
                entry.lock.release()
        return rows

    def size(self):
        with self._lock:
            return len(self.pool)
