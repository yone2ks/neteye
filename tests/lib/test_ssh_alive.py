"""SSH-level alive check: answers come from the SSH server, nothing is typed
into the CLI, and a silently dead path is detected within the timeout."""
import threading
import time
from types import SimpleNamespace

import paramiko
import pytest
import scrapli

from neteye.lib.connection_pool import ssh_alive
from neteye.lib.connection_pool.connection_pool import ConnectionPool

from .ssh_fakes import BlackholeRelay, FakeIosServer

TIMEOUT = 1.0


@pytest.fixture
def server():
    fake = FakeIosServer()
    yield fake
    fake.close()


@pytest.fixture
def relay(server):
    path = BlackholeRelay(server.port)
    yield path
    path.close()


def _wait_for(predicate, seconds=2.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _scrapli(port):
    conn = scrapli.Scrapli(
        host="127.0.0.1", port=port, auth_username="u", auth_password="p",
        auth_strict_key=False, platform="cisco_iosxe", transport="ssh2",
        timeout_ops=1, timeout_transport=3, on_open=None,
    )
    conn.open()
    return conn


def _paramiko_shell(port):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect("127.0.0.1", port=port, username="u", password="p",
                   look_for_keys=False, allow_agent=False)
    channel = client.invoke_shell()
    time.sleep(0.2)
    return client, channel


def _close_scrapli(conn):
    try:
        conn.transport.socket.sock.shutdown(2)
    except OSError:
        pass


# --- scrapli (libssh2) -------------------------------------------------------

def test_scrapli_session_answers_without_cli_input(server):
    conn = _scrapli(server.port)
    session = server.sessions[0]
    typed_before = session["data"]
    try:
        assert ssh_alive.is_alive(conn, "scrapli", TIMEOUT) is True
        assert _wait_for(lambda: session["global_requests"] == ["keepalive@libssh2.org"])
        assert session["data"] == typed_before
    finally:
        _close_scrapli(conn)


def test_scrapli_silent_path_loss_is_detected(server, relay):
    conn = _scrapli(relay.port)
    try:
        relay.drop()
        started = time.monotonic()
        assert ssh_alive.is_alive(conn, "scrapli", TIMEOUT) is False
        assert time.monotonic() - started < TIMEOUT + 0.5
    finally:
        _close_scrapli(conn)


def test_scrapli_session_closed_by_device_is_detected(server):
    conn = _scrapli(server.port)
    try:
        server.sessions[0]["transport"].close()  # e.g. exec-timeout on the device
        time.sleep(0.2)
        assert ssh_alive.is_alive(conn, "scrapli", TIMEOUT) is False
    finally:
        _close_scrapli(conn)


# --- netmiko / napalm (paramiko) ---------------------------------------------

def test_paramiko_session_answers_without_cli_input(server):
    client, channel = _paramiko_shell(server.port)
    session = server.sessions[0]
    try:
        netmiko_like = SimpleNamespace(remote_conn=channel)
        assert ssh_alive.is_alive(netmiko_like, "netmiko", TIMEOUT) is True
        napalm_like = SimpleNamespace(device=netmiko_like)
        assert ssh_alive.is_alive(napalm_like, "napalm", TIMEOUT) is True
        assert session["global_requests"] == ["keepalive@openssh.com"] * 2
        assert session["data"] == b""
    finally:
        client.close()


def test_paramiko_silent_path_loss_is_detected(server, relay):
    client, channel = _paramiko_shell(relay.port)
    try:
        relay.drop()
        started = time.monotonic()
        assert ssh_alive.is_alive(SimpleNamespace(remote_conn=channel), "netmiko", TIMEOUT) is False
        assert time.monotonic() - started < TIMEOUT + 0.5
    finally:
        client.close()


def test_paramiko_closed_transport_is_detected(server):
    client, channel = _paramiko_shell(server.port)
    client.close()
    assert ssh_alive.is_alive(SimpleNamespace(remote_conn=channel), "netmiko", TIMEOUT) is False


# --- sessions this check cannot handle -----------------------------------------

def test_sessions_without_ssh_shell_are_not_checked():
    telnet = SimpleNamespace(remote_conn=SimpleNamespace(close=lambda: None))
    assert ssh_alive.is_alive(telnet, "netmiko", TIMEOUT) is None
    scrapli_telnet = SimpleNamespace(transport=SimpleNamespace())
    assert ssh_alive.is_alive(scrapli_telnet, "scrapli", TIMEOUT) is None
    napalm_api = SimpleNamespace(device=SimpleNamespace())
    assert ssh_alive.is_alive(napalm_api, "napalm", TIMEOUT) is None


# --- the pool uses it ----------------------------------------------------------

def test_pool_checks_idle_scrapli_session_without_typing(server):
    pool = ConnectionPool()
    node = SimpleNamespace(ip_address="127.0.0.1", gen_connection=lambda driver: _scrapli(server.port))
    with pool.connection(node, "scrapli"):
        pass
    (entry,) = pool.pool.values()
    assert entry.adaptor.uses_ssh_check
    session = server.sessions[0]
    typed_before, requests_before = session["data"], len(session["global_requests"])

    time.sleep(ssh_alive.LIBSSH2_MIN_GAP_SECONDS)  # libssh2 needs the gap between checks
    entry.adaptor.last_verified = 0  # as if the session had been idle for a while
    with pool.connection(node, "scrapli") as conn:
        assert "R1#" in conn.send_command("show clock").raw_result.decode()

    assert len(server.sessions) == 1  # reused, not reconnected
    assert _wait_for(lambda: len(session["global_requests"]) == requests_before + 1)
    assert session["data"] == typed_before + b"show clock\n"  # no Enter before the command
    pool.delete_connection(node, "scrapli")


def test_pool_reconnects_when_the_path_died_silently(server, relay):
    pool = ConnectionPool()
    node = SimpleNamespace(ip_address="127.0.0.1", gen_connection=lambda driver: _scrapli(relay.port))
    with pool.connection(node, "scrapli"):
        pass
    (entry,) = pool.pool.values()
    first = entry.adaptor.connection

    relay.drop()
    time.sleep(ssh_alive.LIBSSH2_MIN_GAP_SECONDS)
    entry.adaptor.last_verified = 0
    node.gen_connection = lambda driver: _scrapli(server.port)  # a working path again
    with pool.connection(node, "scrapli") as conn:
        assert conn is not first
        assert "R1#" in conn.send_command("show clock").raw_result.decode()
    pool.delete_connection(node, "scrapli")


def test_paramiko_shell_closed_by_device_is_detected(server):
    """Some devices close the shell channel but keep the SSH connection."""
    client, channel = _paramiko_shell(server.port)
    try:
        for server_channel in list(server.sessions[0]["transport"]._channels.values()):
            server_channel.close()
        assert _wait_for(lambda: channel.closed or channel.eof_received)
        assert ssh_alive.is_alive(SimpleNamespace(remote_conn=channel), "netmiko", TIMEOUT) is False
    finally:
        client.close()


def test_paramiko_transport_dying_during_the_check_is_not_alive(server, relay):
    client, channel = _paramiko_shell(relay.port)
    transport = channel.get_transport()
    relay.drop()
    result = {}

    def check():
        result["alive"] = ssh_alive.check_paramiko_transport(transport, 3.0)

    worker = threading.Thread(target=check)
    worker.start()
    time.sleep(0.3)
    transport.close()  # the request returns because the transport died, not because of a reply
    worker.join(5)
    assert result["alive"] is False


def test_paramiko_check_does_not_pile_up_threads(server, relay):
    client, channel = _paramiko_shell(relay.port)
    transport = channel.get_transport()
    try:
        relay.drop()
        assert ssh_alive.check_paramiko_transport(transport, 0.3) is False
        started = time.monotonic()
        assert ssh_alive.check_paramiko_transport(transport, 3.0) is False
        assert time.monotonic() - started < 0.2  # failed at once, no new request
    finally:
        client.close()
