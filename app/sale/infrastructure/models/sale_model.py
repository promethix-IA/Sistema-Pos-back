from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint

from db.database import Base


class SaleModel(Base):
    __tablename__ = "sales"
    __table_args__ = (UniqueConstraint("user_id", "ticket", name="sales_user_ticket_key"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    ticket = Column(String(40), nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True)
    shift_id = Column(Integer, ForeignKey("cash_shifts.id", ondelete="SET NULL"), nullable=True)
    payment = Column(String(20), nullable=False)
    total = Column(Numeric(14, 2), nullable=False)
    amount_efectivo = Column(Numeric(14, 2), nullable=False, default=0)
    amount_tarjeta = Column(Numeric(14, 2), nullable=False, default=0)
    amount_transferencia = Column(Numeric(14, 2), nullable=False, default=0)
    amount_credito = Column(Numeric(14, 2), nullable=False, default=0)
    status = Column(String(30), nullable=False, default="completed")
    sold_at = Column(DateTime(timezone=True), nullable=False)


class SaleItemModel(Base):
    __tablename__ = "sale_items"

    id = Column(Integer, primary_key=True)
    sale_id = Column(Integer, ForeignKey("sales.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="SET NULL"), nullable=True)
    product_name = Column(String(200), nullable=False)
    qty = Column(Numeric(12, 3), nullable=False)
    cancelled_qty = Column(Numeric(12, 3), nullable=False, default=0)
    weight = Column(Numeric(12, 3), nullable=True)
    unit_price = Column(Numeric(14, 2), nullable=False)
    discount_percent = Column(Numeric(5, 2), nullable=False, default=0)  # legado
    discount_amount = Column(Numeric(14, 2), nullable=False, default=0)
    line_total = Column(Numeric(14, 2), nullable=False)
    imei = Column(String(500), nullable=False, default="")
