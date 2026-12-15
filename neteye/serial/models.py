from sqlalchemy import (Boolean, Column, DateTime, Float, ForeignKey, Integer,
                        String)
from sqlalchemy.orm import relationship

from neteye.base.models import Base
from neteye.extensions import db


class SerialValidationError(ValueError):
    """A serial entered by hand (web form or API) is not valid."""


class Serial(Base):
    __tablename__ = "serials"

    ATTRIBUTES = {"serial_number", "product_id", "description", "node_id"}
    KEY = "serial_number"

    serial_number = Column(String, nullable=False)
    product_id = Column(String)
    description = Column(String, default="")
    node_id = Column(String, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    node = relationship("Node", back_populates="serials")

    def __repr__(self):
        return "serial_id={id} serial_number={serial_number} product_id={product_id} node_id={node_id}".format(
            id=self.id,
            serial_number=self.serial_number,
            product_id=self.product_id,
            node_id=self.node_id,
        )

    @staticmethod
    def validate_fields(node_id, serial_number):
        """Check the fields a hand-entered serial must have; raises SerialValidationError.

        The import skips this: it may store parts without a serial number. A hand-entered row is
        only useful with one, and an unknown node_id would leave a row no list shows (SQLite does
        not enforce the foreign key).
        """
        # Imported here: neteye.node.models imports this module.
        from neteye.node.models import Node

        if not node_id:
            raise SerialValidationError("Select a node.")
        if not isinstance(node_id, str):
            raise SerialValidationError("The node id must be a string.")
        if db.session.get(Node, node_id) is None:
            raise SerialValidationError(f"The node {node_id!r} is not registered.")
        if not isinstance(serial_number, str) or not serial_number.strip():
            raise SerialValidationError("Enter a serial number.")

    @staticmethod
    def exists(serial_number):
        return Serial.query.filter_by(serial_number=serial_number).scalar() != None

    def to_dict(self):
        return {
            "id": self.id,
            "serial_number": self.serial_number,
            "product_id": self.product_id,
            "description": self.description,
            "node_id": self.node_id,
        }