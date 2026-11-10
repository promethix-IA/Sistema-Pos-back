"""Foto de los datos del negocio que recibe el asistente.

Solo lectura. Todo se filtra por el negocio (tenant) y por el rol de quien pregunta:
un cajero no ve costos ni inventario, y el rol inventario no ve caja, créditos ni clientes.
No se envían datos personales de clientes (teléfono, correo, documento, dirección).
"""

import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from client.infrastructure.models.client_model import ClientModel
from credit.infrastructure.models.credit_model import CreditDebtModel
from product.infrastructure.models.product_model import ProductModel
from sale.infrastructure.models.sale_model import SaleItemModel, SaleModel
from shared.clock import BOGOTA, money, now_bogota, qty
from shared.tenancy import ROLE_CASHIER, ROLE_INVENTORY, ROLE_MANAGER, ROLE_OWNER
from shift.infrastructure.models.shift_model import CashShiftModel
from shift.infrastructure.repositories.shift_repository import ShiftRepository
from supplier.infrastructure.models.supplier_model import SupplierModel

LOW_STOCK = 5
TOP_LIMIT = 10
MATCH_LIMIT = 15
DAILY_DAYS = 31
MONTHS = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
WEEKDAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
METHODS = ("efectivo", "tarjeta", "transferencia", "credito")
STOPWORDS = {
    "que", "qué", "cual", "cuál", "cuanto", "cuánto", "cuanta", "cuántos", "cuantos", "como", "cómo",
    "hay", "tengo", "tiene", "del", "las", "los", "una", "uno", "por", "para", "con", "sin", "mas",
    "más", "hoy", "ayer", "mes", "semana", "venta", "ventas", "vendi", "vendí", "vendido", "producto",
    "productos", "stock", "cliente", "clientes", "debe", "deben", "queda", "quedan", "este", "esta",
    "esto", "ese", "esa", "año", "dia", "día", "dias", "días", "precio", "cuesta", "cuestan",
}

# Qué secciones ve cada rol (igual que los módulos del menú del front).
SECTIONS = {
    ROLE_OWNER: {"ventas", "costos", "inventario", "caja", "creditos", "clientes", "proveedores"},
    ROLE_MANAGER: {"ventas", "costos", "inventario", "caja", "creditos", "clientes", "proveedores"},
    ROLE_CASHIER: {"ventas", "caja", "creditos", "clientes"},
    ROLE_INVENTORY: {"ventas", "inventario", "proveedores"},
}


def sections_for(role: str) -> set[str]:
    return SECTIONS.get(role, set())


def build_context(session: Session, tenant_id: int, role: str, question: str) -> dict:
    sections = sections_for(role)
    now = now_bogota()
    today = now.date()
    context: dict = {
        "ahora": f"{WEEKDAYS[today.weekday()]} {today.isoformat()} {now.strftime('%H:%M')} (hora Colombia)",
        "moneda": "COP",
        "rol_de_quien_pregunta": role,
        "secciones_que_puede_ver": sorted(sections),
    }
    words = _keywords(question)

    products = list(session.scalars(select(ProductModel).where(ProductModel.user_id == tenant_id)).all())
    sold_30 = _sold_by_product(session, tenant_id, today - timedelta(days=29), today)

    if "ventas" in sections:
        context["ventas"] = _sales(session, tenant_id, today)
        context["ventas"]["mas_vendidos_30_dias"] = [
            {"producto": name, "cantidad": round(row["qty"], 3), "ingreso": money(row["revenue"])}
            for name, row in sorted(sold_30.items(), key=lambda item: item[1]["revenue"], reverse=True)[:TOP_LIMIT]
        ]
        if "costos" in sections:
            context["ventas"]["ganancia_estimada"] = _profit(session, tenant_id, today)

    if "inventario" in sections:
        context["inventario"] = _inventory(products, sold_30, with_cost="costos" in sections)

    if "caja" in sections:
        context["caja"] = _cash(session, tenant_id)

    if "creditos" in sections:
        context["creditos"] = _credits(session, tenant_id)

    if "clientes" in sections:
        context["clientes"] = _clients(session, tenant_id, today, words)

    if "proveedores" in sections:
        suppliers = session.execute(
            select(SupplierModel.name, SupplierModel.products).where(SupplierModel.user_id == tenant_id)
        ).all()
        context["proveedores"] = {
            "total": len(suppliers),
            "lista": [
                {"nombre": name, "productos": (items or "")[:120]} for name, items in suppliers[:30]
            ],
        }

    matches = _matching_products(products, sold_30, words, sections)
    if matches:
        context["productos_mencionados_en_la_pregunta"] = matches
    return context


# --------------------------------------------------------------------- ventas


def _day_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    return (
        datetime.combine(start, time.min, tzinfo=BOGOTA),
        datetime.combine(end + timedelta(days=1), time.min, tzinfo=BOGOTA),
    )


def _local_day(value: datetime) -> date:
    if value.tzinfo is None:
        return value.date()
    return value.astimezone(BOGOTA).date()


def _sales(session: Session, tenant_id: int, today: date) -> dict:
    year_start = today.replace(month=1, day=1)
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    since = min(year_start, last_month_start, today - timedelta(days=DAILY_DAYS))
    start, end = _day_bounds(since, today)
    rows = session.execute(
        select(
            SaleModel.sold_at,
            SaleModel.total,
            SaleModel.amount_efectivo,
            SaleModel.amount_tarjeta,
            SaleModel.amount_transferencia,
            SaleModel.amount_credito,
            SaleModel.status,
        ).where(
            SaleModel.user_id == tenant_id,
            SaleModel.sold_at >= start,
            SaleModel.sold_at < end,
        )
    ).all()

    by_day: dict[date, dict] = defaultdict(lambda: {"total": 0.0, "count": 0, **{m: 0.0 for m in METHODS}})
    cancelled_today = 0
    for sold_at, total, cash, card, transfer, credit, status in rows:
        day = _local_day(sold_at)
        if (status or "completed") == "cancelled":
            if day == today:
                cancelled_today += 1
            continue
        bucket = by_day[day]
        bucket["total"] += money(total)
        bucket["count"] += 1
        bucket["efectivo"] += money(cash)
        bucket["tarjeta"] += money(card)
        bucket["transferencia"] += money(transfer)
        bucket["credito"] += money(credit)

    def period(first: date, last: date) -> dict:
        total = 0.0
        count = 0
        methods = {m: 0.0 for m in METHODS}
        for day, bucket in by_day.items():
            if first <= day <= last:
                total += bucket["total"]
                count += bucket["count"]
                for m in METHODS:
                    methods[m] += bucket[m]
        return {
            "desde": first.isoformat(),
            "hasta": last.isoformat(),
            "total": money(total),
            "numero_ventas": count,
            "ticket_promedio": money(total / count) if count else 0,
            "por_metodo_pago": {m: money(v) for m, v in methods.items()},
        }

    week_start = today - timedelta(days=today.weekday())
    yesterday = today - timedelta(days=1)
    daily = []
    for offset in range(DAILY_DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        bucket = by_day.get(day)
        daily.append({
            "fecha": day.isoformat(),
            "dia": WEEKDAYS[day.weekday()],
            "total": money(bucket["total"]) if bucket else 0,
            "numero_ventas": bucket["count"] if bucket else 0,
        })

    monthly = defaultdict(float)
    for day, bucket in by_day.items():
        if day.year == today.year:
            monthly[day.month] += bucket["total"]

    return {
        "hoy": period(today, today) | {"ventas_canceladas_hoy": cancelled_today},
        "ayer": period(yesterday, yesterday),
        "esta_semana": period(week_start, today),
        "semana_pasada": period(week_start - timedelta(days=7), week_start - timedelta(days=1)),
        "este_mes": period(month_start, today),
        "mes_pasado": period(last_month_start, last_month_end),
        "este_año": period(year_start, today),
        "por_dia_ultimos_31_dias": daily,
        "por_mes_este_año": [
            {"mes": MONTHS[month - 1], "total": money(monthly[month])} for month in range(1, today.month + 1)
        ],
    }


def _sold_by_product(session: Session, tenant_id: int, first: date, last: date) -> dict[str, dict]:
    start, end = _day_bounds(first, last)
    rows = session.execute(
        select(SaleItemModel.product_id, SaleItemModel.product_name, SaleItemModel.qty,
               SaleItemModel.cancelled_qty, SaleItemModel.unit_price)
        .join(SaleModel, SaleModel.id == SaleItemModel.sale_id)
        .where(SaleModel.user_id == tenant_id, SaleModel.sold_at >= start, SaleModel.sold_at < end)
    ).all()
    sold: dict[str, dict] = defaultdict(lambda: {"qty": 0.0, "revenue": 0.0, "product_id": None})
    for product_id, name, amount, cancelled, unit_price in rows:
        active = qty(amount) - qty(cancelled or 0)
        if active <= 0:
            continue
        row = sold[name]
        row["qty"] += active
        row["revenue"] += money(unit_price) * active
        row["product_id"] = row["product_id"] or product_id
    return dict(sold)


def _profit(session: Session, tenant_id: int, today: date) -> dict:
    """Ganancia aproximada: precio vendido menos el costo de compra ACTUAL del producto."""
    month_start = today.replace(day=1)
    start, end = _day_bounds(month_start, today)
    rows = session.execute(
        select(SaleModel.sold_at, SaleItemModel.qty, SaleItemModel.cancelled_qty,
               SaleItemModel.unit_price, ProductModel.buy_price)
        .join(SaleModel, SaleModel.id == SaleItemModel.sale_id)
        .outerjoin(ProductModel, ProductModel.id == SaleItemModel.product_id)
        .where(SaleModel.user_id == tenant_id, SaleModel.sold_at >= start, SaleModel.sold_at < end)
    ).all()
    today_profit = 0.0
    month_profit = 0.0
    for sold_at, amount, cancelled, unit_price, buy_price in rows:
        active = qty(amount) - qty(cancelled or 0)
        if active <= 0:
            continue
        gain = (money(unit_price) - money(buy_price or 0)) * active
        month_profit += gain
        if _local_day(sold_at) == today:
            today_profit += gain
    return {
        "nota": "Aproximada: usa el precio de compra actual de cada producto.",
        "hoy": money(today_profit),
        "este_mes": money(month_profit),
    }


# ----------------------------------------------------------------- inventario


def _tracks(product: ProductModel) -> bool:
    mode = (product.sale_mode or "unidad").strip().lower()
    return True if mode == "unidad" else bool(product.tracks_inventory)


def _product_row(product: ProductModel, sold_30: dict[str, dict], with_cost: bool) -> dict:
    row = {
        "nombre": product.name,
        "codigo": product.code,
        "categoria": product.category,
        "precio_venta": money(product.sell_price),
        "stock": qty(product.stock) if _tracks(product) else "no controla inventario",
        "vendido_30_dias": round(sold_30.get(product.name, {}).get("qty", 0), 3),
    }
    if with_cost:
        row["precio_compra"] = money(product.buy_price)
    return row


def _inventory(products: list[ProductModel], sold_30: dict[str, dict], with_cost: bool) -> dict:
    tracked = [product for product in products if _tracks(product)]
    out = [product for product in tracked if qty(product.stock) <= 0]
    low = [product for product in tracked if 0 < qty(product.stock) < LOW_STOCK]
    sold_ids = {row["product_id"] for row in sold_30.values() if row["product_id"]}
    idle = [product for product in tracked if qty(product.stock) > 0 and product.id not in sold_ids]
    categories: dict[str, int] = defaultdict(int)
    for product in products:
        categories[product.category or "Sin categoría"] += 1

    data = {
        "total_productos": len(products),
        "productos_por_categoria": dict(sorted(categories.items(), key=lambda item: item[1], reverse=True)),
        "agotados": {"total": len(out), "lista": [p.name for p in out[:40]]},
        "stock_bajo_menos_de_5": {
            "total": len(low),
            "lista": [{"nombre": p.name, "stock": qty(p.stock)} for p in sorted(low, key=lambda p: qty(p.stock))[:40]],
        },
        "sin_ventas_en_30_dias_con_stock": {
            "total": len(idle),
            "lista": [{"nombre": p.name, "stock": qty(p.stock)} for p in idle[:20]],
        },
        "valor_inventario_a_precio_venta": money(sum(qty(p.stock) * money(p.sell_price) for p in tracked)),
    }
    if with_cost:
        data["valor_inventario_a_costo"] = money(sum(qty(p.stock) * money(p.buy_price) for p in tracked))
    return data


def _keywords(question: str) -> list[str]:
    words = re.findall(r"[\wáéíóúñü]+", (question or "").lower())
    return [word for word in words if len(word) >= 3 and word not in STOPWORDS and not word.isdigit()][:8]


def _fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text or "")
    return "".join(char for char in normalized if not unicodedata.combining(char)).lower()


def _matching_products(products: list[ProductModel], sold_30: dict[str, dict], words: list[str], sections: set[str]) -> list[dict]:
    if not words or not ({"inventario", "ventas"} & sections):
        return []
    folded = [_fold(word) for word in words]
    scored = []
    for product in products:
        haystack = _fold(f"{product.name} {product.code} {product.category}")
        score = sum(1 for word in folded if word in haystack)
        if score:
            scored.append((score, product))
    scored.sort(key=lambda item: item[0], reverse=True)
    with_cost = "costos" in sections
    return [_product_row(product, sold_30, with_cost) for _, product in scored[:MATCH_LIMIT]]


# ---------------------------------------------------- caja, créditos, clientes


def _cash(session: Session, tenant_id: int) -> dict:
    repository = ShiftRepository(session, tenant_id)
    current = repository.current()
    closed = list(session.scalars(
        select(CashShiftModel.id)
        .where(CashShiftModel.user_id == tenant_id, CashShiftModel.status == "closed")
        .order_by(CashShiftModel.closed_at.desc(), CashShiftModel.id.desc())
        .limit(5)
    ).all())

    def compact(summary: dict) -> dict:
        return {
            "abierto": summary.get("openedAt"),
            "cerrado": summary.get("closedAt"),
            "efectivo_inicial": summary.get("openingCash"),
            "numero_ventas": summary.get("salesCount"),
            "total_ventas": summary.get("salesTotal"),
            "por_metodo_pago": summary.get("byMethod"),
            "abonos_de_creditos": summary.get("creditCollections"),
            "efectivo_esperado_en_caja": summary.get("expectedCash"),
            "efectivo_contado": summary.get("countedCash"),
            "diferencia": summary.get("difference"),
            "ventas_por_categoria": (summary.get("byCategory") or [])[:8],
        }

    return {
        "turno_abierto": compact(current) if current else None,
        "ultimos_turnos_cerrados": [compact(repository.summary(shift_id)) for shift_id in closed],
    }


def _credits(session: Session, tenant_id: int) -> dict:
    rows = session.execute(
        select(CreditDebtModel.total, CreditDebtModel.paid, CreditDebtModel.created_at,
               CreditDebtModel.ticket, ClientModel.name)
        .outerjoin(ClientModel, ClientModel.id == CreditDebtModel.client_id)
        .where(CreditDebtModel.user_id == tenant_id, CreditDebtModel.status != "paid")
    ).all()
    by_client: dict[str, dict] = defaultdict(lambda: {"saldo": 0.0, "deudas": 0, "mas_antigua": None})
    total_due = 0.0
    for total, paid, created_at, _ticket, name in rows:
        remaining = max(0.0, money(total) - money(paid))
        if remaining <= 0:
            continue
        total_due += remaining
        row = by_client[name or "Sin nombre"]
        row["saldo"] += remaining
        row["deudas"] += 1
        day = _local_day(created_at) if created_at else None
        if day and (row["mas_antigua"] is None or day < row["mas_antigua"]):
            row["mas_antigua"] = day
    ranked = sorted(by_client.items(), key=lambda item: item[1]["saldo"], reverse=True)
    return {
        "total_por_cobrar": money(total_due),
        "clientes_con_deuda": len(by_client),
        "deudores": [
            {
                "cliente": name,
                "saldo": money(row["saldo"]),
                "deudas_abiertas": row["deudas"],
                "deuda_mas_antigua": row["mas_antigua"].isoformat() if row["mas_antigua"] else None,
            }
            for name, row in ranked[:20]
        ],
    }


def _clients(session: Session, tenant_id: int, today: date, words: list[str]) -> dict:
    rows = session.execute(
        select(ClientModel.name, ClientModel.total_bought, ClientModel.last_purchase)
        .where(ClientModel.user_id == tenant_id)
    ).all()
    top = sorted(rows, key=lambda row: money(row[1]), reverse=True)[:TOP_LIMIT]
    inactive = [row for row in rows if row[2] and (today - row[2]).days > 60]
    data = {
        "total_clientes": len(rows),
        "mejores_clientes": [
            {"nombre": name, "total_comprado": money(total), "ultima_compra": last.isoformat() if last else None}
            for name, total, last in top
        ],
        "sin_comprar_hace_mas_de_60_dias": len(inactive),
    }
    if words:
        folded = [_fold(word) for word in words]
        found = [row for row in rows if any(word in _fold(row[0]) for word in folded)][:MATCH_LIMIT]
        if found:
            data["clientes_mencionados_en_la_pregunta"] = [
                {"nombre": name, "total_comprado": money(total), "ultima_compra": last.isoformat() if last else None}
                for name, total, last in found
            ]
    return data
