from flask import jsonify, request
from flask_restx import Namespace, fields, abort
from marshmallow import ValidationError
from flask_security import current_user

from neteye.api.routes import AuthenticatedResource
from neteye.extensions import api, db, ma
from neteye.node.models import Node
import neteye.node.routes as node_imports
from neteye.lib.command_validation import InvalidCommandError
from neteye.lib.connection_pool.connection_pool import ConnectionBusyError
from neteye.lib.import_command_mapper.import_command_mapper import NoParsedOutputError


class NodeSchema(ma.SQLAlchemyAutoSchema):
    class Meta:
        model = Node
        load_instance = True

nodes_schema = NodeSchema(many=True)
node_schema = NodeSchema()


nodes_api = Namespace("nodes", description="Nodes API")
api.add_namespace(nodes_api)

node_model = nodes_api.model('Node', {
    'id': fields.String(description='The UUID of the node'),
    'hostname': fields.String(description='The hostname of the node'),
    'description': fields.String(description='The description of the node'),
    'ip_address': fields.String(description='The IP address of the node'),
    'port': fields.Integer(description='The port number of the node'),
    'device_type': fields.String(description='The device type of the node'),
    'scrapli_driver': fields.String(description='The Scrapli driver used by the node'),
    'napalm_driver': fields.String(description='The NAPALM driver used by the node'),
    'ntc_template_platform': fields.String(description='The NTC template platform'),
    'model': fields.String(description='The model of the node'),
    'os_type': fields.String(description='The OS type of the node'),
    'os_version': fields.String(description='The OS version of the node'),
    'username': fields.String(description='The username of the node'),
    'password': fields.String(description='The password of the node'),
    'enable': fields.String(description='The enable password of the node')
})

@nodes_api.route("","/")
class NodesResource(AuthenticatedResource):
    @nodes_api.marshal_list_with(node_model)
    def get(self):
        return Node.query.all()

    @nodes_api.expect(node_model, validate=True)
    @nodes_api.marshal_with(node_model, code=201)
    def post(self):
        try:
            node = node_schema.load(api.payload)
            node.add()
            return node, 201
        except ValidationError as err:
            abort(400, message=err.messages)

@nodes_api.route("/<string:id>")
class NodeResource(AuthenticatedResource):
    @nodes_api.marshal_with(node_model)
    def get(self, id):
        return db.get_or_404(Node, id)

    @nodes_api.expect(node_model)
    @nodes_api.marshal_with(node_model)
    def put(self, id):
        node = db.get_or_404(Node, id)
        try:
            node = node_schema.load(api.payload, instance=node)
            node.commit()
            return node
        except ValidationError as err:
            abort(400, message=err.messages)

    @nodes_api.response(204, "Node deleted")
    def delete(self, id):
        node = db.get_or_404(Node, id)
        node.delete()
        return '', 204


NODE_FILTER_FIELDS = {"hostname", "ip_address", "device_type", "os_type"}

@nodes_api.route("/filter")
class NodeResourceFilter(AuthenticatedResource):
    @nodes_api.marshal_list_with(node_model)
    def get(self):
        field = request.args.get("field")
        filter_str = request.args.get("filter_str")
        if field not in NODE_FILTER_FIELDS:
            abort(400, message=f"Invalid field: {field}. Allowed: {sorted(NODE_FILTER_FIELDS)}")
        nodes = Node.query.filter(getattr(Node, field) == filter_str).all()
        return nodes


@nodes_api.errorhandler(InvalidCommandError)
def handle_invalid_command(err):
    """The command was refused before connecting (also DENY_COMMAND_REGEXPS)."""
    return {"message": str(err)}, 400


@nodes_api.errorhandler(ConnectionBusyError)
def handle_connection_busy(err):
    """Another request is using the device's session: ask the client to retry."""
    return {"message": str(err)}, 503


command_model = nodes_api.model('Command', {
    'command': fields.String(required=True, description='The command to execute'),
})


def _execute_command(execute):
    result = execute(api.payload["command"].strip(), current_user.email)
    return jsonify(result)


@nodes_api.route("/<string:id>/command")
class NodeResourceCommand(AuthenticatedResource):
    @nodes_api.expect(command_model, validate=True)
    def post(self, id):
        node = db.get_or_404(Node, id)
        return _execute_command(node.command)


@nodes_api.route("/<string:id>/raw_command")
class NodeResourceRawCommand(AuthenticatedResource):
    @nodes_api.expect(command_model, validate=True)
    def post(self, id):
        node = db.get_or_404(Node, id)
        return _execute_command(node.raw_command)


@nodes_api.route("/<string:id>/import/node")
class NodeImportNode(AuthenticatedResource):
    @nodes_api.marshal_with(node_model)
    def post(self, id):
        node = db.get_or_404(Node, id)
        node_imports.import_node_data(node)
        return node, 200


@nodes_api.route("/<string:id>/import/serial")
class NodeImportSerial(AuthenticatedResource):
    def post(self, id):
        node = db.get_or_404(Node, id)
        try:
            node_imports.import_serials(node)
        except NoParsedOutputError as err:
            abort(502, message=str(err))
        return {"message": f"Serials imported for node {node.hostname}"}, 200


@nodes_api.route("/<string:id>/import/interface")
class NodeImportInterface(AuthenticatedResource):
    def post(self, id):
        node = db.get_or_404(Node, id)
        try:
            node_imports.import_interfaces(node)
        except NoParsedOutputError as err:
            abort(502, message=str(err))
        return {"message": f"Interfaces imported for node {node.hostname}"}, 200


@nodes_api.route("/<string:id>/import/arp_entry")
class NodeImportArpEntry(AuthenticatedResource):
    def post(self, id):
        node = db.get_or_404(Node, id)
        try:
            node_imports.import_arp_entries(node)
        except NoParsedOutputError as err:
            abort(502, message=str(err))
        return {"message": f"ARP entries imported for node {node.hostname}"}, 200


@nodes_api.route("/<string:id>/import/all_data")
class NodeImportAll(AuthenticatedResource):
    def post(self, id):
        node = db.get_or_404(Node, id)
        skipped_messages = node_imports.import_all_data(node)
        return {"message": f"All data imported for node {node.hostname}", "skipped": skipped_messages}, 200
