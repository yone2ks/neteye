import re

import pytest
from neteye.extensions import db as _db
from neteye.lib.connection_pool.connection_pool import ConnectionPool
from neteye.node.models import Node


@pytest.fixture
def sample_node(app):
    """ルートテスト用ノード。セットアップ・クリーンアップの前後で app context を閉じる。"""
    with app.app_context():
        node = Node(
            hostname="route-test",
            ip_address="192.168.99.1",
            port=22,
            device_type="cisco_ios",
            username="admin",
            password="pass",
        )
        _db.session.add(node)
        _db.session.commit()
        node_id = node.id
    yield node_id
    with app.app_context():
        node = _db.session.get(Node, node_id)
        if node:
            _db.session.delete(node)
            _db.session.commit()


class TestNodeFilterValidation:
    def test_valid_field_hostname(self, auth_client):
        resp = auth_client.get("/node/filter?field=hostname&filter_str=router")
        assert resp.status_code == 200

    def test_valid_field_ip_address(self, auth_client):
        resp = auth_client.get("/node/filter?field=ip_address&filter_str=192.168")
        assert resp.status_code == 200

    def test_invalid_field_returns_400(self, auth_client):
        resp = auth_client.get("/node/filter?field=password&filter_str=secret")
        assert resp.status_code == 400

    def test_unknown_field_returns_400(self, auth_client):
        resp = auth_client.get("/node/filter?field=__class__&filter_str=x")
        assert resp.status_code == 400


class TestNodeCrudRoutes:
    def test_index_returns_200(self, auth_client):
        resp = auth_client.get("/node")
        assert resp.status_code == 200

    def test_show_returns_200(self, auth_client, sample_node):
        resp = auth_client.get(f"/node/{sample_node}")
        assert resp.status_code == 200

    def test_new_page_returns_200(self, auth_client):
        resp = auth_client.get("/node/new")
        assert resp.status_code == 200


class TestNodeCommandRoutes:
    """User-supplied commands must be POST-only (CSRF) and output HTML-escaped (XSS)."""

    @pytest.fixture
    def executed_commands(self, monkeypatch):
        executed = []

        def fake_command(node, command, session_user=None):
            executed.append(command)
            return "line1 <script>alert(1)</script>\nline2"

        def fake_parsed_command(node, command, session_user=None):
            executed.append(command)
            return [{"intf": "<b>Gi0/1</b>"}]

        monkeypatch.setattr(Node, "raw_command", fake_command)
        monkeypatch.setattr(Node, "command", fake_parsed_command)
        return executed

    def test_raw_command_post_escapes_output(self, auth_client, sample_node, executed_commands):
        resp = auth_client.post(f"/node/{sample_node}/raw_command", data={"command": "show run"})
        assert resp.status_code == 200
        assert executed_commands == ["show run"]
        body = resp.get_data(as_text=True)
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;\nline2" in body

    def test_raw_command_output_is_in_pre_and_keeps_indentation(self, auth_client, sample_node, monkeypatch):
        config = "interface Ethernet1\n  description uplink\n    ip address 10.0.0.1/24"
        monkeypatch.setattr(Node, "raw_command", lambda node, command, session_user=None: config)
        resp = auth_client.post(f"/node/{sample_node}/raw_command", data={"command": "show run"})
        body = resp.get_data(as_text=True)
        assert f"<pre" in body
        assert config in body

    def test_command_without_template_falls_back_to_raw_output(self, auth_client, sample_node, monkeypatch):
        """No ntc-template for the command: show the raw output instead of an error."""

        class FakeResponse(str):
            @property
            def result(self):  # scrapli returns an object with .result
                return str(self)

        class FakeConnection:
            def send_command(self, command, *args, **kwargs):
                return FakeResponse("hostname r1\n  ip address 10.0.0.1")

        monkeypatch.setattr("neteye.node.models.connection_pool", ConnectionPool())
        monkeypatch.setattr(Node, "gen_connection", lambda self, driver_type: FakeConnection())
        resp = auth_client.post(f"/node/{sample_node}/command", data={"command": "show running-config"})
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "<pre" in body
        assert "hostname r1\n  ip address 10.0.0.1" in body

    def test_command_post_renders_parsed_result(self, auth_client, sample_node, executed_commands):
        resp = auth_client.post(f"/node/{sample_node}/command", data={"command": "show ip int brief"})
        assert resp.status_code == 200
        assert executed_commands == ["show ip int brief"]
        assert "<b>Gi0/1</b>" not in resp.get_data(as_text=True)

    @pytest.mark.parametrize("path", ["command", "raw_command", "netmiko", "raw_netmiko", "scrapli", "raw_scrapli"])
    def test_get_is_not_allowed(self, auth_client, sample_node, executed_commands, path):
        resp = auth_client.get(f"/node/{sample_node}/{path}")
        assert resp.status_code == 405
        assert executed_commands == []

    def test_legacy_get_url_no_longer_executes(self, auth_client, sample_node, executed_commands):
        resp = auth_client.get(f"/node/{sample_node}/raw_command/show+run")
        assert resp.status_code == 404
        assert executed_commands == []

    def test_empty_command_is_rejected(self, auth_client, sample_node, executed_commands):
        resp = auth_client.post(f"/node/{sample_node}/raw_command", data={"command": "  "})
        assert resp.status_code == 302
        assert executed_commands == []

    def test_post_without_csrf_token_is_rejected(self, app, auth_client, sample_node, executed_commands, monkeypatch):
        # The testing environment disables CSRF; restore the production behaviour.
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
        resp = auth_client.post(f"/node/{sample_node}/raw_command", data={"command": "reload"})
        assert resp.status_code == 400
        assert executed_commands == []

    def test_post_with_csrf_token_from_show_page_succeeds(self, app, auth_client, sample_node, executed_commands, monkeypatch):
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
        body = auth_client.get(f"/node/{sample_node}").get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', body).group(1)
        resp = auth_client.post(
            f"/node/{sample_node}/raw_command",
            data={"command": "show run", "csrf_token": csrf_token},
        )
        assert resp.status_code == 200
        assert executed_commands == ["show run"]

    def test_show_page_posts_command_form(self, auth_client, sample_node):
        body = auth_client.get(f"/node/{sample_node}").get_data(as_text=True)
        assert f'action="/node/{sample_node}/command"' in body
        assert f'formaction="/node/{sample_node}/raw_command"' in body
        assert 'name="csrf_token"' in body


def test_busy_device_shows_warning_instead_of_error(auth_client, sample_node, monkeypatch):
    from neteye.lib.connection_pool.connection_pool import ConnectionBusyError

    def busy(node, command, session_user=None):
        raise ConnectionBusyError("192.0.2.1 (scrapli) is busy with another request; try again later")

    monkeypatch.setattr(Node, "raw_command", busy)
    resp = auth_client.post(
        f"/node/{sample_node}/raw_command", data={"command": "show clock"}, follow_redirects=True
    )
    assert resp.status_code == 200
    assert "is busy with another request" in resp.get_data(as_text=True)


def test_api_busy_device_returns_503(auth_client, sample_node, monkeypatch):
    from neteye.lib.connection_pool.connection_pool import ConnectionBusyError

    def busy(node, command, session_user=None):
        raise ConnectionBusyError("busy")

    monkeypatch.setattr(Node, "raw_command", busy)
    resp = auth_client.post(f"/api/nodes/{sample_node}/raw_command", json={"command": "show clock"})
    assert resp.status_code == 503


def test_api_import_busy_device_returns_503(auth_client, sample_node, monkeypatch):
    from neteye.lib.connection_pool.connection_pool import ConnectionBusyError
    import neteye.node.routes as node_imports

    def busy(node):
        raise ConnectionBusyError("busy")

    monkeypatch.setattr(node_imports, "import_serials", busy)
    resp = auth_client.post(f"/api/nodes/{sample_node}/import/serial")
    assert resp.status_code == 503


class TestCommandButtons:
    """Buttons show raw output when ntc-templates gives no table."""

    TABLE_BUTTONS = [
        "show+version", "show+inventory", "show+ip+int+brief", "show+interfaces+description",
    ]

    @pytest.fixture
    def command_result(self, monkeypatch):
        def set_result(result):
            monkeypatch.setattr(Node, "command", lambda node, command, session_user=None: result)
        return set_result

    @pytest.mark.parametrize("path", TABLE_BUTTONS + ["show+ip+arp", "show+ip+route"])
    def test_unparsed_output_is_shown_raw_and_escaped(self, auth_client, sample_node, command_result, path):
        command_result("NAME: \"Chassis\", DESCR: <b>IOL</b>\n  PID: IOL")
        resp = auth_client.get(f"/node/{sample_node}/{path}")
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "<pre" in body
        assert "&lt;b&gt;IOL&lt;/b&gt;" in body
        assert "<b>IOL</b>" not in body
        assert "\n  PID: IOL" in body

    @pytest.mark.parametrize("path", TABLE_BUTTONS)
    def test_parsed_output_is_shown_as_table(self, auth_client, sample_node, command_result, path):
        command_result([{"name": "Chassis", "pid": "IOL"}])
        body = auth_client.get(f"/node/{sample_node}/{path}").get_data(as_text=True)
        assert "<th>name</th>" in body
        assert "<td>IOL</td>" in body

    def test_unparsable_device_output_is_shown_raw(self, auth_client, sample_node, monkeypatch):
        """Real parse path: ntc-templates finds no rows, so the button shows the raw text."""

        class FakeResponse(str):
            @property
            def result(self):  # scrapli returns an object with .result
                return str(self)

        class FakeConnection:
            def send_command(self, command, *args, **kwargs):
                return FakeResponse("% Inventory is not available on this platform")

        monkeypatch.setattr("neteye.node.models.connection_pool", ConnectionPool())
        monkeypatch.setattr(Node, "gen_connection", lambda self, driver_type: FakeConnection())
        resp = auth_client.get(f"/node/{sample_node}/show+inventory")
        assert resp.status_code == 200
        assert "% Inventory is not available on this platform" in resp.get_data(as_text=True)
