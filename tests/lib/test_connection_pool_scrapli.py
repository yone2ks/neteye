"""Pool behaviour against a local SSH server with the real scrapli ssh2 transport."""
import gc
import time
from types import SimpleNamespace

import pytest
import scrapli

from neteye.lib.connection_pool.connection_pool import ConnectionPool

from .ssh_fakes import FakeIosServer


@pytest.fixture
def server():
    fake = FakeIosServer()
    yield fake
    fake.close()


def _node(port):
    def gen_connection(driver_type):
        conn = scrapli.Scrapli(
            host="127.0.0.1", port=port, auth_username="u", auth_password="p",
            auth_strict_key=False, platform="cisco_iosxe", transport="ssh2",
            timeout_ops=1, timeout_transport=3, on_open=None,
        )
        conn.open()
        return conn

    return SimpleNamespace(ip_address="127.0.0.1", gen_connection=gen_connection)


def test_timed_out_reload_gets_nothing_more(server):
    pool = ConnectionPool()
    node = _node(server.port)

    with pytest.raises(Exception):
        with pool.connection(node, "scrapli") as conn:
            conn.send_command("reload")
    with pool.connection(node, "scrapli") as conn:
        assert "R1#" in conn.send_command("show clock").raw_result.decode()
    pool.delete_connection(node, "scrapli")  # log out so teardown GC does not block
    time.sleep(0.2)
    first, second = server.sessions
    assert first["data"].endswith(b"reload\n")  # no Enter, no 'exit' after the prompt
    assert b"show clock" in second["data"]


def test_aborted_session_does_not_break_the_next_one(server):
    """The aborted session's fd must not be reused while libssh2 still owns it."""
    pool = ConnectionPool()
    node = _node(server.port)
    kept = []

    try:
        with pool.connection(node, "scrapli") as conn:  # noqa: F841 (kept in the traceback)
            raise RuntimeError("command failed")
    except RuntimeError as err:
        kept.append(err)  # the traceback keeps the old session object alive

    with pool.connection(node, "scrapli"):
        pass
    kept.clear()
    gc.collect()
    time.sleep(0.3)

    with pool.connection(node, "scrapli") as conn:
        assert "R1#" in conn.send_command("show clock").raw_result.decode()
    pool.delete_connection(node, "scrapli")  # log out so teardown GC does not block
