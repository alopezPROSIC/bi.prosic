"""Vista del módulo para Finanzas (César Nava, 7-dic-2026): solo lo que comisiona, sin el cobrado de todas las cuentas."""
import pytest

from app.services import comisiones
from app.services.commission_plan import Depuracion
from test_comisiones_calculo import configure, plan


@pytest.fixture(autouse=True)
def short_view(monkeypatch):
    monkeypatch.setattr(comisiones, "FULL_DETAIL", False)


def test_module_shows_only_what_commissions():
    from test_comisiones import run, tables

    configure(plan(depuracion=Depuracion(cuentas=["401-001-%"])))
    k = run()
    t = tables(k)
    assert not {"facturas_excluidas", "facturas_comisionan", "base_cuenta", "detalle_facturacion"} & set(t)
    cards = {c.key: c for c in k.cards}
    assert "base_comision" not in cards and "facturas_excluidas" not in cards
    assert cards["base_depurada"].label.startswith("Base comisionable (todas las rentas)")
    dep = {r["factura"]: r for r in t["facturas_depuradas"].rows}
    assert "FMTY/5" not in dep  # solo maniobra: no comisiona y no se muestra
    assert {c.key for c in t["facturas_depuradas"].columns}.isdisjoint({"base", "estado"})
    assert cards["facturas_comisionan"].value == len([r for r in dep.values() if r["base_comisionable"]])
    calc = {c.key: c.label for c in t["calculo_comisiones"].columns}
    assert calc["base"] == "Base comisionable"
    assert not any(n.startswith("Cuentas de comisión (lista de Finanzas)") for n in k.notes)


def test_breakdown_lists_only_commission_accounts():
    from test_comisiones_calculo import run as run_dep

    configure(plan(depuracion=Depuracion(cuentas=["401-001-001"])))
    rows = {r["factura"]: r for r in next(t for t in run_dep().tables if t.key == "facturas_depuradas").rows}
    assert all("401-002-001" not in r["cuentas_txt"] for r in rows.values())  # sin maniobras
    assert "401-001-001: 1,000.00" in rows["FMTY/7"]["cuentas_txt"]


def test_accounts_label_collapses_rentas():
    assert comisiones.cuentas_label(["401-001-%", "401-001-002", "401-003-001"]) == "todas las rentas, 401-003-001"
    assert comisiones.cuentas_label(["401-001-001"]) == "401-001-001"
