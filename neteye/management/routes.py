from flask import flash, render_template
from flask_security import auth_required

from neteye.blueprints import bp_factory
from neteye.extensions import connection_pool
from neteye.lib.connection_pool.connection_pool import ConnectionBusyError
from neteye.lib.utils.report_exception import report_exception
from neteye.node.models import Node

management_bp = bp_factory("management")


def _render_pool():
    return render_template(
        "management/connection_pool_index.html", connections=connection_pool.snapshot()
    )


def _find_node(ip_address):
    node = Node.query.filter(Node.ip_address == ip_address).first()
    if node is None:
        flash(f"No node with IP address {ip_address}", "danger")
    return node


@management_bp.route("/connection_pool")
@auth_required()
def connection_pool_index():
    return _render_pool()


@management_bp.route("/connection_pool/<ip_address>_<driver_type>/recreate")
@auth_required()
def connection_pool_reconnect(ip_address, driver_type):
    node = _find_node(ip_address)
    if node is not None:
        try:
            connection_pool.recreate_connection(node, driver_type)
        except ConnectionBusyError as err:
            flash(str(err), "warning")
        except Exception as err:
            report_exception(err, f"Error recreating {driver_type} session to {ip_address}")
    return _render_pool()


@management_bp.route("/connection_pool/<ip_address>_<driver_type>/delete", methods=["POST"])
@auth_required()
def connection_pool_delete(ip_address, driver_type):
    node = _find_node(ip_address)
    if node is not None:
        connection_pool.delete_connection(node, driver_type)
    return _render_pool()
