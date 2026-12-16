"""Comisiones de venta — Fase 01 (requerimiento OdooV15.PROSIC.Sales_commissions, 22/05/2023).

Fuente: apuntes contables publicados (account.move.line) de las «cuentas 400 para ingresos NETOS cobrados»
que definió Finanzas (``COMMISSION_INCOME_ACCOUNTS`` y ``COMMISSION_CREDIT_NOTE_ACCOUNTS`` en odoo_mapping).

Base de comisión de un mes = ingreso neto (factura − notas de crédito, por línea y por cuenta) de las facturas
que quedaron COBRADAS AL 100 % en ese mes, con estas reglas del documento:
- Cobro con dinero: bancos, caja, compensaciones y pasarelas (PayPal, Stripe, Mercado Pago…), o
  aplicación de anticipo (nota de crédito contra la cuenta de anticipos de clientes 200-206). Odoo marca
  esas facturas como «Revertido» en lugar de «Pagado»: aquí se reconocen solas.
- No cuentan: cancelaciones al 100 % con nota de crédito, ni facturas saldadas con póliza del Diario de
  operaciones varias (Odoo las muestra «Pagadas»).
- Cobrada a no más de 365 días de su VENCIMIENTO (no de la emisión): con crédito a 120 días, el día 121 lleva 1 día vencida.
- Cada factura cuenta UNA vez: en el mes en que quedó saldada (nunca en meses anteriores ni posteriores).
Solo lectura sobre Odoo.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from fnmatch import fnmatch
from typing import Any

from .. import odoo_mapping as M
from ..schemas.kpis import Chart, ChartSeries, Column, KpiCard, Table
from .commission_plan import (_is_credit_note_account, _match_account, base_for, calculate, depurar_pagado,
                              get_plan_store, month_range, months_between)
from .common import Ctx, ModuleUnavailable, card, m2o_id, m2o_label, num, periods

Result = tuple[list[KpiCard], list[Chart], list[Table]]
TOL = 1.0  # pesos de tolerancia por redondeos

REASONS = {
    "nc_100": "Cancelada con nota de crédito (100 %)",
    "poliza": "Saldada con póliza de diario (cancelación / ajuste, no es cobro)",
    "mixta": "Saldada en parte con póliza de diario: revisar",
    "mas_365": "Cobrada más de 365 días después del vencimiento",
}
KIND_LABEL = {"dinero": "Dinero", "anticipo": "Aplicación de anticipo", "nc": "Nota de crédito",
              "poliza": "Póliza de diario", "neutral": "Diferencia cambiaria"}


async def _accounts(ctx: Ctx) -> dict[str, Any]:
    """Cuentas por patrón de código (se resuelve en Python: no depende de operadores especiales de Odoo)."""
    accs = await ctx.odoo.search_read("account.account", [], ["code", "name", "internal_type"], limit=20000)

    def match(patterns: list[str]) -> set[int]:
        return {a["id"] for a in accs if any(fnmatch(a["code"] or "", p.replace("%", "*")) for p in patterns)}
    income = match(M.COMMISSION_INCOME_ACCOUNTS + M.COMMISSION_CREDIT_NOTE_ACCOUNTS)
    return {"income": income,
            "advance": match(M.CUSTOMER_ADVANCE_ACCOUNTS),
            "receivable": {a["id"] for a in accs if a.get("internal_type") == "receivable"},
            "names": {a["id"]: f"{a['code']} {a.get('name') or ''}".strip() for a in accs if a["id"] in income},
            "codes": {a["id"]: a["code"] or str(a["id"]) for a in accs if a["id"] in income}}


def _branch_domain(ctx: Ctx, prefix: str = "") -> list[Any]:
    ids = ctx.branch_ids()
    return [(f"{prefix}branch_office_id", "in", ids)] if ids else []


async def _moves(ctx: Ctx, ids: set[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = await ctx.odoo.search_read(
        "account.move", [("id", "in", sorted(ids))],
        ["name", "move_type", "invoice_date", "date", "ref", "partner_id", "invoice_user_id", "branch_office_id",
         "invoice_date_due", "payment_state", "amount_total_signed", "amount_residual_signed", "journal_id", "state"], limit=len(ids))
    return {r["id"]: r for r in rows}


async def _income_lines(ctx: Ctx, accs: dict[str, Any], domain: list[Any]) -> list[dict[str, Any]]:
    return await ctx.odoo.search_read(
        "account.move.line",
        [("parent_state", "=", "posted"), ("account_id", "in", sorted(accs["income"]))] + domain,
        ["date", "move_id", "partner_id", "account_id", "debit", "credit", "cost_center_id", "product_id", "discount"],
        order="date, id", limit=100000)


def _net(l: dict[str, Any]) -> float:
    return num(l["credit"]) - num(l["debit"])


def _by_code(accs: dict[str, Any], by_id: dict[int, float]) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    for i, v in by_id.items():
        out[accs["codes"].get(i, str(i))] += v
    return {k: round(v, 2) for k, v in out.items()}


def _public(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filas para las tablas del módulo (sin el desglose interno por cuenta)."""
    return [{k: v for k, v in r.items() if k not in ("cuentas", "ingreso", "motivo_key")} for r in rows]


# --------------------------------------------------------------------- base de comisión
async def grossup_partners(ctx: Ctx) -> set[int]:
    """Clientes intercompañía (COMMISSION_GROSSUP_PARTNERS) cuya base es el precio al cliente final.

    A ARRENDADORA PROSIC se le factura el precio del cliente con 5 % de descuento en cada línea (precios de
    transferencia); la comisión se paga sobre el precio al cliente, que se recupera dividiendo el neto de cada línea
    entre (1 − descuento)."""
    raw = getattr(ctx.settings, "COMMISSION_GROSSUP_PARTNERS", "") if ctx.settings is not None else ""
    names = [x.strip() for x in (raw or "").split(",") if x.strip()]
    if not names:
        return set()
    leaves: list[Any] = []
    for x in names:
        leaves += [("name", "ilike", x), ("vat", "ilike", x)]
    try:
        rows = await ctx.odoo.search_read("res.partner", ["|"] * (len(leaves) - 1) + leaves, ["id"], limit=1000)
    except Exception as exc:  # noqa: BLE001 — sin ajuste, con observación
        ctx.note(f"No se pudieron leer los clientes intercompañía ({exc}); se comisiona el importe facturado.")
        return set()
    return {r["id"] for r in rows}


def _client_net(l: dict[str, Any], gross: set[int]) -> float:
    """Neto de la línea; para clientes intercompañía, el precio al cliente (sin el descuento de la línea)."""
    v = _net(l)
    d = num(l.get("discount"))
    if gross and m2o_id(l.get("partner_id")) in gross and 0 < d < 100:
        return v / (1 - d / 100)
    return v


async def _settlement(ctx: Ctx, accs: dict[str, Any], inv_ids: set[int], gross: set[int]) -> tuple[dict[int, dict[str, Any]], dict[int, dict[int, float]]]:
    """Cómo se saldó cada factura (TODOS sus cobros, también de meses anteriores) y las notas de crédito aplicadas
    por cuenta de ingreso."""
    rlines = await ctx.odoo.search_read(
        "account.move.line", [("move_id", "in", sorted(inv_ids)), ("account_id", "in", sorted(accs["receivable"]))],
        ["move_id", "matched_credit_ids"], limit=100000)
    pids = sorted({p for r in rlines for p in r["matched_credit_ids"]})
    parts = await ctx.odoo.search_read("account.partial.reconcile", [("id", "in", pids)],
                                       ["debit_move_id", "credit_move_id", "amount", "max_date"], limit=len(pids) or 1)
    line_to_inv = {r["id"]: m2o_id(r["move_id"]) for r in rlines}
    cp_ids = sorted({m2o_id(p["credit_move_id"]) for p in parts})
    cps = {c["id"]: c for c in await ctx.odoo.search_read(
        "account.move.line", [("id", "in", cp_ids)], ["move_id", "journal_id"], limit=len(cp_ids) or 1)}
    cp_moves = await _moves(ctx, {m2o_id(c["move_id"]) for c in cps.values()})
    journals = {j["id"]: j for j in await ctx.odoo.search_read("account.journal", [], ["type", "code"], limit=1000)}
    refund_ids = {mid for mid, m in cp_moves.items() if m["move_type"] == "out_refund"}
    advance_refunds: set[int] = set()
    refund_by_acc: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    if refund_ids:
        for l in await ctx.odoo.search_read(
                "account.move.line", [("move_id", "in", sorted(refund_ids)),
                                      ("account_id", "in", sorted(accs["advance"] | accs["income"]))],
                ["move_id", "account_id", "debit", "credit", "discount", "partner_id"], limit=100000):
            mid, acc = m2o_id(l["move_id"]), m2o_id(l["account_id"])
            if acc in accs["advance"]:
                advance_refunds.add(mid)
            else:
                refund_by_acc[mid][acc] += _client_net(l, gross)

    def kind(cp_line: dict[str, Any]) -> str:
        mid = m2o_id(cp_line["move_id"])
        if mid in refund_ids:
            return "anticipo" if mid in advance_refunds else "nc"
        j = journals.get(m2o_id(cp_line["journal_id"]) or 0, {})
        if j.get("type") in ("bank", "cash"):
            return "dinero"
        if j.get("code") in M.COMMISSION_NEUTRAL_JOURNALS:
            return "neutral"
        return "poliza"

    settle: dict[int, dict[str, Any]] = defaultdict(lambda: {"amounts": defaultdict(float), "last": "", "refunds": set(),
                                                              "kinds": set()})
    for p in parts:
        iid = line_to_inv.get(m2o_id(p["debit_move_id"]))
        cp = cps.get(m2o_id(p["credit_move_id"]))
        if iid is None or cp is None:
            continue
        k = kind(cp)
        s = settle[iid]
        s["amounts"][k] += num(p["amount"])
        s["kinds"].add(k)
        s["last"] = max(s["last"], p["max_date"] or "")
        if k in ("nc", "anticipo"):
            s["refunds"].add(m2o_id(cp["move_id"]))
    return settle, refund_by_acc


def days_past_due(paid: str | None, due: str | None, issued: str | None) -> int | None:
    """Días que la factura llevaba VENCIDA al cobrarse (desde la fecha de vencimiento; 0 si se cobró a tiempo).

    César Nava, dic-2026: el límite de días cuenta después del vencimiento, no de la emisión. Sin fecha de vencimiento
    se usa la de emisión (factura de contado)."""
    try:
        return max(0, (date.fromisoformat(paid) - date.fromisoformat(due or issued)).days)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _exclusion(a: dict[str, float], dias: int | None) -> str | None:
    cash = a["dinero"] + a["anticipo"]
    if cash <= TOL:
        return "nc_100" if a["nc"] > TOL and a["poliza"] <= TOL else "poliza"
    if a["poliza"] > TOL:
        return "mixta"
    if dias is not None and dias > M.COMMISSION_MAX_DAYS:
        return "mas_365"
    return None


async def collected(ctx: Ctx, accs: dict[str, Any], period: tuple[date, date]) -> dict[str, Any]:
    """Facturas con ingresos de comisión que quedaron saldadas en el periodo (incluidas / excluidas con motivo) y
    notas de crédito posteriores del periodo (restan en el mes en que se emiten)."""
    empty: dict[str, Any] = {"included": [], "excluded": [], "by_account": {}}
    d0, d1 = period[0].isoformat(), period[1].isoformat()
    gross = await grossup_partners(ctx)
    partials = await ctx.odoo.search_read(
        "account.partial.reconcile",
        [("max_date", ">=", d0), ("max_date", "<=", d1), ("debit_move_id.move_id.move_type", "=", "out_invoice")],
        ["debit_move_id"], limit=100000)
    recv_ids = {m2o_id(p["debit_move_id"]) for p in partials}
    included, excluded = [], []
    by_account: dict[int, float] = defaultdict(float)
    if recv_ids:
        recv = await ctx.odoo.search_read("account.move.line", [("id", "in", sorted(recv_ids))], ["move_id"], limit=len(recv_ids))
        inv_ids = {m2o_id(r["move_id"]) for r in recv}
        # solo facturas con ingresos de las cuentas de comisión (y de la sucursal filtrada)
        lines = await _income_lines(ctx, accs, [("move_id", "in", sorted(inv_ids))] + _branch_domain(ctx, "move_id."))
        inv_ids = {m2o_id(l["move_id"]) for l in lines}
    else:
        lines, inv_ids = [], set()
    if inv_ids:
        inv = await _moves(ctx, inv_ids)
        settle, refund_by_acc = await _settlement(ctx, accs, inv_ids, gross)
        income_by_inv: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        cc_by_inv: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        uplift: dict[int, float] = defaultdict(float)
        for l in lines:
            iid = m2o_id(l["move_id"])
            v = _client_net(l, gross)
            income_by_inv[iid][m2o_id(l["account_id"])] += v
            uplift[iid] += v - _net(l)
            cc_by_inv[iid][m2o_label(l["cost_center_id"]) or "Sin centro de costo"] += _net(l)

        for iid, m in inv.items():
            s = settle.get(iid)
            if not s or abs(num(m["amount_residual_signed"])) > TOL:
                continue  # aún tiene saldo: comisionará el mes en que se termine de cobrar
            if not (d0 <= s["last"] <= d1):
                continue  # se terminó de saldar en otro mes
            accounts: dict[int, float] = defaultdict(float, income_by_inv[iid])
            for r in s["refunds"]:
                for acc, v in refund_by_acc[r].items():
                    accounts[acc] += v
            income = sum(income_by_inv[iid].values())
            nc = sum(accounts.values()) - income
            cc = max(cc_by_inv[iid].items(), key=lambda kv: abs(kv[1]))[0]
            row = {"_id": iid, "factura": m["name"], "fecha_factura": m["invoice_date"] or m["date"],
                   "fecha_vencimiento": m.get("invoice_date_due") or m["invoice_date"] or m["date"],
                   "fecha_cobro": s["last"], "cliente": m2o_label(m["partner_id"]),
                   "vendedor": m2o_label(m["invoice_user_id"]) or "Sin vendedor", "vendedor_id": m2o_id(m["invoice_user_id"]),
                   "sucursal": m2o_label(m["branch_office_id"]) or "Sin sucursal", "sucursal_id": m2o_id(m["branch_office_id"]),
                   "centro_costo": cc, "ajuste_cliente": round(uplift[iid], 2),
                   "nc": round(nc, 2), "base": round(income + nc, 2),
                   "cobro": ", ".join(KIND_LABEL[k] for k in sorted(s["kinds"])), "estado_pago": m["payment_state"],
                   # desglose por cuenta (para la depuración: cuentas que comisionan y notas de crédito)
                   "cuentas": _by_code(accs, accounts), "ingreso": _by_code(accs, income_by_inv[iid])}
            row["dias"] = days_past_due(s["last"], row["fecha_vencimiento"], row["fecha_factura"])
            reason = _exclusion(s["amounts"], row["dias"])
            if reason:
                excluded.append({**row, "motivo": REASONS[reason], "motivo_key": reason})
            else:
                included.append(row)
                for acc, v in accounts.items():
                    by_account[acc] += v
    later = await _later_refunds(ctx, accs, d0, d1, gross)
    for row in later:
        included.append(row)
        for acc, v in row.pop("_accounts").items():
            by_account[acc] += v
    if not (included or excluded):
        return empty
    return {"included": included, "excluded": excluded, "by_account": by_account}


async def _later_refunds(ctx: Ctx, accs: dict[str, Any], d0: str, d1: str, gross: set[int]) -> list[dict[str, Any]]:
    """Notas de crédito emitidas en el periodo sobre facturas que YA comisionaron (cobradas al 100 % con dinero o
    anticipo). Regla de Finanzas: la nota de crédito se descuenta al vendedor de la factura en el mes en que se
    emite. No se toman las que se aplicaron contra una factura (esas ya se restan al saldarla)."""
    refunds = await ctx.odoo.search_read(
        "account.move", [("move_type", "=", "out_refund"), ("state", "=", "posted"), ("date", ">=", d0),
                         ("date", "<=", d1), ("reversed_entry_id", "!=", False)],
        ["name", "date", "invoice_date", "partner_id", "reversed_entry_id"], limit=100000)
    if not refunds:
        return []
    ref_ids = {r["id"] for r in refunds}
    rlines = await ctx.odoo.search_read(
        "account.move.line", [("move_id", "in", sorted(ref_ids)), ("account_id", "in", sorted(accs["receivable"]))],
        ["move_id", "matched_debit_ids"], limit=100000)
    pids = sorted({p for r in rlines for p in r["matched_debit_ids"]})
    applied: set[int] = set()
    if pids:
        parts = await ctx.odoo.search_read("account.partial.reconcile", [("id", "in", pids)],
                                           ["debit_move_id", "credit_move_id"], limit=len(pids))
        dl_ids = sorted({m2o_id(p["debit_move_id"]) for p in parts})
        dlines = {d["id"]: m2o_id(d["move_id"]) for d in await ctx.odoo.search_read(
            "account.move.line", [("id", "in", dl_ids)], ["move_id"], limit=len(dl_ids) or 1)}
        dmoves = await _moves(ctx, set(dlines.values()))
        credit_to_ref = {r["id"]: m2o_id(r["move_id"]) for r in rlines}
        for p in parts:
            target = dmoves.get(dlines.get(m2o_id(p["debit_move_id"])) or 0, {})
            if target.get("move_type") == "out_invoice":
                applied.add(credit_to_ref.get(m2o_id(p["credit_move_id"])))
    refunds = [r for r in refunds if r["id"] not in applied]
    if not refunds:
        return []
    ref_lines = await _income_lines(ctx, accs, [("move_id", "in", sorted(r["id"] for r in refunds))])
    by_ref: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for l in ref_lines:
        by_ref[m2o_id(l["move_id"])][m2o_id(l["account_id"])] += _client_net(l, gross)
    refunds = [r for r in refunds if by_ref.get(r["id"])]
    orig_ids = {m2o_id(r["reversed_entry_id"]) for r in refunds}
    if not orig_ids:
        return []
    orig = await _moves(ctx, orig_ids)
    settle, _ = await _settlement(ctx, accs, orig_ids, gross)
    orig_lines = await _income_lines(ctx, accs, [("move_id", "in", sorted(orig_ids))])
    orig_income: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    orig_cc: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for l in orig_lines:
        oid = m2o_id(l["move_id"])
        orig_income[oid][m2o_id(l["account_id"])] += _client_net(l, gross)
        orig_cc[oid][m2o_label(l["cost_center_id"]) or "Sin centro de costo"] += _net(l)
    allowed = set(ctx.branch_ids())
    out = []
    for r in refunds:
        oid = m2o_id(r["reversed_entry_id"])
        o, s = orig.get(oid), settle.get(oid)
        if not o or not s or abs(num(o["amount_residual_signed"])) > TOL or not s["last"] or s["last"] > r["date"]:
            continue  # la factura original aún no comisiona (o no se saldó antes de la nota)
        dias = days_past_due(s["last"], o.get("invoice_date_due"), o["invoice_date"] or o["date"])
        if _exclusion(s["amounts"], dias):
            continue  # la factura original no comisionó: su nota de crédito tampoco resta
        if allowed and m2o_id(o["branch_office_id"]) not in allowed:
            continue
        nets = by_ref[r["id"]]
        total = sum(nets.values())
        cuentas = {**{c: 0.0 for c in _by_code(accs, orig_income[oid])}, **_by_code(accs, nets)}
        out.append({"_id": r["id"], "factura": r["name"], "fecha_factura": r["invoice_date"] or r["date"],
                    "fecha_cobro": r["date"], "dias": None, "cliente": m2o_label(r["partner_id"]),
                    "vendedor": m2o_label(o["invoice_user_id"]) or "Sin vendedor", "vendedor_id": m2o_id(o["invoice_user_id"]),
                    "sucursal": m2o_label(o["branch_office_id"]) or "Sin sucursal", "sucursal_id": m2o_id(o["branch_office_id"]),
                    "centro_costo": (max(orig_cc[oid].items(), key=lambda kv: abs(kv[1]))[0] if orig_cc.get(oid)
                                     else "Sin centro de costo"),
                    "ajuste_cliente": 0.0, "nc": round(total, 2), "base": round(total, 2),
                    "cobro": f"Nota de crédito posterior a {o['name']}", "estado_pago": "", "posterior": o["name"],
                    "cuentas": cuentas, "ingreso": _by_code(accs, orig_income[oid]), "_accounts": dict(nets)})
    return out


# --------------------------------------------------------------------- módulo
# Revisión con Finanzas (César Nava, 7-dic-2026): «menos es más». El módulo muestra solo lo que comisiona: sin la
# vista de facturas que no comisionan ni el cobrado de todas las cuentas de ingreso (Fase 01). El cálculo no cambia;
# FULL_DETAIL = True vuelve a mostrar la Fase 01 completa y las facturas depuradas que no comisionan (pruebas).
FULL_DETAIL = False
F1_NOTES_HIDDEN = ("Cuentas de comisión (lista de Finanzas)", "Las facturas con anticipo aplicado")


async def build(ctx: Ctx) -> Result:
    """Fase 01 (de Odoo, en caché hasta la actualización nocturna) + Fases 03/04 (plan local, siempre al día)."""
    f1 = await _phase01_cached(ctx)
    cards = [KpiCard.model_validate(c) for c in f1["cards"]] if FULL_DETAIL else []
    charts = [Chart.model_validate(c) for c in f1["charts"]]
    tables = [Table.model_validate(t) for t in f1["tables"]] if FULL_DETAIL else []
    for n in f1["notes"]:
        ctx.note(n)
    if not FULL_DETAIL:  # sin caché, la Fase 01 ya escribió sus notas en ctx
        ctx.notes[:] = [n for n in ctx.notes if not n.startswith(F1_NOTES_HIDDEN)]
    c3, ch3, t3 = await calc_section(ctx, f1["calc_invoices"], f1["calc_months"])
    return c3 + cards, ch3 + charts, t3 + tables


async def _phase01_cached(ctx: Ctx) -> dict[str, Any]:
    from ..cache import make_key
    from .registry import seconds_until_sync

    cache = getattr(ctx, "cache", None)
    key = make_key("comis-f10", ctx.filters.model_dump(mode="json"),
                   getattr(ctx.settings, "COMMISSION_GROSSUP_PARTNERS", ""))
    if cache is not None:
        hit = await cache.get_json(key)
        if hit:
            return hit
    before = len(ctx.notes)
    cards, charts, tables, calc_invoices, calc_months = await _phase01(ctx)
    out = {"cards": [c.model_dump(mode="json") for c in cards], "charts": [c.model_dump(mode="json") for c in charts],
           "tables": [t.model_dump(mode="json") for t in tables], "notes": ctx.notes[before:],
           "calc_invoices": calc_invoices, "calc_months": calc_months}
    if cache is not None and ctx.settings is not None:
        await cache.set_json(key, out, max(seconds_until_sync(ctx.settings), ctx.settings.KPI_CACHE_TTL_SECONDS))
    return out


async def _phase01(ctx: Ctx) -> tuple[list[KpiCard], list[Chart], list[Table], list[dict[str, Any]], list[str]]:
    try:
        accs = await _accounts(ctx)
    except Exception as exc:  # noqa: BLE001
        raise ModuleUnavailable(f"No se pudieron leer las cuentas contables: {exc}") from exc
    if not accs["income"]:
        raise ModuleUnavailable("No se encontraron en Odoo las cuentas de ingreso para comisiones; revisa "
                                "COMMISSION_* en odoo_mapping.py")
    if ctx.filters.warehouse_id or ctx.filters.allowed_warehouse_ids:
        ctx.restrict("Comisiones", "almacén")
    cur, prev = periods(ctx.filters)
    if cur[1] < M.COMMISSION_START:
        raise ModuleUnavailable(f"El cálculo aplica desde {M.COMMISSION_START:%d/%m/%Y} (arranque de Odoo V15).")
    cur = (max(cur[0], M.COMMISSION_START), cur[1])

    res = await collected(ctx, accs, cur)
    res_prev = await collected(ctx, accs, prev) if prev and prev[1] >= M.COMMISSION_START else None
    detail = await _income_lines(ctx, accs, [("date", ">=", cur[0].isoformat()), ("date", "<=", cur[1].isoformat())]
                                 + _branch_domain(ctx, "move_id."))
    dmoves = await _moves(ctx, {m2o_id(l["move_id"]) for l in detail})

    inc, exc = res["included"], res["excluded"]
    # El cálculo de comisiones (Fase 03) es por mes calendario completo, aunque el filtro tome parte de un mes.
    calc_months = months_between(cur[0], cur[1])
    full = month_range(calc_months[0])[0], min(month_range(calc_months[-1])[1], max(cur[1], local_today(ctx)))
    full_res = res if full == cur else await collected(ctx, accs, full)
    calc_inc = full_res["included"] + full_res["excluded"]  # la depuración decide qué comisiona
    base = sum(r["base"] for r in inc)
    base_prev = sum(r["base"] for r in res_prev["included"]) if res_prev else None
    billed = sum(_net(l) for l in detail)
    credit_notes = sum(_net(l) for l in detail if dmoves.get(m2o_id(l["move_id"]), {}).get("move_type") == "out_refund")
    pending = sum(abs(num(m["amount_residual_signed"])) for m in dmoves.values() if m["move_type"] == "out_invoice")

    cards = [
        card("base_comision", "Cobrado al 100 % (todas las cuentas de ingreso)", base, base_prev,
             hint="Antes de la depuración: facturas saldadas en el periodo con dinero o anticipo, menos sus notas de "
                  "crédito. Lo que comisiona es la «Base comisionable tras depuración»"),
        card("facturas_cobradas", "Facturas que comisionan", len([r for r in inc if not r.get("posterior")]),
             len([r for r in res_prev["included"] if not r.get("posterior")]) if res_prev else None, unit="count"),
        card("facturas_excluidas", "Facturas saldadas que NO comisionan", len(exc), unit="count", higher_is_better=False,
             hint="Cancelaciones, pólizas o cobro +365 días vencida: ver tabla"),
        card("facturacion_comision", "Facturación del periodo en cuentas de comisión (neta)", billed,
             hint="Apuntes de las cuentas de comisión por fecha contable"),
        card("nc_comision", "Notas de crédito del periodo", credit_notes, higher_is_better=False),
        card("pendiente_comision", "Importe pendiente de las facturas del periodo", pending, higher_is_better=False,
             hint="Saldo por cobrar (con IVA) de las facturas emitidas en el periodo"),
    ]

    charts: list[Chart] = []  # base por vendedor/sucursal: con la base comisionable (subtotal), en calc_section

    # Cuentas: base cobrada vs facturado del periodo, por código de cuenta.
    billed_by_acc: dict[int, float] = defaultdict(float)
    for l in detail:
        billed_by_acc[m2o_id(l["account_id"])] += _net(l)
    acc_ids = sorted(set(res["by_account"]) | set(billed_by_acc), key=lambda i: accs["names"].get(i, ""))
    acc_rows = [{"cuenta": accs["names"].get(i, str(i)), "base": round(res["by_account"].get(i, 0.0), 2),
                 "facturado": round(billed_by_acc.get(i, 0.0), 2)} for i in acc_ids]
    acc_rows.append({"cuenta": "Total general", "base": round(base, 2), "facturado": round(billed, 2)})

    money = lambda k, l: Column(key=k, label=l, type="money")  # noqa: E731
    inv_cols = [Column(key="factura", label="Factura"), Column(key="fecha_factura", label="Fecha factura", type="date"),
                Column(key="fecha_cobro", label="Fecha de cobro (saldada)", type="date"),
                Column(key="fecha_vencimiento", label="Vencimiento", type="date"),
                Column(key="dias", label="Días vencida al cobro", type="number"),
                Column(key="cliente", label="Cliente", entity="cliente"),
                Column(key="vendedor", label="Vendedor", entity="vendedor"), Column(key="sucursal", label="Sucursal"),
                Column(key="centro_costo", label="Centro de costo"), money("ingreso", "Ingreso facturado"),
                money("ajuste_cliente", "Ajuste a precio al cliente"), money("nc", "Notas de crédito"),
                money("base", "Cobrado (todas las cuentas)"), Column(key="cobro", label="Saldada con")]
    tables = [
        Table(key="base_cuenta", title="Cobrado al 100 % por cuenta contable (solo comisionan las cuentas del plan)",
              columns=[Column(key="cuenta", label="Cuenta"), money("base", "Cobrado (subtotal sin IVA)"),
                       money("facturado", "Facturado en el periodo")], rows=acc_rows),
        Table(key="facturas_comisionan", title="Facturas cobradas al 100 % en el periodo (todas las cuentas; la base comisionable está en «Facturas depuradas»)",
              columns=inv_cols, rows=_public(sorted(inc, key=lambda r: (r["vendedor"], r["fecha_cobro"]))),
              ai_include=False, odoo_model="account.move"),
        Table(key="facturas_excluidas", title="Facturas saldadas en el periodo que NO comisionan (para revisión)",
              columns=[*inv_cols[:8], money("base", "Ingreso neto"), Column(key="cobro", label="Saldada con"),
                       Column(key="motivo", label="Motivo")],
              rows=_public(sorted(exc, key=lambda r: r["motivo"])), ai_include=False, odoo_model="account.move"),
        Table(key="detalle_facturacion", title="Detalle de facturación (Fase 01: apuntes de las cuentas de comisión)",
              ai_include=False, odoo_model="account.move",
              columns=[Column(key="fecha", label="Fecha", type="date"), Column(key="cliente", label="Cliente", entity="cliente"),
                       Column(key="referencia", label="Referencia"), Column(key="asiento", label="Asiento"),
                       Column(key="estado", label="Estado"), Column(key="cuenta", label="Cuenta"),
                       money("debito", "Débito"), money("credito", "Crédito"), money("neto", "Neto"),
                       Column(key="vendedor", label="Vendedor", entity="vendedor"), Column(key="sucursal", label="Sucursal"),
                       Column(key="centro_costo", label="Centro de costo"), Column(key="estado_pago", label="Estado de pago")],
              rows=[_detail_row(l, dmoves.get(m2o_id(l["move_id"]), {})) for l in detail]),
    ]
    ctx.note("Cuentas de comisión (lista de Finanzas): todas las cuentas 4xx del catálogo de Odoo (las nuevas entran solas)"
             + ". La factura comisiona en el mes en que queda saldada al 100 % con dinero (bancos, caja, compensaciones, "
             "pasarelas) o con aplicación de anticipo, si no pasaron más de 365 días desde su vencimiento.")
    ctx.note("Las facturas con anticipo aplicado (Odoo las marca «Revertido») y las canceladas con póliza de diario "
             "(Odoo las marca «Pagado») se clasifican automáticamente; revisa la tabla de excluidas.")
    uplift = sum(r.get("ajuste_cliente") or 0 for r in inc)
    if uplift:
        ctx.note(f"Facturas intercompañía (p. ej. ARRENDADORA PROSIC): se comisiona el precio al cliente final, sin el "
                 f"descuento de precios de transferencia de cada línea (+${uplift:,.2f} en el periodo).")
    later = [r for r in inc if r.get("posterior")]
    if later:
        ctx.note(f"{len(later)} nota(s) de crédito emitida(s) en el periodo sobre facturas que ya comisionaron: restan "
                 f"${-sum(r['base'] for r in later):,.2f} al vendedor de la factura original en el mes en que se emiten.")
    if ctx.filters.branch_id or ctx.filters.allowed_branch_ids:
        ctx.note("Filtrado por la sucursal de la factura.")
    calc_keys = ("_id", "factura", "fecha_factura", "fecha_vencimiento", "fecha_cobro", "dias", "cliente", "base", "vendedor", "vendedor_id",
                 "sucursal", "sucursal_id", "centro_costo", "cuentas", "ingreso", "motivo_key", "posterior")
    return cards, charts, tables, [{k: r.get(k) for k in calc_keys} for r in calc_inc], calc_months


def local_today(ctx: Ctx) -> date:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(ctx.tz)).date()


# --------------------------------------------------------------------- Fases 03 y 04: cálculo y comparativo
def occupancy_fn(ctx: Ctx):
    """% de ocupación promedio de un mes en los almacenes dados (histórico de flota local; no consulta Odoo)."""
    from ..config import runtime_settings
    from .fleet_history import get_fleet_store
    from .historico import Agg, resolve_states

    settings = ctx.settings or runtime_settings()
    store = get_fleet_store(settings.HISTORY_DB_PATH)
    if not store.enabled or not store.meta().get("built_until"):
        return lambda wh, month: None
    occ, excl = resolve_states(store.states(), settings)
    built = date.fromisoformat(store.meta()["built_until"])

    def fn(wh_ids: list[int], month: str) -> float | None:
        d0, d1 = month_range(month)
        d1 = min(d1, built)
        if d1 < d0:
            return None
        agg = Agg((d1 - d0).days + 1)
        for day, _, st, n in store.counts(d0, d1, wh_ids):
            agg.add(day, st, n)
        return agg.pct(occ, excl)
    return fn


async def _ratio_month(ctx: Ctx, month: str) -> dict[str, dict[str, list[float]]]:
    """Cartera vencida con IVA al cierre del mes y facturado con IVA de los 3 meses que terminan en él, por
    vendedor (invoice_user_id) y por sucursal. Sin anticipos (no son venta). La cartera usa el saldo pendiente
    ACTUAL de las facturas que al cierre ya estaban vencidas (en meses pasados es una aproximación)."""
    import asyncio

    inv = M.CUSTOMER_INVOICE
    _, end = month_range(month)
    y, m = int(month[:4]), int(month[5:7])
    m0 = (y * 12 + m - 1) - 2
    start = date(m0 // 12, m0 % 12 + 1, 1)
    base = [("state", "=", "posted"), ("move_type", "in", ["out_invoice", "out_refund"])]
    if ctx.filters.company_id:
        base.append(("company_id", "=", ctx.filters.company_id))
    sales_dom = base + [("invoice_date", ">=", start.isoformat()), ("invoice_date", "<=", end.isoformat())]
    adv_dom = sales_dom + [("line_ids.account_id.code", "in", M.SALES_ADVANCE_ACCOUNTS)]
    due_dom = base + [("invoice_date", "<=", end.isoformat()), ("invoice_date_due", "<", end.isoformat()),
                      ("amount_residual_signed", "!=", 0)]
    out: dict[str, dict[str, list[float]]] = {"vendedor": {}, "sucursal": {}}
    for kind, gb in (("vendedor", "invoice_user_id"), ("sucursal", "branch_office_id")):
        sales, adv, due = await asyncio.gather(
            ctx.odoo.read_group(inv.model, sales_dom, ["amount_total_signed:sum"], [gb]),
            ctx.odoo.read_group(inv.model, adv_dom, ["amount_total_signed:sum"], [gb]),
            ctx.odoo.read_group(inv.model, due_dom, ["amount_residual_signed:sum"], [gb]))
        acc: dict[str, list[float]] = {}
        for rows, idx, field, sign in ((sales, 1, "amount_total_signed", 1), (adv, 1, "amount_total_signed", -1),
                                       (due, 0, "amount_residual_signed", 1)):
            for g in rows:
                k = str(m2o_id(g.get(gb)))
                acc.setdefault(k, [0.0, 0.0])[idx] += sign * num(g.get(field))
        out[kind] = acc
    return out


async def ratio_fn(ctx: Ctx, plan: Any, months: list[str]):  # noqa: ANN201
    """Función (tipo, id, mes) -> ratio de cartera, con caché hasta la actualización nocturna."""
    from ..cache import make_key
    from .registry import seconds_until_sync

    if not plan.cartera.activo:
        return None
    by_month: dict[str, dict[str, dict[str, list[float]]]] = {}
    cache = getattr(ctx, "cache", None)
    for month in months:
        key = make_key("comis-ratio-v1", month, ctx.filters.company_id)
        hit = await cache.get_json(key) if cache is not None else None
        if hit is None:
            try:
                hit = await _ratio_month(ctx, month)
            except Exception as exc:  # noqa: BLE001 — sin ratio: factor 1 con observación
                ctx.note(f"No se pudo calcular el ratio de cartera de {month}: {exc}")
                continue
            if cache is not None and ctx.settings is not None:
                await cache.set_json(key, hit, max(seconds_until_sync(ctx.settings), ctx.settings.KPI_CACHE_TTL_SECONDS))
        by_month[month] = hit

    def fn(kind: str, key: int | None, month: str) -> float | None:
        d = by_month.get(month, {}).get(kind, {}).get(str(key))
        if not d:
            return None
        due, sales = d
        avg = sales / 3
        return round(due / avg, 4) if avg > 0 else None
    return fn


async def calc_section(ctx: Ctx, invoices: list[dict[str, Any]], months: list[str]) -> Result:
    import asyncio

    settings = ctx.settings
    store = get_plan_store(settings.HISTORY_DB_PATH if settings else "")
    plan = store.plan()
    data = {m: store.month(m) for m in months}
    clean, paid_notes = await asyncio.to_thread(depurar_pagado, plan, invoices, store.closures(), months)
    for n in paid_notes:
        ctx.note(n)
    ratios = await ratio_fn(ctx, plan, months)
    rows = await asyncio.to_thread(calculate, plan, data, invoices, occupancy_fn(ctx), local_today(ctx), clean, ratios)
    if ctx.filters.branch_id or ctx.filters.allowed_branch_ids:
        allowed = set(ctx.branch_ids())
        rows = [r for r in rows if r["sucursal_id"] in allowed]
        clean = [r for r in clean if r.get("sucursal_id") in allowed or r.get("sucursal_original_id") in allowed]
    total = sum(r["comision"] for r in rows)
    pending = [r for r in rows if real_observations(r["observaciones"])]
    with_manual = [r for r in rows if r["manual"] is not None]
    cards = [
        card("comision_total", "Comisión calculada (total)", total,
             hint="Base cobrada × % del tabulador según cumplimiento de meta × factor de ocupación + ajustes"),
        card("vendedores_comision", "Vendedores con comisión", len([r for r in rows if r["comision"] > 0]), unit="count"),
        card("vendedores_pendientes", "Renglones con observaciones", len(pending), unit="count",
             higher_is_better=False, hint="Sin meta, sin tabulador, vendedor no configurado, etc.: ver la columna «Observaciones»"),
    ]
    if with_manual:
        diff = sum(r["diferencia"] for r in with_manual)
        cards.append(card("diferencia_manual", "Diferencia vs cálculo manual de Finanzas", diff, higher_is_better=False,
                          hint=f"{len(with_manual)} vendedores comparados; positivo = el BI calcula más"))
    seller_tot: dict[str, float] = defaultdict(float)
    for r in rows:
        seller_tot[r["vendedor"]] += r["comision"]
    charts = [Chart(key="comision_vendedor", title="Comisión calculada por vendedor (top 15)", type="hbar",
                    entity="vendedor", series=[ChartSeries(key="valor", label="Comisión")],
                    data=[{"label": v, "valor": round(x, 2)}
                          for v, x in sorted(seller_tot.items(), key=lambda kv: -kv[1])[:15] if x])]
    money = lambda k, l: Column(key=k, label=l, type="money")  # noqa: E731
    cols = [Column(key="mes_label", label="Mes"), Column(key="vendedor", label="Vendedor", entity="vendedor"),
            Column(key="puesto", label="Puesto"), Column(key="sucursal", label="Sucursal"),
            Column(key="base_tipo", label="Comisiona sobre"), Column(key="facturas", label="Facturas", type="number"),
            money("base", "Base comisionable"), money("meta", "Meta"), Column(key="cumplimiento", label="% cumplimiento", type="percent"),
            Column(key="pct_comision", label="% comisión", type="percent"), money("comision_bruta", "Comisión bruta"),
            Column(key="ocupacion", label="% ocupación", type="percent"), Column(key="factor", label="Factor ocupación", type="number"),
            Column(key="ratio_cartera", label="Ratio cartera", type="number"),
            Column(key="factor_cartera", label="Factor cartera", type="number"),
            money("ajustes", "Ajustes"), money("comision", "Comisión final"),
            money("manual", "Cálculo manual (Finanzas)"), money("diferencia", "Diferencia"),
            Column(key="observaciones", label="Observaciones")]
    public = [{k: v for k, v in r.items() if not k.startswith("_") and k != "correo"} for r in rows]
    tables = [Table(key="calculo_comisiones", title="Cálculo de comisiones por vendedor y mes (Fases 03 y 04)",
                    columns=cols, rows=sorted(public, key=lambda r: (r["mes"], -r["comision"])), ai_include=False)]
    dep = plan.depuracion
    ok = [r for r in clean if r["estado"] == "Comisiona"]
    cards.append(card("base_depurada", "Base comisionable (" + cuentas_label(dep.cuentas) + ")",
                      sum(r["base_comisionable"] for r in ok),
                      hint="Subtotal sin IVA de las cuentas que comisionan, de facturas cobradas al 100 %, menos notas "
                           f"de crédito; {len([x for x in dep.reglas if x.activo])} reglas activas"))
    cards.append(card("facturas_comisionan", "Facturas que comisionan",
                      len([r for r in ok if abs(r["base_comisionable"]) >= 0.005 and not r.get("posterior")]), unit="count"))
    effect: dict[str, dict[str, float]] = defaultdict(lambda: {"facturas": 0, "base": 0.0})
    for r in clean:
        for name in [x for x in (r.get("regla") or "").split("; ") if x] or ([f"Automática: {r['motivo']}"] if r["motivo"] else []):
            effect[name]["facturas"] += 1
            effect[name]["base"] += base_for(r, dep.cuentas, dep.notas_credito) if not FULL_DETAIL else r["base"] * r.get("_share", 1)
    # Base de comisión = SOLO el subtotal (sin IVA) de las cuentas que comisionan (p. ej. 401-001-001): sin seguros,
    # maniobras ni otros ingresos de la misma factura. Por quien comisiona tras traspasos y reglas.
    by_seller: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"facturas": 0, "base": 0.0})
    by_branch: dict[str, float] = defaultdict(float)
    for r in ok:
        k = (r.get("vendedor") or "Sin vendedor", r.get("sucursal") or "Sin sucursal")
        by_seller[k]["facturas"] += 1
        by_seller[k]["base"] += r["base_comisionable"]
        by_branch[k[1]] += r["base_comisionable"]
    base_tot: dict[str, float] = defaultdict(float)
    for (v, _), d in by_seller.items():
        base_tot[v] += d["base"]
    charts += [
        Chart(key="base_vendedor", title="Base comisionable por vendedor (top 15, subtotal sin IVA)", type="hbar",
              entity="vendedor", series=[ChartSeries(key="valor", label="Base comisionable")],
              data=[{"label": v, "valor": round(b, 2)} for v, b in sorted(base_tot.items(), key=lambda kv: -kv[1])[:15]]),
        Chart(key="base_sucursal", title="Base comisionable por sucursal (subtotal sin IVA)", type="hbar",
              series=[ChartSeries(key="valor", label="Base comisionable")],
              data=[{"label": b, "valor": round(x, 2)} for b, x in sorted(by_branch.items(), key=lambda kv: -kv[1])]),
    ]
    tables += [
        Table(key="base_vendedor_sucursal", title="Base comisionable por vendedor y sucursal (subtotal sin IVA)",
              columns=[Column(key="vendedor", label="Vendedor", entity="vendedor"), Column(key="sucursal", label="Sucursal"),
                       Column(key="facturas", label="Facturas", type="number"), money("base", "Base comisionable")],
              rows=[{"vendedor": v, "sucursal": b, "facturas": int(d["facturas"]), "base": round(d["base"], 2)}
                    for (v, b), d in sorted(by_seller.items(), key=lambda kv: -kv[1]["base"])]),
        Table(key="efecto_reglas", title="Depuración: efecto de cada regla (mes calendario completo)",
              columns=[Column(key="regla", label="Regla o motivo"), Column(key="facturas", label="Facturas", type="number"),
                       money("base", "Base cobrada afectada" if FULL_DETAIL else "Base comisionable afectada")],
              rows=[{"regla": k, "facturas": int(v["facturas"]), "base": round(v["base"], 2)}
                    for k, v in sorted(effect.items(), key=lambda kv: -kv[1]["base"])]),
        Table(key="facturas_depuradas", title="Facturas que comisionan (a quién y con qué base)",
              ai_include=False, odoo_model="account.move", columns=DEPURADAS_COLS if FULL_DETAIL else DEPURADAS_COLS_SHORT,
              rows=[x for x in (depurated_row(r, dep.cuentas, any(p.cuentas for p in plan.puestos))
                                for r in sorted(clean, key=lambda r: (r["estado"], r["vendedor"] or "", r["fecha_cobro"] or "")))
                    if FULL_DETAIL or x["estado"] == "Comisiona"]),
    ]
    if not plan.vendedores:
        ctx.note("Comisiones: aún no hay vendedores en el plan. Configúralos en Administración → Comisiones "
                 "(puestos, tabulador, metas del mes).")
    ctx.note("La comisión se calcula por mes calendario completo con las facturas que quedaron cobradas al 100 % en ese "
             "mes; el tabulador, las metas, el factor de ocupación y el cálculo manual de Finanzas se capturan en "
             "Administración → Comisiones.")
    return cards, charts, tables


async def month_snapshot(ctx: Ctx, month: str) -> dict[str, Any]:
    """Lo que se paga del mes (para el cierre): facturas depuradas y cálculo por vendedor, con el registro de los
    cierres anteriores ya aplicado. ``ctx.filters`` debe abarcar el mes completo y sin filtros de sucursal."""
    import asyncio

    f1 = await _phase01_cached(ctx)
    store = get_plan_store(ctx.settings.HISTORY_DB_PATH if ctx.settings else "")
    plan = store.plan()
    clean, _ = await asyncio.to_thread(depurar_pagado, plan, f1["calc_invoices"], store.closures(), [month])
    ratios = await ratio_fn(ctx, plan, [month])
    rows = await asyncio.to_thread(calculate, plan, {month: store.month(month)}, f1["calc_invoices"], occupancy_fn(ctx),
                                   local_today(ctx), clean, ratios)
    facturas = [r for r in clean if (r.get("fecha_cobro") or "")[:7] == month]
    vendedores = [r for r in rows if r["mes"] == month]
    return {"facturas": facturas, "vendedores": vendedores,
            "comision": round(sum(r["comision"] for r in vendedores), 2),
            "base": round(sum(r["base_comisionable"] for r in facturas if r.get("estado") == "Comisiona"), 2)}


DEPURADAS_COLS = [
    Column(key="factura", label="Factura"), Column(key="fecha_factura", label="Fecha factura", type="date"),
    Column(key="fecha_vencimiento", label="Vencimiento", type="date"),
    Column(key="fecha_cobro", label="Fecha de cobro", type="date"),
    Column(key="dias", label="Días vencida al cobro", type="number"),
    Column(key="cliente", label="Cliente", entity="cliente"),
    Column(key="vendedor_original", label="Vendedor en Odoo", entity="vendedor"),
    Column(key="vendedor", label="Comisiona a", entity="vendedor"),
    Column(key="sucursal_original", label="Sucursal en Odoo"), Column(key="sucursal", label="Sucursal final"),
    Column(key="centro_costo", label="Centro de costo"), Column(key="base", label="Base cobrada (todas las cuentas)", type="money"),
    Column(key="participacion", label="% participación", type="percent"),
    Column(key="base_comisionable", label="Base comisionable", type="money"),
    Column(key="estado", label="Estado"), Column(key="motivo", label="Motivo"), Column(key="regla", label="Reglas aplicadas"),
    Column(key="cuentas_txt", label="Desglose por cuenta"),
]
# Vista corta: sin la base cobrada de todas las cuentas ni el estado (todas comisionan); el desglose es solo de rentas.
DEPURADAS_COLS_SHORT = [c for c in DEPURADAS_COLS if c.key not in ("base", "estado")]
for _c in DEPURADAS_COLS_SHORT:
    if _c.key == "motivo":
        DEPURADAS_COLS_SHORT[DEPURADAS_COLS_SHORT.index(_c)] = Column(key="motivo", label="Nota")
    elif _c.key == "cuentas_txt":
        DEPURADAS_COLS_SHORT[DEPURADAS_COLS_SHORT.index(_c)] = Column(key="cuentas_txt", label="Desglose por cuenta (lo que comisiona)")


def cuentas_label(patterns: list[str]) -> str:
    """«401-001-%» → «todas las rentas»; si no, los códigos tal cual."""
    if not patterns:
        return "todas las cuentas de comisión"
    rentas = "401-001-%" in patterns
    rest = [p for p in dict.fromkeys(patterns) if p != "401-001-%" and not (rentas and p.startswith("401-001-"))]
    return ", ".join((["todas las rentas"] if rentas else []) + rest)


INFO_OBS = ("Mes en curso", "Incluye ", "factura(s) traspasada(s) a otro")


def real_observations(obs: str) -> list[str]:
    """Observaciones que requieren atención (no las informativas: mes en curso, traspasos)."""
    return [o for o in (obs or "").split("; ") if o and not any(i in o for i in INFO_OBS)]


def depurated_row(r: dict[str, Any], cuentas: list[str] | None = None, puestos_propios: bool = False) -> dict[str, Any]:
    keys = ("_id", "factura", "fecha_factura", "fecha_vencimiento", "fecha_cobro", "dias", "cliente", "vendedor_original", "vendedor",
            "vendedor_id", "sucursal_original", "sucursal", "sucursal_id", "centro_costo", "participacion",
            "base_comisionable", "estado", "motivo", "regla")
    out = {k: r.get(k) for k in keys}
    out["base"] = round(r["base"] * r.get("_share", 1), 2)
    # Saldada y sin motivo de exclusión, pero sin líneas en las cuentas que comisionan (p. ej. solo renta de
    # manipuladores 401-001-007 o maniobras): base $0. Se muestra como «No comisiona» con el motivo. (El estado
    # interno no cambia: un puesto con cuentas propias, p. ej. el gerente, sí puede comisionarla.)
    if (cuentas and r.get("estado") == "Comisiona" and abs(out["base_comisionable"] or 0) < 0.005
            and abs(out["base"]) >= 0.005):
        out["estado"] = "Solo para puestos con otras cuentas" if puestos_propios else "No comisiona"
        out["motivo"] = f"Sin ingresos en las cuentas que comisionan ({', '.join(cuentas)})"
    if r.get("posterior") and out["estado"] == "Comisiona" and not out["motivo"]:
        out["motivo"] = f"Nota de crédito posterior a {r['posterior']}: resta en el mes en que se emite"
    shown = sorted((r.get("cuentas") or {}).items())
    if cuentas and not FULL_DETAIL:  # solo lo que comisiona: las cuentas elegidas y sus notas de crédito
        shown = [(c, v) for c, v in shown if _match_account(c, cuentas) or (_is_credit_note_account(c) and v)]
    out["cuentas_txt"] = "; ".join(f"{c}: {v:,.2f}" for c, v in shown)
    return out


STATE_ES = {"posted": "Publicado", "draft": "Borrador", "cancel": "Cancelado"}
PAY_ES = {"not_paid": "Sin pagar", "in_payment": "En proceso de pago", "paid": "Pagado", "partial": "Pagado parcialmente",
          "reversed": "Revertido", "invoicing_legacy": "Sistema anterior"}


def _detail_row(l: dict[str, Any], m: dict[str, Any]) -> dict[str, Any]:
    d, c = num(l["debit"]), num(l["credit"])
    return {"_id": m2o_id(l["move_id"]), "fecha": l["date"], "cliente": m2o_label(l["partner_id"]),
            "referencia": m.get("ref") or "", "asiento": m2o_label(l["move_id"]),
            "estado": STATE_ES.get(m.get("state", "posted"), m.get("state")), "cuenta": m2o_label(l["account_id"]),
            "debito": round(d, 2), "credito": round(c, 2), "neto": round(c - d, 2),
            "vendedor": m2o_label(m.get("invoice_user_id")) or "", "sucursal": m2o_label(m.get("branch_office_id")) or "",
            "centro_costo": m2o_label(l["cost_center_id"]) or "",
            "estado_pago": PAY_ES.get(m.get("payment_state") or "", m.get("payment_state") or "")}
