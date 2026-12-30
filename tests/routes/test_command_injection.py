"""Only a single command line may reach a device, and only via POST with CSRF."""
import re
from types import SimpleNamespace

import pytest
from neteye.extensions import db as _db
from neteye.history.model_command_history import CommandHistory
from neteye.lib.connection_pool.connection_pool import ConnectionPool
from neteye.lib.command_validation import (
    InvalidCommandError,
    validate_command,
    validate_command_parameter,
)
from neteye.lib.deny_command_regexps import DenyCommandRegexps
from neteye.node.models import Node
from neteye.node.routes import try_connect_node

INJECTED = "show clock\nreload"


@pytest.fixture
def node_id(app):
    with app.app_context():
        node = Node(
            hostname="injection-test",
            ip_address="192.168.97.1",
            port=22,
            device_type="cisco_ios",
            username="admin",
            password="pass",
        )
        _db.session.add(node)
        _db.session.commit()
        created_id = node.id
    yield created_id
    with app.app_context():
        CommandHistory.query.filter_by(node_id=created_id).delete()
        node = _db.session.get(Node, created_id)
        if node:
            _db.session.delete(node)
        _db.session.commit()


@pytest.fixture
def sent(monkeypatch):
    """Record everything that would be written to a device."""
    written = []

    class FakeResponse:
        result = "ok"

    class FakeConnection:
        def send_command(self, command, **kwargs):
            written.append(command)
            return FakeResponse() if "timeout_ops" in kwargs or not kwargs else "ok"

        def find_prompt(self):
            return "router#"

        def write_channel(self, data):
            written.append(data)

        def read_channel(self):
            return "router#"

        def disconnect(self):
            pass

    monkeypatch.setattr("neteye.node.models.connection_pool", ConnectionPool())
    monkeypatch.setattr(Node, "gen_connection", lambda self, driver_type: FakeConnection())
    monkeypatch.setattr(Node, "gen_netmiko_connection", lambda self: FakeConnection())
    return written


class TestValidators:
    @pytest.mark.parametrize(
        "command", ["", "   ", INJECTED, "a\rb", "a\tb", "a\x1ab", "a b"]
    )
    def test_command_rejected(self, command):
        with pytest.raises(InvalidCommandError):
            validate_command(command)

    def test_ordinary_command_accepted(self):
        validate_command("show ip route vrf A | include 10.0.0.0/8 ?")

    @pytest.mark.parametrize(
        "value", ["A\nreload", "A reload", "A;reload", "A|x", "x>flash:y", "?"]
    )
    def test_parameter_rejected(self, value):
        with pytest.raises(InvalidCommandError):
            validate_command_parameter("VRF", value)

    @pytest.mark.parametrize(
        "value", [None, "", "192.0.2.1", "fe80::1%Gi0/0", "10.0.0.1/24", "Mgmt-vrf_1"]
    )
    def test_parameter_accepted(self, value):
        validate_command_parameter("VRF", value)


class TestFreeCommands:
    @pytest.mark.parametrize(
        "route",
        ["command", "raw_command", "netmiko", "raw_netmiko", "scrapli", "raw_scrapli"],
    )
    def test_web_rejects_second_line(self, auth_client, node_id, sent, route):
        resp = auth_client.post(f"/node/{node_id}/{route}", data={"command": INJECTED})
        assert resp.status_code == 302
        assert sent == []

    @pytest.mark.parametrize("route", ["command", "raw_command"])
    @pytest.mark.parametrize("command", [INJECTED, "  "])
    def test_api_rejects(self, auth_client, node_id, sent, route, command):
        resp = auth_client.post(f"/api/nodes/{node_id}/{route}", json={"command": command})
        assert resp.status_code == 400
        assert sent == []

    def test_web_sends_single_line_command(self, auth_client, node_id, sent):
        resp = auth_client.post(
            f"/node/{node_id}/raw_command", data={"command": "show clock"}
        )
        assert resp.status_code == 200
        assert sent == ["show clock"]

    def test_api_accepts_trailing_newline(self, auth_client, node_id, sent):
        resp = auth_client.post(
            f"/api/nodes/{node_id}/raw_command", json={"command": "show clock\n"}
        )
        assert resp.status_code == 200
        assert sent == ["show clock"]


class TestDenyCommandRegexps:
    @pytest.fixture(autouse=True)
    def deny_reload(self, monkeypatch):
        monkeypatch.setattr(
            "neteye.node.models.deny_command_regexps",
            DenyCommandRegexps({"all": ["^reload"]}),
        )

    @pytest.mark.parametrize(
        "route",
        ["command", "raw_command", "netmiko", "raw_netmiko", "scrapli", "raw_scrapli"],
    )
    def test_web_denies_without_sending(self, app, auth_client, node_id, sent, route):
        resp = auth_client.post(
            f"/node/{node_id}/{route}", data={"command": "reload"}, follow_redirects=True
        )
        assert b"Command matches DENY_COMMAND_REGEXPS" in resp.data
        assert sent == []
        with app.app_context():
            assert CommandHistory.query.filter_by(node_id=node_id).count() == 0

    @pytest.mark.parametrize("route", ["command", "raw_command"])
    def test_api_denies_with_400(self, auth_client, node_id, sent, route):
        resp = auth_client.post(f"/api/nodes/{node_id}/{route}", json={"command": "reload"})
        assert resp.status_code == 400
        assert "DENY_COMMAND_REGEXPS" in resp.get_json()["message"]
        assert sent == []

    def test_api_import_denies_with_400(self, auth_client, node_id, sent, monkeypatch):
        monkeypatch.setattr(
            "neteye.node.models.deny_command_regexps",
            DenyCommandRegexps({"all": ["^show inventory"]}),
        )
        resp = auth_client.post(f"/api/nodes/{node_id}/import/serial")
        assert resp.status_code == 400
        assert "DENY_COMMAND_REGEXPS" in resp.get_json()["message"]
        assert sent == []

    def test_other_commands_are_sent(self, auth_client, node_id, sent):
        resp = auth_client.post(f"/node/{node_id}/raw_command", data={"command": "show clock"})
        assert resp.status_code == 200
        assert sent == ["show clock"]


def _params(node_id, **overrides):
    params = {"node_id": node_id, "dst_ip": "192.0.2.1", "vrf": "", "src_ip": ""}
    params.update(overrides)
    return params


def test_discovery_connectivity_check_sends_no_command(app, sent, monkeypatch):
    monkeypatch.setattr(Node, "add", lambda self: None)
    # Discovery credentials come from local settings, which CI does not have.
    credential = {"USERNAME": "user", "PASSWORD": "unused", "ENABLE": "unused"}
    monkeypatch.setattr(
        "neteye.node.routes.settings",
        SimpleNamespace(discovery_credentials={"test": credential}),
    )
    with app.app_context():
        node = try_connect_node("192.168.97.2")
    assert node and node.ip_address == "192.168.97.2"
    assert sent == []


@pytest.mark.parametrize("path", ["ping", "traceroute"])
class TestStreams:
    @pytest.mark.parametrize(
        "field,value",
        [("dst_ip", "192.0.2.1\nreload"), ("vrf", "A\nreload"), ("src_ip", "1\nreload")],
    )
    def test_rejects_injected_parameter(self, auth_client, node_id, sent, path, field, value):
        resp = auth_client.post(
            f"/troubleshoot/{path}/stream", data=_params(node_id, **{field: value})
        )
        assert "ERROR:" in resp.get_data(as_text=True)
        assert sent == []

    def test_streams_valid_request(self, auth_client, node_id, sent, path):
        resp = auth_client.post(f"/troubleshoot/{path}/stream", data=_params(node_id))
        assert "[DONE]" in resp.get_data(as_text=True)
        assert len(sent) == 1 and sent[0].startswith(path)

    def test_get_is_not_allowed(self, auth_client, node_id, sent, path):
        resp = auth_client.get(
            f"/troubleshoot/{path}/stream", query_string=_params(node_id)
        )
        assert resp.status_code == 405
        assert sent == []

    def test_accepts_csrf_token_header(
        self, app, auth_client, node_id, sent, path, monkeypatch
    ):
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
        page = auth_client.get(f"/troubleshoot/{path}").get_data(as_text=True)
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page).group(1)
        resp = auth_client.post(
            f"/troubleshoot/{path}/stream",
            data=_params(node_id),
            headers={"X-CSRFToken": token},
        )
        assert resp.status_code == 200
        # The stream has to be consumed: the command is sent while it is read.
        assert "[DONE]" in resp.get_data(as_text=True)
        assert len(sent) == 1

    def test_requires_csrf_token(self, app, auth_client, node_id, sent, path, monkeypatch):
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
        resp = auth_client.post(f"/troubleshoot/{path}/stream", data=_params(node_id))
        assert resp.status_code == 400
        assert sent == []


def test_ping_post_rejects_injected_vrf(auth_client, node_id, sent):
    resp = auth_client.post(
        "/troubleshoot/ping",
        data={
            "src_node": node_id,
            "dst_ip_address": "192.0.2.1",
            "vrf": "A\nreload",
            "count": 5,
            "data_size": 100,
            "timeout": 2,
        },
    )
    assert "VRF must not contain" in resp.get_data(as_text=True)
    assert sent == []
