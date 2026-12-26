"""Connection pool: a pooled session is only ever used by one request at a time,
and a session whose command failed is dropped without sending anything."""
import itertools
import threading
import time
from types import SimpleNamespace

import pytest

from neteye.lib.connection_pool import connection_pool as pool_module
from neteye.lib.connection_pool.connection_pool import (ConnectionBusyError,
                                                      ConnectionPool)


class FakeDevice:
    """A CLI session that, like IOS, reboots if Enter arrives at [confirm]."""

    def __init__(self):
        self.received = []
        self.pending_confirm = False
        self.rebooted = False
        self.logged_out = False
        self.aborted = False

    def send_command(self, command, **kwargs):
        if self.aborted:
            raise OSError("socket closed")
        self.received.append(command)
        if self.pending_confirm and command.strip() in ("", "y"):
            self.rebooted = True
            return "Reloading"
        if command == "reload":
            self.pending_confirm = True
            raise TimeoutError("prompt not found")  # driver timeout at [confirm]
        if command == "slow":
            time.sleep(0.3)
        return f"output of {command}"

    def disconnect(self):  # netmiko polite close: types 'exit'
        self.send_command("exit")
        self.logged_out = True


@pytest.fixture
def devices(monkeypatch):
    created = []

    def silent_abort(conn):
        conn.aborted = True

    monkeypatch.setattr(pool_module, "_abort_netmiko", silent_abort)
    # check on every checkout, as if each request came long after the last
    monkeypatch.setattr(pool_module, "RECENTLY_VERIFIED_SECONDS", 0)
    created_lock = threading.Lock()

    def gen_connection(driver_type):
        device = FakeDevice()
        with created_lock:
            created.append(device)
        return device

    return created, gen_connection


def make_node(gen_connection, ip="192.0.2.1"):
    return SimpleNamespace(ip_address=ip, gen_connection=gen_connection)


def test_reload_timeout_is_not_confirmed_by_next_request(devices):
    """The incident: a timed-out reload left [confirm] pending and the next
    checkout's keepalive Enter rebooted the device."""
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)

    with pytest.raises(TimeoutError):
        with pool.connection(node, "netmiko") as conn:
            conn.send_command("reload")

    with pool.connection(node, "netmiko") as conn:
        assert conn.send_command("show clock") == "output of show clock"

    first, second = created
    assert first.received == ["reload"]          # nothing sent after the timeout
    assert first.aborted and not first.logged_out  # no 'exit' typed into [confirm]
    assert not first.rebooted
    assert second is not first


def test_same_device_requests_run_one_at_a_time(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    active = []
    overlaps = []

    def run():
        with pool.connection(node, "netmiko") as conn:
            active.append(1)
            if len(active) > 1:
                overlaps.append(True)
            conn.send_command("slow")
            active.pop()

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert overlaps == []
    assert len(created) == 1  # one shared session, never duplicated


def test_different_devices_run_in_parallel(devices):
    _, gen = devices
    pool = ConnectionPool()
    started = time.monotonic()

    def run(ip):
        with pool.connection(make_node(gen, ip), "netmiko") as conn:
            conn.send_command("slow")

    threads = [threading.Thread(target=run, args=(f"192.0.2.{i}",)) for i in range(1, 4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert time.monotonic() - started < 0.6  # serial would take 0.9 s


def test_busy_device_times_out_with_clear_error(devices):
    _, gen = devices
    pool = ConnectionPool(checkout_timeouts={"netmiko": 0.05})
    node = make_node(gen)
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with pool.connection(node, "netmiko"):
            holding.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait(2)
    try:
        with pytest.raises(ConnectionBusyError):
            with pool.connection(node, "netmiko"):
                pass
    finally:
        release.set()
        thread.join()


def test_failed_alive_check_reconnects_silently(devices, monkeypatch):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        pass
    monkeypatch.setattr(pool_module.ConnectionAdaptor, "is_alive", lambda self: False)

    with pool.connection(node, "netmiko"):
        pass

    first, second = created
    assert first.aborted and not first.logged_out
    assert second is not first


def test_alive_check_that_raises_reconnects(devices, monkeypatch):
    """Any error from the '\\n' check (e.g. a driver timeout) means reconnect, not fail."""
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        pass
    created[0].send_command = lambda command, **kwargs: (_ for _ in ()).throw(RuntimeError("timeout"))

    with pool.connection(node, "netmiko") as conn:
        assert conn is created[1]
    assert created[0].aborted and not created[0].logged_out


def test_delete_busy_session_cuts_it_off_without_logout(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    holding = threading.Event()
    release = threading.Event()
    outcome = []

    def hold():
        try:
            with pool.connection(node, "netmiko") as conn:
                holding.set()
                release.wait(2)
                conn.send_command("show clock")  # session was cut off meanwhile
        except OSError as err:
            outcome.append(err)

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait(2)
    pool.delete_connection(node, "netmiko")
    release.set()
    thread.join()

    session = created[0]
    assert session.aborted and not session.logged_out
    assert outcome and pool.size() == 0
    with pool.connection(node, "netmiko") as conn:  # next request gets a new session
        assert conn is created[1]


def test_connect_failure_leaves_no_entry():
    def refuse(driver_type):
        raise ConnectionRefusedError("no route")

    pool = ConnectionPool()
    node = make_node(refuse)
    with pytest.raises(ConnectionRefusedError):
        with pool.connection(node, "netmiko"):
            pass
    assert pool.size() == 0
    assert not pool.exists(node, "netmiko")


def test_pool_full_closes_idle_sessions_only(devices):
    created, gen = devices
    pool = ConnectionPool(pool_size=1)
    busy_node = make_node(gen, "192.0.2.1")
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with pool.connection(busy_node, "netmiko"):
            holding.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait(2)
    with pool.connection(make_node(gen, "192.0.2.2"), "netmiko"):
        pass
    busy_session = created[0]
    assert not busy_session.logged_out and not busy_session.aborted
    release.set()
    thread.join()

    with pool.connection(make_node(gen, "192.0.2.3"), "netmiko"):
        pass
    assert pool.size() == 1


def test_checkout_refreshes_lru_order(devices):
    created, gen = devices
    pool = ConnectionPool(pool_size=2)
    first, second, third = (make_node(gen, f"192.0.2.{i}") for i in (1, 2, 3))
    for node in (first, second, first):
        with pool.connection(node, "netmiko"):
            pass
    with pool.connection(third, "netmiko"):
        pass
    assert pool.exists(first, "netmiko")
    assert not pool.exists(second, "netmiko")


def test_delete_missing_connection_is_a_no_op():
    ConnectionPool().delete_connection(make_node(None), "netmiko")


def test_delete_idle_connection_logs_out(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        pass
    pool.delete_connection(node, "netmiko")
    assert created[0].logged_out
    assert pool.size() == 0


def test_recreate_replaces_idle_session(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        pass
    pool.recreate_connection(node, "netmiko")
    assert len(created) == 2
    assert created[0].logged_out
    assert pool.exists(node, "netmiko")


def test_recreate_refuses_busy_session(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    holding = threading.Event()
    release = threading.Event()

    def hold():
        with pool.connection(node, "netmiko"):
            holding.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    holding.wait(2)
    try:
        with pytest.raises(ConnectionBusyError):
            pool.recreate_connection(node, "netmiko")
        assert not created[0].aborted
    finally:
        release.set()
        thread.join()


def test_snapshot_never_touches_a_session_in_use(devices):
    created, gen = devices
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        assert pool.snapshot() == [((node.ip_address, "netmiko"), True)]
        assert created[0].received == []  # no '\n' while the command runs


def test_snapshot_checks_idle_sessions(devices):
    created, gen = devices
    pool = ConnectionPool()
    alive, dead = make_node(gen, "192.0.2.1"), make_node(gen, "192.0.2.2")
    for node in (alive, dead):
        with pool.connection(node, "netmiko"):
            pass
    created[1].aborted = True  # its socket is gone
    assert pool.snapshot() == [
        (("192.0.2.1", "netmiko"), True),
        (("192.0.2.2", "netmiko"), False),
    ]


def test_checkout_wait_derives_from_existing_timeouts():
    settings = SimpleNamespace(
        SCRAPLI_TIMEOUT_SOCKET=5, SCRAPLI_TIMEOUT_TRANSPORT=5, SCRAPLI_TIMEOUT_OPS=5,
        NETMIKO_CONN_TIMEOUT=5, NETMIKO_AUTH_TIMEOUT=5, NETMIKO_BANNER_TIMEOUT=5,
        NETMIKO_READ_TIMEOUT=10, NAPALM_TIMEOUT=5, CONNECTION_POOL_IS_ALIVE_TIMEOUT=2,
    )
    assert pool_module.checkout_timeouts_from_settings(settings) == {
        "scrapli": 19, "netmiko": 29, "napalm": 14,
    }
    settings.CONNECTION_POOL_IS_ALIVE_TIMEOUT = 5
    assert pool_module.checkout_timeouts_from_settings(settings)["scrapli"] == 25


class TestAbortSendsNothing:
    def test_netmiko_ssh_closes_paramiko_transport(self):
        closed = []
        transport = SimpleNamespace(close=lambda: closed.append("transport"))
        conn = SimpleNamespace(remote_conn=SimpleNamespace(get_transport=lambda: transport))
        pool_module._abort_netmiko(conn)
        assert closed == ["transport"]

    def test_netmiko_telnet_closes_socket(self):
        closed = []
        conn = SimpleNamespace(remote_conn=SimpleNamespace(close=lambda: closed.append("telnet")))
        pool_module._abort_netmiko(conn)
        assert closed == ["telnet"]

    def test_scrapli_shuts_socket_down_without_freeing_fd(self):
        calls = []
        raw_sock = SimpleNamespace(
            shutdown=lambda how: calls.append(("shutdown", how)),
            close=lambda: calls.append("close"),
        )
        conn = SimpleNamespace(
            transport=SimpleNamespace(socket=SimpleNamespace(sock=raw_sock)),
            close=lambda: calls.append("polite"),
        )
        pool_module._abort_scrapli(conn)
        assert calls == [("shutdown", pool_module.socket.SHUT_RDWR)]

    def test_napalm_over_netmiko_closes_transport(self):
        closed = []
        transport = SimpleNamespace(close=lambda: closed.append("transport"))
        device = SimpleNamespace(remote_conn=SimpleNamespace(get_transport=lambda: transport))
        conn = SimpleNamespace(device=device, close=lambda: closed.append("polite"))
        pool_module._abort_napalm(conn)
        assert closed == ["transport"]


def test_recently_used_session_is_not_checked_again(devices, monkeypatch):
    """Back-to-back requests skip the check: the last command just proved the session works."""
    created, gen = devices
    monkeypatch.setattr(pool_module, "RECENTLY_VERIFIED_SECONDS", 60)
    pool = ConnectionPool()
    node = make_node(gen)
    for command in ("show clock", "show version"):
        with pool.connection(node, "netmiko") as conn:
            conn.send_command(command)
    assert created[0].received == ["show clock", "show version"]  # no '\n' in between


def test_device_that_ignores_ssh_check_falls_back_to_cli(devices, monkeypatch):
    created, gen = devices
    monkeypatch.setattr(pool_module.ssh_alive, "is_alive", lambda *args: False)
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):
        pass
    (entry,) = pool.pool.values()
    assert not entry.adaptor.uses_ssh_check
    with pool.connection(node, "netmiko"):
        pass
    assert created[0].received == ["\n"]  # checked through the CLI, still reused
    assert len(created) == 1


def test_is_alive_timeout_setting_reaches_every_check(devices, monkeypatch):
    created, gen = devices
    timeouts = []

    def record(connection, driver_type, timeout):
        timeouts.append(timeout)
        return True

    monkeypatch.setattr(pool_module.ssh_alive, "is_alive", record)
    pool = ConnectionPool(is_alive_timeout=7)
    node = make_node(gen)
    for _ in range(2):
        with pool.connection(node, "netmiko"):
            pass
    assert timeouts == [7, 7]  # the check of the new session, then the reuse check


@pytest.mark.parametrize("driver_type, keyword", [
    ("netmiko", "read_timeout"), ("scrapli", "timeout_ops"), ("napalm", "read_timeout"),
])
def test_cli_check_uses_is_alive_timeout(driver_type, keyword):
    calls = []

    class Recorder:
        def send_command(self, command, **kwargs):
            calls.append((command, kwargs))

    recorder = Recorder()
    connection = SimpleNamespace(device=recorder) if driver_type == "napalm" else recorder
    adaptor = pool_module.ConnectionAdaptor(connection, driver_type, is_alive_timeout=7)
    assert adaptor._check_cli()
    assert calls == [("\n", {keyword: 7})]


def test_ssh_checked_session_is_never_sent_enter(devices, monkeypatch):
    created, gen = devices
    answers = itertools.chain([True, True, False], itertools.repeat(True))  # choose, alive, dead, new session
    monkeypatch.setattr(pool_module.ssh_alive, "is_alive", lambda *args: next(answers))
    pool = ConnectionPool()
    node = make_node(gen)
    for _ in range(3):
        with pool.connection(node, "netmiko"):
            pass
    assert created[0].received == []  # never a '\n', even when it failed
    assert created[0].aborted and len(created) == 2


def test_trust_window_keeps_libssh2_checks_far_enough_apart():
    assert pool_module.RECENTLY_VERIFIED_SECONDS >= pool_module.ssh_alive.LIBSSH2_MIN_GAP_SECONDS


def test_finished_command_refreshes_trust(devices, monkeypatch):
    created, gen = devices
    clock = {"now": 1000.0}
    monkeypatch.setattr(pool_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(pool_module, "RECENTLY_VERIFIED_SECONDS", 10)
    pool = ConnectionPool()
    node = make_node(gen)
    with pool.connection(node, "netmiko"):  # connects at t=1000
        clock["now"] = 1008.0  # the command takes 8 s
    clock["now"] = 1015.0  # 15 s after connecting, 7 s after the command
    with pool.connection(node, "netmiko"):
        pass
    assert created[0].received == []  # trusted: the command ended 7 s ago
