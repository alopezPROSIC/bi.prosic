"""Comisiones: facturas intercompañía (precio al cliente) y notas de crédito posteriores a la comisión."""
import asyncio
from datetime import date

from fake_odoo import FakeOdoo
from test_comisiones import ACC, D, RELATIONS, TODAY, build_data, m

from app.cache import Cache
from app.config import get_settings
from app.schemas.kpis import KpiFilters
from app.services.registry import get_module_kpis

ARR = 6281


def data() -> dict:
    d = build_data()
    moves, lines, partials = d["account.move"], d["account.move.line"], d["account.partial.reconcile"]
    d["res.partner"] = [{"id": ARR, "name": "ARRENDADORA PROSIC", "vat": "APR160530IR7"},
                        {"id": 12707, "name": "ADEC ARRENDADORA Y DESARROLLADORA CIVIL", "vat": "AAD150323GA3"}]

    def move(mid, name, mtype, when, partner=None, journal=1, **kw):
        moves.append({"id": mid, "name": name, "move_type": mtype, "invoice_date": when, "date": when, "ref": "",
                      "partner_id": partner or m(900 + mid, f"Cliente {mid}"), "invoice_user_id": m(7, "Ana Ventas"),
                      "branch_office_id": m(1, "01 Monterrey"), "payment_state": "paid", "amount_total_signed": 0,
                      "amount_residual_signed": 0.0, "journal_id": m(journal), "state": "posted", **kw})

    def line(lid, mid, acc, debit=0.0, credit=0.0, discount=0.0, matched_credit=(), matched_debit=(), journal=1):
        mv = next(x for x in moves if x["id"] == mid)
        lines.append({"id": lid, "move_id": m(mid, mv["name"]), "account_id": m(acc, "cta"), "debit": debit,
                      "credit": credit, "date": mv["date"], "partner_id": mv["partner_id"], "discount": discount,
                      "cost_center_id": m(1, "01 Plataformas de Elevación"), "product_id": False,
                      "journal_id": m(journal), "parent_state": "posted", "matched_credit_ids": list(matched_credit),
                      "matched_debit_ids": list(matched_debit)})

    # J: renta a ARRENDADORA PROSIC: precio al cliente 2,000 con 5 % de descuento (1,900 en Odoo), cobrada en banco
    move(50, "FMTY/50", "out_invoice", D(10), partner=m(ARR, "ARRENDADORA PROSIC"))
    line(501, 50, ACC["renta"], credit=1900, discount=5); line(502, 50, ACC["cxc"], debit=2204, matched_credit=[150])
    move(51, "BX947/50", "entry", D(3), journal=2); line(511, 51, ACC["cxc"], credit=2204, journal=2)
    partials.append({"id": 150, "debit_move_id": m(502), "credit_move_id": m(511), "amount": 2204, "max_date": D(3)})
    # J2: otro cliente con descuento: NO se ajusta
    move(52, "FMTY/52", "out_invoice", D(10), partner=m(12707, "ADEC ARRENDADORA Y DESARROLLADORA CIVIL"))
    line(521, 52, ACC["renta"], credit=900, discount=10); line(522, 52, ACC["cxc"], debit=1044, matched_credit=[152])
    move(53, "BX947/52", "entry", D(3), journal=2); line(531, 53, ACC["cxc"], credit=1044, journal=2)
    partials.append({"id": 152, "debit_move_id": m(522), "credit_move_id": m(531), "amount": 1044, "max_date": D(3)})

    # K: renta 700 cobrada el mes pasado (FMTY/8 en build_data, id 16) y nota de crédito de 100 este mes que se
    # devuelve al cliente (conciliada con un pago de salida, no contra una factura) → resta 100 este mes
    move(60, "NCMTY/60", "out_refund", D(5), partner=m(916, "Cliente 16"), journal=4, reversed_entry_id=m(16, "FMTY/8"))
    line(601, 60, ACC["nc_renta"], debit=100, journal=4); line(602, 60, ACC["cxc"], credit=116, matched_debit=[160], journal=4)
    move(61, "BX947/60", "entry", D(2), journal=2); line(611, 61, ACC["cxc"], debit=116, journal=2)
    partials.append({"id": 160, "debit_move_id": m(611), "credit_move_id": m(602), "amount": 116, "max_date": D(2)})
    # L: nota de crédito aplicada contra su factura (FMTY/7, id 13, ya se resta al saldarla) → no se duplica
    next(x for x in moves if x["id"] == 14)["reversed_entry_id"] = m(13, "FMTY/7")
    next(x for x in lines if x["id"] == 142)["matched_debit_ids"] = [107]
    # M: nota de crédito sobre una factura que NO comisionó (FMTY/3, id 5, saldada con póliza) → no resta
    move(62, "NCMTY/62", "out_refund", D(4), journal=4, reversed_entry_id=m(5, "FMTY/3"))
    line(621, 62, ACC["nc_renta"], debit=50, journal=4); line(622, 62, ACC["cxc"], credit=58, journal=4)
    return d


def run(**settings):
    odoo = FakeOdoo(data(), relations=RELATIONS)
    f = KpiFilters(date_from=date(2026, 10, 1), date_to=TODAY, compare="none")
    s = get_settings().model_copy(update=settings)
    return asyncio.run(get_module_kpis(odoo, Cache(""), s, "comisiones", f, use_cache=False))


def rows(k, key="facturas_comisionan"):
    return {r["factura"]: r for r in next(t for t in k.tables if t.key == key).rows}


def test_intercompany_invoice_commissions_client_price():
    k = run()
    inc = rows(k)
    assert inc["FMTY/50"]["base"] == 2000 and inc["FMTY/50"]["ajuste_cliente"] == 100
    assert inc["FMTY/52"]["base"] == 900 and inc["FMTY/52"]["ajuste_cliente"] == 0  # otro cliente: sin ajuste
    dep = rows(k, "facturas_depuradas")
    assert dep["FMTY/50"]["base_comisionable"] == 2000


def test_intercompany_adjustment_can_be_turned_off():
    assert rows(run(COMMISSION_GROSSUP_PARTNERS=""))["FMTY/50"]["base"] == 1900


def test_later_credit_note_subtracts_in_its_month():
    k = run()
    inc = rows(k)
    assert inc["NCMTY/60"]["base"] == -100 and inc["NCMTY/60"]["vendedor"] == "Ana Ventas"
    assert inc["NCMTY/60"]["cobro"] == "Nota de crédito posterior a FMTY/8"
    assert "NCMTY/2" not in inc  # aplicada contra su factura: ya está en FMTY/7
    assert inc["FMTY/7"]["base"] == 900
    assert "NCMTY/62" not in inc  # su factura no comisionó
    dep = rows(k, "facturas_depuradas")
    assert dep["NCMTY/60"]["estado"] == "Comisiona" and dep["NCMTY/60"]["base_comisionable"] == -100
    assert "Nota de crédito posterior a FMTY/8" in dep["NCMTY/60"]["motivo"]
    cards = {c.key: c for c in k.cards}
    assert cards["facturas_cobradas"].value == 6  # 4 de build_data + FMTY/50 + FMTY/52 (la nota no cuenta)
