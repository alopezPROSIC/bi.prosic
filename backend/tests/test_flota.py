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
