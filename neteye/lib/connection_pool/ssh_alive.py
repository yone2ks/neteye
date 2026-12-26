"""Check whether a pooled SSH session is alive without typing into its CLI.

The check sends an SSH global request with want_reply set
(``keepalive@openssh.com`` through paramiko, ``keepalive@libssh2.org``
through libssh2, which picks its own name). The request is handled by the
device's SSH server, never by its CLI, and RFC 4254 requires a reply
(REQUEST_FAILURE when unsupported), so any reply proves the path and the device are alive, while nothing is
typed into whatever prompt the CLI shows.

This module is the only place that reaches into scrapli's, netmiko's and
paramiko's internals. Each function returns ``True`` (a reply arrived),
``False`` (no reply, or the connection is gone) or ``None`` (this session
cannot be checked this way, e.g. telnet).
"""

import logging
import selectors
import threading
import weakref
from typing import Optional

logger = logging.getLogger(__name__)

# --- paramiko (netmiko, napalm over netmiko) ---
# Request name sent through paramiko. libssh2 does not take a name: it
# always sends ``keepalive@libssh2.org``. Devices answer any unknown name.
_PARAMIKO_REQUEST_NAME = "keepalive@openssh.com"

# Requests still waiting for a reply, per paramiko transport.
_paramiko_pending_requests = weakref.WeakKeyDictionary()

# --- libssh2 (scrapli's ssh2 transport) ---
# Seconds libssh2 must wait between two keepalives. It sends one only when
# its own whole-second clock says this many seconds have passed since the
# previous one, and does not report whether it sent.
_LIBSSH2_KEEPALIVE_INTERVAL = 1
# A keepalive sent at least this many seconds after the previous one is
# always sent, whatever the whole-second clock rounding.
LIBSSH2_MIN_GAP_SECONDS = 2.0

# Reads of idle output per check, so a device printing without end (e.g.
# debug output on the terminal) cannot hold the session lock forever.
_LIBSSH2_MAX_IDLE_READS = 64


def is_alive(connection, driver_type: str, timeout: float) -> Optional[bool]:
    """Check a scrapli, netmiko or napalm connection."""
    if driver_type == "scrapli":
        return _check_scrapli(connection, timeout)
    if driver_type == "napalm":
        device = getattr(connection, "device", None)
        if device is None or not hasattr(device, "remote_conn"):
            return None  # API drivers (HTTPS, NETCONF) have no SSH shell to check
        return _check_netmiko(device, timeout)
    return _check_netmiko(connection, timeout)


def _check_netmiko(connection, timeout: float) -> Optional[bool]:
    remote_conn = getattr(connection, "remote_conn", None)
    get_transport = getattr(remote_conn, "get_transport", None)
    if get_transport is None:
        return None  # telnet or serial
    if getattr(remote_conn, "closed", False) or getattr(remote_conn, "eof_received", False):
        return False  # the device closed the shell but not the SSH connection
    return check_paramiko_transport(get_transport(), timeout)


def check_paramiko_transport(transport, timeout: float) -> bool:
    """Send the request through paramiko and wait at most ``timeout`` seconds.

    paramiko's global_request(wait=True) has no timeout, so it runs in a
    daemon thread. If no reply comes, the thread stays blocked until the
    transport is closed, which the pool does for a session that fails. While
    such a request is still waiting, later checks fail at once instead of
    starting more threads.
    """
    if transport is None or not transport.is_active():
        return False
    pending = _paramiko_pending_requests.get(transport)
    if pending is not None and pending.is_alive():
        return False  # the previous request never got a reply
    replied = threading.Event()

    def ask():
        try:
            transport.global_request(_PARAMIKO_REQUEST_NAME, wait=True)
        except Exception:
            return
        if transport.is_active():  # it also returns when the transport dies
            replied.set()

    thread = threading.Thread(target=ask, name="ssh-alive-check", daemon=True)
    _paramiko_pending_requests[transport] = thread
    thread.start()
    return replied.wait(timeout)


def _check_scrapli(connection, timeout: float) -> Optional[bool]:
    transport = getattr(connection, "transport", None)
    session = getattr(transport, "session", None)
    channel = getattr(transport, "session_channel", None)
    sock = getattr(getattr(transport, "socket", None), "sock", None)
    if session is None or channel is None or sock is None or not hasattr(session, "keepalive_send"):
        return None  # not the ssh2 transport (telnet, system ssh)
    return check_libssh2_session(session, channel, sock, timeout)


def check_libssh2_session(session, channel, sock, timeout: float) -> bool:
    """Send the request through libssh2 and wait for any data on the socket.

    The caller must leave LIBSSH2_MIN_GAP_SECONDS between two calls on the
    same session; an earlier call may silently send nothing.
    """
    try:
        _discard_idle_output(session, channel)
        if channel.eof():
            return False
        session.keepalive_config(True, _LIBSSH2_KEEPALIVE_INTERVAL)  # True: want a reply
        session.keepalive_send()
        with selectors.DefaultSelector() as selector:  # select() fails for fd >= 1024
            selector.register(sock, selectors.EVENT_READ)
            if not selector.select(timeout):
                return False
        _discard_idle_output(session, channel)  # lets libssh2 process the reply
        return not channel.eof()
    except Exception:
        logger.debug("SSH alive check failed", exc_info=True)
        return False


def _discard_idle_output(session, channel) -> None:
    """Read whatever the device printed while idle (e.g. a syslog line)."""
    session.set_blocking(False)
    try:
        for _ in range(_LIBSSH2_MAX_IDLE_READS):
            size, _ = channel.read()
            if size <= 0:
                return
    finally:
        session.set_blocking(True)
