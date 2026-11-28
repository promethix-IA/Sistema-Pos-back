import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from client.infrastructure.models.client_model import ClientModel, ClientPurchaseModel
from credit.infrastructure.repositories.credit_repository import CreditRepository
from inventory.infrastructure.repositories.inventory_repository import record_movement
from product.infrastructure.models.product_model import ProductModel
from product.infrastructure.repositories.product_repository import to_product
from sale.infrastructure.models.sale_model import SaleItemModel, SaleModel
from shared.clock import BOGOTA, money, now_bogota, qty
from shared.exceptions import NotFoundError, ValidationError
from shift.infrastructure.models.shift_model import CashShiftModel

WEEKDAYS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
MONTHS = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
PAYMENT_METHODS = {"efectivo", "tarjeta", "transferencia", "credito", "mixto"}
PHONE_CATEGORY_HINTS = (
    "celular",
    "celulares",
    "telefono",
    "teléfono",
    "telefonos",
    "teléfonos",
    "smartphone",
    "smartphones",
    "movil",
    "móvil",
    "moviles",
    "móviles",
)


def product_requires_imei(category: str = "", name: str = "") -> bool:
    blob = f"{category} {name}".casefold()
    return any(hint in blob for hint in PHONE_CATEGORY_HINTS)


def category_requires_imei(category: str) -> bool:
    return product_requires_imei(category)


def _digitos_imei(chunk: str) -> str:
    digits = re.sub(r"\D", "", chunk or "")
    if not digits:
        return ""
    if not 14 <= len(digits) <= 16:
        raise ValidationError("El IMEI debe tener entre 14 y 16 dígitos.")
    return digits


def normalize_imeis(raw: str | None, units: int, product_name: str) -> str:
    """Un IMEI obligatorio por unidad. El segundo IMEI de esa unidad es opcional."""
    expected = max(1, units)
    groups = [group.strip() for group in re.split(r"[;\n]+", raw or "") if group.strip()]
    if len(groups) == 1 and expected > 1:
        partes = [part.strip() for part in groups[0].split("/") if part.strip()]
        if len(partes) == expected:
            groups = partes
    if len(groups) != expected:
        if expected == 1:
            raise ValidationError(f"Indica el IMEI de {product_name}.")
        raise ValidationError(f"Indica {expected} IMEI de {product_name}, uno por cada unidad.")
    saved: list[str] = []
    for group in groups:
        parts = [part.strip() for part in group.split("/") if part.strip()]
        if not parts:
            raise ValidationError(f"Indica el IMEI de {product_name}.")
        if len(parts) > 2:
            raise ValidationError(f"{product_name} solo admite dos IMEI por unidad.")
        first = _digitos_imei(parts[0])
        if not first:
            raise ValidationError(f"Indica el IMEI de {product_name}.")
        second = _digitos_imei(parts[1]) if len(parts) > 1 else ""
        saved.append(f"{first} / {second}" if second else first)
    return " ; ".join(saved)


def _item_discount_amount(item: SaleItemModel, sold_qty: float) -> float:
    """Descuento en pesos de la línea. Soporta filas viejas con solo porcentaje."""
    try:
        amount = float(getattr(item, "discount_amount", 0) or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if amount > 0:
        return money(amount)
    try:
        percent = float(getattr(item, "discount_percent", 0) or 0)
    except (TypeError, ValueError):
        percent = 0.0
    if percent <= 0 or sold_qty <= 0:
        return 0.0
    return money(money(item.unit_price) * sold_qty * (percent / 100))


class SaleRepository:
    def __init__(self, session: Session, user_id: int):
        self.session = session
        self.user_id = user_id

    def confirm(self, data: dict) -> dict:
        payment = (data.get("payment") or "").strip().lower()
        if payment not in PAYMENT_METHODS:
            raise ValidationError("Método de pago inválido")
        if not data["items"]:
            raise ValidationError("El carrito está vacío")

        shift = self.session.scalars(
            select(CashShiftModel)
            .where(CashShiftModel.user_id == self.user_id, CashShiftModel.status == "open")
            .order_by(CashShiftModel.id.desc())
        ).first()
        if shift is None:
            raise ValidationError("Debes abrir un turno en Cierre de caja antes de vender")

        current = now_bogota()
        product_ids = [item["productId"] for item in data["items"]]
        products = {
            product.id: product
            for product in self.session.scalars(
                select(ProductModel).where(
                    ProductModel.user_id == self.user_id,
                    ProductModel.id.in_(product_ids),
                )
            ).all()
        }
        line_totals = []
        for item in data["items"]:
            product = products.get(item["productId"])
            if product is None:
                raise NotFoundError("Producto no encontrado")
            amount = qty(item["qty"])
            tracks = bool(getattr(product, "tracks_inventory", True))
            sale_mode = (getattr(product, "sale_mode", None) or "unidad").strip().lower()
            if sale_mode == "unidad":
                tracks = True
            if tracks and qty(product.stock) < amount:
                raise ValidationError(f"Sin stock suficiente de {product.name}")
            weight = item.get("weight")
            if sale_mode == "granel" and weight is None:
                weight = amount
            imei = ""
            if product_requires_imei(product.category, product.name):
                if sale_mode == "granel":
                    raise ValidationError(f"{product.name} es un celular: véndelo por unidades, no a granel.")
                units = int(amount)
                if qty(amount) != units:
                    raise ValidationError(f"La cantidad de {product.name} debe ser un número entero.")
                imei = normalize_imeis(item.get("imei"), units, product.name)
            unit_price = money(product.sell_price)
            gross = money(unit_price * amount)
            try:
                if item.get("discount") is None and item.get("discountPercent") is not None:
                    pct = float(item.get("discountPercent") or 0)
                    if pct < 0 or pct > 100:
                        raise ValidationError(f"El descuento de {product.name} debe estar entre 0% y 100%")
                    discount_amount = money(gross * (pct / 100))
                else:
                    discount_amount = float(item.get("discount") or 0)
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"Descuento inválido en {product.name}") from exc
            if discount_amount < 0:
                raise ValidationError(f"El descuento de {product.name} no puede ser negativo")
            if discount_amount > gross:
                raise ValidationError(f"El descuento de {product.name} no puede superar el total de la línea")
            discount_amount = money(discount_amount)
            line_total = money(gross - discount_amount)
            line_totals.append((product, amount, weight, tracks, unit_price, discount_amount, line_total, imei))

        total = round(sum(line[6] for line in line_totals), 2)
        amounts = _payment_breakdown(payment, total, data)
        client_id = data.get("clientId")
        if amounts["credito"] > 0 and not client_id:
            raise ValidationError("Las ventas a crédito requieren un cliente")
        if client_id is not None:
            client = self.session.get(ClientModel, client_id)
            if client is None or client.user_id != self.user_id:
                raise NotFoundError("Cliente no encontrado")

        sale = SaleModel(
            user_id=self.user_id,
            ticket=f"TMP-{uuid4().hex[:12]}",
            client_id=client_id,
            shift_id=shift.id,
            payment=payment,
            total=total,
            amount_efectivo=amounts["efectivo"],
            amount_tarjeta=amounts["tarjeta"],
            amount_transferencia=amounts["transferencia"],
            amount_credito=amounts["credito"],
            status="completed",
            sold_at=current,
        )
        self.session.add(sale)
        self.session.flush()
        sale.ticket = f"VTA-{sale.id:06d}"

        names = []
        for product, amount, weight, tracks, unit_price, discount_amount, line_total, imei in line_totals:
            if tracks:
                product.stock = max(0, qty(product.stock) - amount)
                product.updated_at = current
                record_movement(
                    self.session,
                    product,
                    "SALIDA_VENTA",
                    -amount,
                    f"Venta {sale.ticket}",
                    sale.ticket,
                    current,
                )
            self.session.add(
                SaleItemModel(
                    sale_id=sale.id,
                    product_id=product.id,
                    product_name=product.name,
                    qty=amount,
                    cancelled_qty=0,
                    weight=weight,
                    unit_price=unit_price,
                    discount_percent=0,
                    discount_amount=discount_amount,
                    line_total=line_total,
                    imei=imei,
                )
            )
            names.append(f"{product.name} ×{amount:g}")

        if sale.client_id is not None:
            client = self.session.get(ClientModel, sale.client_id)
            client.total_bought = money(client.total_bought) + total
            client.last_purchase = current.date()
            client.updated_at = current
            self.session.add(
                ClientPurchaseModel(
                    client_id=client.id,
                    purchased_on=current.date(),
                    items=", ".join(names),
                    total=total,
                )
            )

        if amounts["credito"] > 0:
            CreditRepository(self.session, self.user_id).create_from_sale(
                sale.id, int(sale.client_id), sale.ticket, amounts["credito"]
            )

        self.session.commit()
        self.session.refresh(sale)
        return {
            "id": sale.id,
            "ticket": sale.ticket,
            "total": money(sale.total),
            "payment": sale.payment,
            "amounts": {
                "efectivo": money(sale.amount_efectivo),
                "tarjeta": money(sale.amount_tarjeta),
                "transferencia": money(sale.amount_transferencia),
                "credito": money(sale.amount_credito),
            },
            "soldAt": sale.sold_at.isoformat(),
            "store": "Tienda Central",
        }

    def list_by_date(self, day: date) -> list[dict]:
        start = datetime.combine(day, time.min, tzinfo=BOGOTA)
        end = start + timedelta(days=1)
        sales = list(
            self.session.scalars(
                select(SaleModel)
                .where(
                    SaleModel.user_id == self.user_id,
                    SaleModel.sold_at >= start,
                    SaleModel.sold_at < end,
                )
                .order_by(SaleModel.sold_at.desc(), SaleModel.id.desc())
            ).all()
        )
        return [self._to_sale_detail(sale) for sale in sales]

    def cancel_sale(self, sale_id: int, reason: str = "") -> dict:
        sale = self._get_sale(sale_id)
        items = self._items_for(sale_id)
        returns = []
        for item in items:
            remaining = qty(item.qty) - qty(item.cancelled_qty)
            if remaining > 0:
                returns.append({"itemId": item.id, "qty": remaining})
        if not returns:
            raise ValidationError("La venta ya está completamente cancelada")
        return self._apply_returns(sale, items, returns, reason or "Cancelación total de la venta")

    def return_items(self, sale_id: int, data: dict) -> dict:
        sale = self._get_sale(sale_id)
        items = self._items_for(sale_id)
        returns = data.get("items") or []
        if not returns:
            raise ValidationError("Indica al menos un producto a devolver")
        reason = (data.get("reason") or "").strip() or "Devolución parcial"
        return self._apply_returns(sale, items, returns, reason)

    def _apply_returns(
        self,
        sale: SaleModel,
        items: list[SaleItemModel],
        returns: list[dict],
        reason: str,
    ) -> dict:
        if (sale.status or "completed") == "cancelled":
            raise ValidationError("La venta ya está cancelada")

        by_id = {item.id: item for item in items}
        current = now_bogota()
        refunded = 0.0
        product_ids = [item.product_id for item in items if item.product_id]
        products = {
            product.id: product
            for product in self.session.scalars(select(ProductModel).where(ProductModel.id.in_(product_ids))).all()
        } if product_ids else {}

        for entry in returns:
            item = by_id.get(int(entry["itemId"]))
            if item is None:
                raise NotFoundError("Producto de la venta no encontrado")
            amount = qty(entry["qty"])
            if amount <= 0:
                raise ValidationError("La cantidad a devolver debe ser mayor a 0")
            remaining = qty(qty(item.qty) - qty(item.cancelled_qty))
            if amount > remaining:
                raise ValidationError(f"Solo puedes devolver hasta {remaining:g} de {item.product_name}")

            item.cancelled_qty = qty(qty(item.cancelled_qty) + amount)
            unit = money(item.unit_price)
            sold = qty(item.qty)
            discount_amount = _item_discount_amount(item, sold)
            gross = money(unit * sold)
            net = money(max(0, gross - discount_amount))
            effective_unit = money(net / sold) if sold else unit
            refunded = round(refunded + effective_unit * amount, 2)
            remaining_after = qty(sold - qty(item.cancelled_qty))
            item.line_total = money(effective_unit * remaining_after)

            product = products.get(item.product_id) if item.product_id else None
            if product is not None:
                tracks = bool(getattr(product, "tracks_inventory", True))
                sale_mode = (getattr(product, "sale_mode", None) or "unidad").strip().lower()
                if sale_mode == "unidad":
                    tracks = True
                if tracks:
                    product.stock = qty(product.stock) + amount
                    product.updated_at = current
                    record_movement(
                        self.session,
                        product,
                        "ENTRADA_DEVOLUCION",
                        amount,
                        f"{reason} · {sale.ticket}",
                        sale.ticket,
                        current,
                    )

        sale.total = money(max(0, money(sale.total) - refunded))
        sale.status = self._status_from_items(items)

        if sale.client_id is not None and refunded:
            client = self.session.get(ClientModel, sale.client_id)
            if client is not None:
                client.total_bought = max(0, money(client.total_bought) - refunded)
                client.updated_at = current

        self.session.commit()
        self.session.refresh(sale)
        detail = self._to_sale_detail(sale)
        detail["refunded"] = refunded
        return detail

    def _get_sale(self, sale_id: int) -> SaleModel:
        sale = self.session.get(SaleModel, sale_id)
        if sale is None or sale.user_id != self.user_id:
            raise NotFoundError("Venta no encontrada")
        return sale

    def _items_for(self, sale_id: int) -> list[SaleItemModel]:
        return list(
            self.session.scalars(
                select(SaleItemModel).where(SaleItemModel.sale_id == sale_id).order_by(SaleItemModel.id.asc())
            ).all()
        )

    def _status_from_items(self, items: list[SaleItemModel]) -> str:
        if not items:
            return "cancelled"
        all_cancelled = all(qty(item.cancelled_qty) >= qty(item.qty) for item in items)
        if all_cancelled:
            return "cancelled"
        any_cancelled = any(qty(item.cancelled_qty) > 0 for item in items)
        return "partially_cancelled" if any_cancelled else "completed"

    def _to_sale_detail(self, sale: SaleModel) -> dict:
        items = self._items_for(sale.id)
        client_name = None
        client_id_number = None
        client_address = None
        if sale.client_id is not None:
            client = self.session.get(ClientModel, sale.client_id)
            if client is not None:
                client_name = client.name
                client_id_number = client.id_number or None
                client_address = client.address or None
        mapped = []
        for item in items:
            sold = qty(item.qty)
            cancelled = qty(item.cancelled_qty)
            active = qty(sold - cancelled)
            unit = money(item.unit_price)
            discount_amount = _item_discount_amount(item, sold)
            gross = money(unit * sold)
            net = money(max(0, gross - discount_amount))
            effective_unit = money(net / sold) if sold else unit
            mapped.append(
                {
                    "id": item.id,
                    "productId": item.product_id,
                    "productName": item.product_name,
                    "qty": sold,
                    "cancelledQty": cancelled,
                    "activeQty": active,
                    "weight": qty(item.weight) if item.weight is not None else None,
                    "unitPrice": unit,
                    "discount": money(discount_amount * (active / sold)) if sold else 0.0,
                    "lineTotal": money(effective_unit * active),
                    "imei": getattr(item, "imei", "") or "",
                }
            )
        return {
            "id": sale.id,
            "ticket": sale.ticket,
            "clientId": sale.client_id,
            "clientName": client_name,
            "clientIdNumber": client_id_number,
            "clientAddress": client_address,
            "shiftId": getattr(sale, "shift_id", None),
            "payment": sale.payment,
            "total": money(sale.total),
            "amounts": {
                "efectivo": money(getattr(sale, "amount_efectivo", 0) or 0),
                "tarjeta": money(getattr(sale, "amount_tarjeta", 0) or 0),
                "transferencia": money(getattr(sale, "amount_transferencia", 0) or 0),
                "credito": money(getattr(sale, "amount_credito", 0) or 0),
            },
            "status": sale.status or "completed",
            "soldAt": sale.sold_at.isoformat(),
            "items": mapped,
        }

    def dashboard(self) -> dict:
        today = now_bogota().date()
        week_start = today - timedelta(days=today.weekday())
        year_start = today.replace(month=1, day=1)
        sales = list(self.session.scalars(select(SaleModel).where(SaleModel.user_id == self.user_id)).all())

        def on(sale: SaleModel):
            return sale.sold_at.astimezone(now_bogota().tzinfo).date()

        today_total = sum(money(sale.total) for sale in sales if on(sale) == today)
        yesterday = today - timedelta(days=1)
        yesterday_total = sum(money(sale.total) for sale in sales if on(sale) == yesterday)
        week_total = sum(money(sale.total) for sale in sales if week_start <= on(sale) <= today)
        previous_week_start = week_start - timedelta(days=7)
        previous_week_total = sum(
            money(sale.total) for sale in sales if previous_week_start <= on(sale) < week_start
        )
        year_total = sum(money(sale.total) for sale in sales if on(sale) >= year_start)

        week_series = []
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            amount = sum(money(sale.total) for sale in sales if on(sale) == day)
            label = "Hoy" if day == today else WEEKDAYS[offset]
            week_series.append({"label": label, "amount": amount})
            if day == today:
                break

        month_amounts: dict[int, float] = defaultdict(float)
        for sale in sales:
            sold = on(sale)
            if sold.year == today.year:
                month_amounts[sold.month] += money(sale.total)
        year_series = [
            {"label": MONTHS[month - 1], "amount": month_amounts[month]}
            for month in range(1, today.month + 1)
        ]

        qty_by_product: dict[int, float] = defaultdict(float)
        sale_ids = [sale.id for sale in sales]
        items = (
            self.session.scalars(select(SaleItemModel).where(SaleItemModel.sale_id.in_(sale_ids))).all()
            if sale_ids
            else []
        )
        for item in items:
            if item.product_id:
                active = qty(item.qty) - qty(getattr(item, "cancelled_qty", 0) or 0)
                if active > 0:
                    qty_by_product[item.product_id] += active
        products = list(self.session.scalars(select(ProductModel).where(ProductModel.user_id == self.user_id)).all())
        if qty_by_product:
            ranked = sorted(products, key=lambda product: qty_by_product.get(product.id, 0), reverse=True)
        else:
            ranked = sorted(products, key=lambda product: money(product.sell_price), reverse=True)

        return {
            "dateLabel": today.strftime("%Y-%m-%d"),
            "today": today_total,
            "week": week_total,
            "year": year_total,
            "todayChange": _change(today_total, yesterday_total, "ayer"),
            "weekChange": _change(week_total, previous_week_total, "semana pasada"),
            "weekSeries": week_series,
            "yearSeries": year_series,
            "topProducts": [to_product(product) for product in ranked[:5]],
            "lowStock": [
                to_product(product)
                for product in products
                if bool(getattr(product, "tracks_inventory", True)) and qty(product.stock) < 5
            ],
        }


def _payment_breakdown(payment: str, total: float, data: dict) -> dict[str, float]:
    raw = data.get("amounts") or {}
    if payment == "mixto":
        amounts = {
            "efectivo": money(raw.get("efectivo") or 0),
            "tarjeta": money(raw.get("tarjeta") or 0),
            "transferencia": money(raw.get("transferencia") or 0),
            "credito": money(raw.get("credito") or 0),
        }
        if any(value < 0 for value in amounts.values()):
            raise ValidationError("Los montos de pago no pueden ser negativos")
        paid = round(sum(amounts.values()), 2)
        if abs(paid - total) > 0.01:
            raise ValidationError(f"La suma de pagos ({paid}) debe igualar el total ({total})")
        if paid <= 0:
            raise ValidationError("Indica cómo se paga la venta mixta")
        return amounts

    amounts = {"efectivo": 0.0, "tarjeta": 0.0, "transferencia": 0.0, "credito": 0.0}
    amounts[payment] = money(total)
    return amounts


def _change(current: float, previous: float, label: str) -> str:
    if previous == 0:
        return "Sin comparación" if current == 0 else f"+100% vs {label}"
    percent = round((current - previous) / previous * 100)
    sign = "+" if percent >= 0 else ""
    return f"{sign}{percent}% vs {label}"
