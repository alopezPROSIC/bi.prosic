"""Registro de comisiones pagadas: cierre de mes, meses cerrados congelados y facturas ya pagadas."""
import asyncio
from datetime import date

from fake_odoo import FakeOdoo
from test_comisiones import RELATIONS, build_data
from test_comisiones_calculo import client, configure, login, plan

from app.cache import Cache
from app.config import get_settings
from app.schemas.kpis import KpiFilters
from app.services.commission_plan import Depuracion, apply_paid, get_plan_store
from app.services.registry import get_module_kpis

P = plan(depuracion=Depuracion(cuentas=["401-001-001"]))


def row(iid, cobro, cuentas, estado="Comisiona", vendedor_id=7, share=1.0):
    return {"_id": iid, "factura": f"F/{iid}", "fecha_cobro": cobro, "cuentas": cuentas, "ingreso": {k: v for k, v in cuentas.items() if v > 0},
            "base": sum(cuentas.values()), "estado": estado, "motivo": "", "regla": "", "_share": share,
            "vendedor_id": vendedor_id, "base_comisionable": cuentas.get("401-001-001", 0.0) * share}


CLOSED = {"2026-09": [row(1, "2026-09-20", {"401-001-001": 1000.0}), row(2, "2026-09-25", {"401-001-001": 500.0}),
                      row(3, "2026-09-28", {"401-001-001": 300.0})]}


def test_invoice_paid_in_closed_month_only_commissions_the_difference():
    # 1: se desconcilió el pago de septiembre, se aplicó una nota de crédito de 100 y quedó saldada en octubre
    clean = [row(1, "2026-10-05", {"401-001-001": 1000.0, "402-001-001": -100.0}),
             row(2, "2026-10-06", {"401-001-001": 500.0}),  # 2: reapareció sin cambios
             row(4, "2026-10-07", {"401-001-001": 800.0})]  # 4: nueva
    out, _ = apply_paid(P, clean, CLOSED, ["2026-10"])
    r = {x["_id"]: x for x in out}
    assert r[1]["estado"] == "Comisiona" and r[1]["base"] == -100
    assert r[1]["base_comisionable"] == -100  # prorrateo de la nota de crédito sobre la renta
    assert "Diferencia contra lo pagado en" in r[1]["regla"]
    assert r[2]["estado"] == "No comisiona" and r[2]["base_comisionable"] == 0 and "Ya pagada" in r[2]["motivo"]
    assert r[4]["base_comisionable"] == 800


def test_closed_month_shows_what_was_paid_and_warns_changes():
    clean = [row(1, "2026-09-20", {"401-001-001": 1000.0}),
             row(2, "2026-09-25", {"401-001-001": 450.0}),  # cambió en Odoo después del cierre
             row(5, "2026-09-26", {"401-001-001": 200.0})]  # apareció después del cierre
    out, notes = apply_paid(P, clean, CLOSED, ["2026-09"])
    assert sorted((x["_id"], x["base"]) for x in out) == [(1, 1000.0), (2, 500.0), (3, 300.0)]
    assert len(notes) == 1 and "2 factura(s) cambiaron" in notes[0] and "$150.00" in notes[0]


def test_without_closures_nothing_changes():
    clean = [row(1, "2026-10-05", {"401-001-001": 1000.0})]
    out, notes = apply_paid(P, clean, {}, ["2026-10"])
    assert out == clean and notes == []


def kpis(d0, d1):
    odoo = FakeOdoo(build_data(), relations=RELATIONS)
    return asyncio.run(get_module_kpis(odoo, Cache(""), get_settings(), "comisiones",
                                       KpiFilters(date_from=d0, date_to=d1, compare="none"), use_cache=False))


def test_api_close_list_and_reopen():
    configure(P)
    with client() as c:
        h = login(c, "admin", "admin123")
        assert c.post("/api/comisiones/cierres/2026-09", headers=login(c, "ana", "ana123")).status_code == 403
        assert c.post("/api/comisiones/cierres/2999-01", headers=h).status_code == 400  # no ha terminado
        r = c.post("/api/comisiones/cierres/2026-09", headers=h)
        assert r.status_code == 200, r.text
        (cierre,) = r.json()["cierres"]
        assert cierre["mes"] == "2026-09" and cierre["facturas"] == 1 and cierre["base"] == 700  # FMTY/8
        assert c.post("/api/comisiones/cierres/2026-09", headers=h).status_code == 409  # ya cerrado
        assert c.post("/api/comisiones/cierres/2026-08", headers=h).status_code == 409  # anterior al último cierre
        d = c.get("/api/comisiones/cierres/2026-09", headers=h).json()
        assert any(v["vendedor"] == "Ana Ventas" for v in d["vendedores"])
        snap = get_plan_store("").closures()["2026-09"]
        assert [f["factura"] for f in snap] == ["FMTY/8"]
        # el mes cerrado se muestra como se pagó
        k = kpis(date(2026, 9, 1), date(2026, 9, 30))
        assert any("está cerrado" in n for n in k.notes)
        assert c.delete("/api/comisiones/cierres/2026-08", headers=h).status_code == 409  # no es el último
        r = c.delete("/api/comisiones/cierres/2026-09", headers=h)
        assert r.status_code == 200 and r.json()["cierres"] == []
