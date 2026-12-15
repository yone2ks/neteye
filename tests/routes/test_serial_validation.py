import pytest

from neteye.extensions import db as _db
from neteye.node.models import Node
from neteye.serial.models import Serial


@pytest.fixture
def serial_node(app):
    with app.app_context():
        node = Node(hostname="serial-validation", ip_address="192.168.94.1", port=22,
                    device_type="cisco_ios", username="admin", password="pass")
        _db.session.add(node)
        _db.session.commit()
        serial = Serial(node_id=node.id, serial_number="FOC0000AAAA", product_id="C9300-48P", description="Chassis")
        _db.session.add(serial)
        _db.session.commit()
        ids = {"node": node.id, "serial": serial.id}
    yield ids
    with app.app_context():
        Serial.query.filter_by(node_id=ids["node"]).delete()
        Serial.query.filter_by(node_id="missing-node").delete()
        node = _db.session.get(Node, ids["node"])
        if node:
            _db.session.delete(node)
        _db.session.commit()


def _form(node_id, serial_number):
    return {"node_id": node_id, "serial_number": serial_number, "product_id": "SFP-10G-SR", "description": ""}


def test_web_create_stores_a_valid_serial(app, auth_client, serial_node):
    response = auth_client.post("/serial/create", data=_form(serial_node["node"], " FOC1111BBBB "))

    assert response.status_code == 302
    with app.app_context():
        assert Serial.query.filter_by(node_id=serial_node["node"], serial_number="FOC1111BBBB").count() == 1


@pytest.mark.parametrize(
    "node_id,serial_number,message",
    [
        ("", "FOC1111BBBB", "Select a node"),
        ("missing-node", "FOC1111BBBB", "is not registered"),
        (None, "", "Enter a serial number"),
        (None, "   ", "Enter a serial number"),
    ],
    ids=["no-node", "unknown-node", "empty-serial", "blank-serial"],
)
def test_web_create_rejects_invalid_input(app, auth_client, serial_node, node_id, serial_number, message):
    node_id = serial_node["node"] if node_id is None else node_id
    response = auth_client.post("/serial/create", data=_form(node_id, serial_number))

    assert response.status_code == 200
    assert message in response.get_data(as_text=True)
    with app.app_context():
        assert Serial.query.filter(Serial.node_id.in_([serial_node["node"], "missing-node"])).count() == 1


def test_web_create_keeps_the_typed_values_after_a_rejection(auth_client, serial_node):
    response = auth_client.post("/serial/create", data=_form(serial_node["node"], ""))

    page = response.get_data(as_text=True)
    assert 'value="SFP-10G-SR"' in page
    assert f'<option selected value="{serial_node["node"]}">' in page


def test_web_create_without_fields_is_rejected_with_a_message(auth_client, serial_node):
    response = auth_client.post("/serial/create", data={})

    assert response.status_code == 200
    assert "Select a node" in response.get_data(as_text=True)


@pytest.mark.parametrize(
    "node_id,serial_number,message",
    [("missing-node", "FOC0000AAAA", "is not registered"), (None, "", "Enter a serial number")],
    ids=["unknown-node", "empty-serial"],
)
def test_web_update_rejects_invalid_input(app, auth_client, serial_node, node_id, serial_number, message):
    node_id = serial_node["node"] if node_id is None else node_id
    response = auth_client.post(f"/serial/{serial_node['serial']}/update", data=_form(node_id, serial_number),
                                follow_redirects=True)

    assert message in response.get_data(as_text=True)
    with app.app_context():
        serial = _db.session.get(Serial, serial_node["serial"])
        assert (serial.node_id, serial.serial_number, serial.product_id) == (serial_node["node"], "FOC0000AAAA", "C9300-48P")


def test_web_edit_page_selects_the_current_node(auth_client, serial_node):
    page = auth_client.get(f"/serial/{serial_node['serial']}/edit").get_data(as_text=True)

    assert f'$(\'#node_id\').val("{serial_node["node"]}")' in page


def test_api_create_returns_the_documented_fields(auth_client, serial_node):
    body = {"node_id": serial_node["node"], "serial_number": " FOC2222CCCC ", "product_id": "PWR-C1-715WAC"}
    response = auth_client.post("/api/serials/", json=body)

    assert response.status_code == 201
    data = response.get_json()
    assert data["serial_number"] == "FOC2222CCCC"
    assert data["product_id"] == "PWR-C1-715WAC"
    assert "serial" not in data


@pytest.mark.parametrize(
    "body",
    [
        {"serial_number": "FOC2222CCCC"},
        {"node_id": "missing-node", "serial_number": "FOC2222CCCC"},
        {"node_id": None, "serial_number": "FOC2222CCCC"},
        {"node_id": "NODE", "serial_number": ""},
        {"node_id": "NODE"},
    ],
    ids=["no-node", "unknown-node", "null-node", "empty-serial", "no-serial"],
)
def test_api_create_rejects_invalid_payloads(app, auth_client, serial_node, body):
    if body.get("node_id") == "NODE":
        body = {**body, "node_id": serial_node["node"]}
    response = auth_client.post("/api/serials/", json=body)

    assert response.status_code == 400
    with app.app_context():
        assert Serial.query.filter(Serial.node_id.in_([serial_node["node"], "missing-node"])).count() == 1


def test_api_update_keeps_fields_that_are_not_in_the_payload(app, auth_client, serial_node):
    response = auth_client.put(f"/api/serials/{serial_node['serial']}", json={"description": "Replaced chassis"})

    assert response.status_code == 200
    with app.app_context():
        serial = _db.session.get(Serial, serial_node["serial"])
        assert (serial.serial_number, serial.description) == ("FOC0000AAAA", "Replaced chassis")


@pytest.mark.parametrize(
    "body",
    [{"node_id": "missing-node"}, {"serial_number": ""}, {"node_id": None}, ["not", "an", "object"]],
    ids=["unknown-node", "empty-serial", "null-node", "list-body"],
)
def test_api_update_rejects_invalid_payloads(app, auth_client, serial_node, body):
    response = auth_client.put(f"/api/serials/{serial_node['serial']}", json=body)

    assert response.status_code == 400
    with app.app_context():
        serial = _db.session.get(Serial, serial_node["serial"])
        assert (serial.node_id, serial.serial_number) == (serial_node["node"], "FOC0000AAAA")
