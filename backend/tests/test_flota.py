"""Balance de flota: déficit, excedente y traslados sugeridos (lógica pura, sin Odoo)."""
from app.services.flota import WINDOW, Cell, balance, transfers


def cell(demanda: float, disponible: float, ocupadas: int, disponibles: int, recolectar: int = 0, taller: int = 0) -> Cell:
    return Cell(occ_days=demanda * WINDOW, avail_days=disponible * WINDOW, ocupadas=ocupadas, disponibles=disponibles,
                recolectar=recolectar, taller=taller, taller_dias=[100] * taller)


def test_deficit_when_demand_presses_capacity():
    # 10 ocupadas en promedio y casi nada disponible: necesita 12 (10 × 1.15 → 11.5 ↑), tiene 10 → faltan 2
    rows = balance({(1, "TIJ 19"): cell(10, 0.5, 10, 0)}, {})
    r = rows[0]
    assert r["necesidad"] == 12 and r["deficit"] == 2 and r["excedente"] == 0
    assert r["uso"] >= 85


def test_no_deficit_when_use_is_low_even_if_capacity_short():
    # Capacidad corta pero con uso bajo (mucho disponible en el mes): no se declara déficit
    rows = balance({(1, "TIJ 19"): cell(4, 4, 3, 1)}, {})
    assert rows[0]["deficit"] == 0


def test_excess_keeps_one_in_reserve():
    # Demanda 2 → necesidad 3; capacidad 2 + 8 = 10 → sobran min(8 − 1, 10 − 3 − 1) = 6
    rows = balance({(2, "TIJ 19"): cell(2, 8, 2, 8)}, {})
    assert rows[0]["excedente"] == 6


def test_season_factor_raises_need():
    rows = balance({(1, "TIJ 19"): cell(10, 0.5, 10, 0)}, {"TIJ 19": 1.3})
    assert rows[0]["necesidad"] == 15 and rows[0]["deficit"] == 5


def test_transfers_match_same_family_only():
    rows = balance({(1, "TIJ 19"): cell(10, 0.5, 10, 0), (2, "TIJ 19"): cell(2, 8, 2, 8),
                    (3, "ART 45"): cell(1, 9, 1, 9)}, {})
    moves = transfers(rows)
    assert moves == [{"familia": "TIJ 19", "de": 2, "a": 1, "unidades": 2, "uso_destino": rows[0]["uso"],
                      "uso_origen": rows[1]["uso"], "disp_origen": 8}]


def test_transfers_never_exceed_excess():
    rows = balance({(1, "TIJ 19"): cell(20, 0.5, 20, 0), (2, "TIJ 19"): cell(2, 4, 2, 4)}, {})
    moves = transfers(rows)
    assert sum(m["unidades"] for m in moves) == rows[1]["excedente"] == 2


def test_baseline_counts_overdue_states_per_day_and_warehouse():
    from app.services.flota import baseline
    names = {1: "rented", 3: "available", 7: "service - garage", 9: "subasta"}
    rows = [("2026-11-30", 10, 7, 120, 3),   # taller más de 90 días → por revisar
            ("2026-11-30", 10, 7, 20, 2),    # taller reciente → bien
            ("2026-11-30", 11, 1, 10, 5),    # rentadas
            ("2026-11-30", 11, 3, 95, 1),    # disponible más de 90 días → por revisar
            ("2026-11-30", 11, 9, 400, 4)]   # subasta excluida de la flota
    b = baseline(rows, names, occ={1}, avail={3}, excl={9})["2026-11-30"]
    assert (b["flota"], b["revisar"], b["ocupadas"], b["disponibles"]) == (11, 4, 5, 1)
    assert b["wh_revisar"][10] == 3 and b["wh_flota"][11] == 6


def test_excluded_warehouses_by_name_or_id():
    from app.services.flota import excluded_warehouses
    names = {1: "Corporativo", 2: "Toluca", 3: "Puebla"}
    assert excluded_warehouses(names, {"corporativo", "3"}) == {1, 3}
    assert excluded_warehouses(names, set()) == set()


def test_fleet_report_renders_cards_and_transfers():
    from datetime import date, datetime
    from app.schemas.kpis import Column, KpiCard, KpiFilters, ModuleKpis, Period, Table
    from app.services.fleet_report import render
    f = KpiFilters(date_from=date(2026, 12, 1), date_to=date(2026, 12, 2))
    k = ModuleKpis(module="flota", filters=f, period=Period(date_from=f.date_from, date_to=f.date_to),
                   generated_at=datetime(2026, 12, 2), notes=["Balance al cierre del 02/12/2026"],
                   cards=[KpiCard(key="deficit", label="Unidades que faltan", value=79, unit="count")],
                   tables=[Table(key="traslados", title="T", columns=[Column(key="familia", label="Familia"),
                                                                      Column(key="unidades", label="U", type="number")],
                                 rows=[{"familia": "TORR. <ILUM>", "unidades": 7}])])
    subject, body = render(k, "https://bi.example/flota")
    assert subject == "Balance de flota · faltan 79 unidades"
    assert "TORR. &lt;ILUM&gt;" in body and "https://bi.example/flota" in body
