"""Balance de flota (fase 2 · Flota): calidad de datos por almacén, déficit y excedente por familia, y traslados
sugeridos. Todo sale del Histórico de flota local (estado de cada unidad al cierre de cada día); no consulta Odoo y no
escribe en Odoo: los traslados son sugerencias para que Operaciones las revise y capture.

Definiciones (una sola vez, aquí):

- Ocupadas: estados de FLEET_OCCUPIED_STATES (Rentado, Rentado-Servicio, Entrega), igual que la Ocupación diaria.
- Uso de lo disponible = unidades-día ocupadas ÷ (ocupadas + disponibles) en los últimos 30 días. A diferencia de la
  Ocupación (que divide entre toda la flota, taller incluido), mide la presión de la demanda sobre lo que sí se
  puede rentar: es la que decide si una sucursal necesita más equipos.
- Demanda = promedio diario de unidades ocupadas en los últimos 30 días.
- Demanda esperada (próximas 4 semanas) = demanda × factor de temporada de la familia (lo que cambió la demanda de
  esa familia del mismo periodo del año pasado a las 4 semanas siguientes), acotado entre 0.7 y 1.3.
- Necesidad = demanda esperada + 15 % de holgura, redondeado hacia arriba.
- Capacidad = ocupadas + disponibles + por recolectar (regresan pronto). No cuenta taller ni subasta.
- Déficit: capacidad < necesidad y uso de lo disponible ≥ 85 %. Excedente: disponibles que sobran sobre la
  necesidad, dejando 1 de reserva.
"""
from __future__ import annotations

import asyncio
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..config import Settings, runtime_settings
from ..schemas.kpis import Chart, ChartSeries, Column, KpiCard, Table
from .common import Ctx, ModuleUnavailable, card
from .fleet_history import get_fleet_store, state_label
from .historico import _company_warehouses, resolve_states

Result = tuple[list[KpiCard], list[Chart], list[Table]]

WINDOW = 30            # días de demanda observada
HORIZON = 28           # semanas que se proyectan (4)
MARGIN = 0.15          # holgura sobre la demanda esperada
HIGH_USE = 85.0        # % de uso de lo disponible a partir del cual una sucursal está presionada
SEASON_CLIP = (0.7, 1.3)
RESERVE = 1            # disponibles que se dejan en la sucursal de origen
TREND_WEEKS = 26       # línea base: una lectura por semana, medio año hacia atrás
COMPARE_WEEKS = 4      # las tarjetas se comparan contra hace 4 semanas

# Revisiones de calidad de datos: estado (nombre en Odoo) → (días a partir de los cuales se revisa, qué confirmar).
# Son puntos de partida; se ajustan con Operaciones.
QUALITY_RULES: dict[str, tuple[int, str]] = {
    "to deliver": (7, "¿Ya se entregó? Debería estar Rentado"),
    "to collect": (14, "¿Ya se recolectó? Debería estar Disponible o en Inspección"),
    "inspection": (14, "¿Sigue en inspección o ya está Disponible / en Taller?"),
    "rented - service": (30, "¿Sigue el servicio en obra?"),
    "service - garage": (90, "¿Sigue en taller? Si no tiene arreglo, ¿va a subasta o baja?"),
    "available": (90, "¿Existe físicamente en este almacén?"),
    "rented": (180, "¿Tiene contrato vigente?"),
    "subasta": (180, "¿Ya se vendió? Dar de baja en Flota"),
}
GARAGE = {"service - garage", "inspection"}
DETAIL_LIMIT = 1000


@dataclass
class Cell:
    """Una familia en un almacén."""
    occ_days: float = 0.0       # unidades-día ocupadas en la ventana
    avail_days: float = 0.0     # unidades-día disponibles en la ventana
    ocupadas: int = 0           # hoy
    disponibles: int = 0
    recolectar: int = 0
    taller: int = 0
    taller_dias: list[int] = field(default_factory=list)

    @property
    def demanda(self) -> float:
        return self.occ_days / WINDOW

    @property
    def uso(self) -> float | None:
        base = self.occ_days + self.avail_days
        return round(self.occ_days / base * 100, 1) if base else None

    @property
    def capacidad(self) -> int:
        return self.ocupadas + self.disponibles + self.recolectar


def _season(ly_now: dict[str, float], ly_next: dict[str, float], fam: str) -> float:
    now, nxt = ly_now.get(fam, 0.0), ly_next.get(fam, 0.0)
    if now <= 0 or nxt <= 0:
        return 1.0
    return min(max(nxt / now, SEASON_CLIP[0]), SEASON_CLIP[1])


def excluded_warehouses(names: dict[int, str], wanted: set[str]) -> set[int]:
    """Ids de almacén a dejar fuera del balance: por id o por nombre (sin distinguir mayúsculas)."""
    return {wid for wid, name in names.items() if str(wid) in wanted or (name or "").strip().lower() in wanted}


def balance(cells: dict[tuple[int, str], Cell], season: dict[str, float]) -> list[dict[str, Any]]:
    """Necesidad, déficit y excedente por (almacén, familia)."""
    out = []
    for (wh, fam), c in cells.items():
        esperada = c.demanda * season.get(fam, 1.0)
        necesidad = math.ceil(esperada * (1 + MARGIN) - 1e-9) if esperada > 0 else 0
        uso = c.uso
        deficit = necesidad - c.capacidad if c.capacidad < necesidad and (uso or 0) >= HIGH_USE else 0
        excedente = max(0, min(c.disponibles - RESERVE, c.capacidad - necesidad - RESERVE)) if not deficit else 0
        out.append({"wh": wh, "familia": fam, "cell": c, "esperada": esperada, "necesidad": necesidad,
                    "deficit": deficit, "excedente": excedente, "uso": uso})
    return out


def baseline(rows: list[tuple[str, int, int, int, int]], names: dict[int, str], occ: set[int], avail: set[int],
             excl: set[int]) -> dict[str, dict[str, Any]]:
    """Por día: flota, unidades con dato por revisar (total y por almacén), ocupadas y disponibles.
    ``rows`` = (día, almacén, estado, días en el estado, unidades)."""
    out: dict[str, dict[str, Any]] = defaultdict(lambda: {"flota": 0, "revisar": 0, "ocupadas": 0, "disponibles": 0,
                                                          "wh_flota": Counter(), "wh_revisar": Counter()})
    for day, wh, st, age, n in rows:
        if st in excl:
            continue
        d = out[day]
        d["flota"] += n
        d["wh_flota"][wh] += n
        rule = QUALITY_RULES.get(names.get(st or 0, ""))
        if rule and age > rule[0]:
            d["revisar"] += n
            d["wh_revisar"][wh] += n
        if st in occ:
            d["ocupadas"] += n
        elif st in avail:
            d["disponibles"] += n
    return dict(out)


def transfers(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Empareja, por familia, los déficit más grandes con los excedentes más grandes (no considera distancias)."""
    by_fam: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for r in rows:
        if r["deficit"]:
            by_fam[r["familia"]][0].append(dict(r, falta=r["deficit"]))
        elif r["excedente"]:
            by_fam[r["familia"]][1].append(dict(r, sobra=r["excedente"]))
    moves = []
    for fam, (need, spare) in by_fam.items():
        need.sort(key=lambda r: -r["falta"])
        spare.sort(key=lambda r: (-r["sobra"], r["uso"] or 0))
        for n in need:
            for s in spare:
                if n["falta"] <= 0:
                    break
                k = min(n["falta"], s["sobra"])
                if k <= 0:
                    continue
                moves.append({"familia": fam, "de": s["wh"], "a": n["wh"], "unidades": k,
                              "uso_destino": n["uso"], "uso_origen": s["uso"], "disp_origen": s["cell"].disponibles})
                n["falta"] -= k
                s["sobra"] -= k
    return moves


async def build(ctx: Ctx) -> Result:
    settings: Settings = ctx.settings or runtime_settings()
    store = get_fleet_store(ctx.history.path if ctx.history else settings.HISTORY_DB_PATH)
    if not store.enabled:
        raise ModuleUnavailable("El balance de flota requiere el Histórico de flota (HISTORY_DB_PATH).")
    meta = await asyncio.to_thread(store.meta)
    if not meta.get("built_until"):
        raise ModuleUnavailable("El Histórico de flota se está generando por primera vez. Vuelve en unos minutos.")
    if ctx.branch_ids():
        ctx.restrict("Balance de flota", "sucursal")
    states = dict(await asyncio.to_thread(store.states))
    names = {sid: n.lower() for sid, n in states.items()}
    occ, excl = resolve_states(list(states.items()), settings)
    avail = {sid for sid, n in names.items() if n == "available"}
    wh_ids = ctx.warehouse_ids() or await _company_warehouses(ctx)
    wh_names = await asyncio.to_thread(store.warehouses)
    today = date.fromisoformat(meta["built_until"])
    w0 = today - timedelta(days=WINDOW - 1)
    ly = today - timedelta(days=364)  # mismo día de la semana, un año antes
    trend_days = [today - timedelta(weeks=k) for k in range(TREND_WEEKS - 1, -1, -1)]
    prev_end = w0 - timedelta(days=1)
    (window_rows, ly_now_rows, ly_next_rows, units, other, archived, trend_rows,
     prev_rows) = await asyncio.gather(
        asyncio.to_thread(store.family_warehouse_days, w0, today, wh_ids),
        asyncio.to_thread(store.group_days, ly - timedelta(days=WINDOW - 1), ly, wh_ids, "familia"),
        asyncio.to_thread(store.group_days, ly + timedelta(days=1), ly + timedelta(days=HORIZON), wh_ids, "familia"),
        asyncio.to_thread(store.units_on, today, wh_ids),
        asyncio.to_thread(store.units_on, today, wh_ids, False),
        asyncio.to_thread(store.archived_counts),
        asyncio.to_thread(store.state_age_counts, trend_days, wh_ids),
        asyncio.to_thread(store.family_warehouse_days, prev_end - timedelta(days=WINDOW - 1), prev_end, wh_ids))
    ctx.note(f"Balance al cierre del {today:%d/%m/%Y} con la demanda de los últimos {WINDOW} días; no usa el periodo "
             "de los filtros (sí el almacén y la compañía). Los traslados son sugerencias: no consideran distancias "
             "ni costos y no se capturan en Odoo.")

    def per_day(rows: list[tuple]) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        for fam, st, n in rows:
            if st in occ:
                out[fam] += n
        return out

    ly_now, ly_next = per_day(ly_now_rows), per_day(ly_next_rows)
    ly_now = {k: v / WINDOW for k, v in ly_now.items()}
    ly_next = {k: v / HORIZON for k, v in ly_next.items()}

    wanted = {x.strip().lower() for x in settings.FLEET_BALANCE_EXCLUDED_WAREHOUSES.split(",") if x.strip()}
    skip = excluded_warehouses(wh_names, wanted)
    if skip:
        ctx.note("Fuera del balance y de los traslados (ajuste del panel): "
                 + ", ".join(sorted(wh_names.get(w, str(w)) for w in skip))
                 + ". Sí aparecen en la calidad de datos y en el listado de unidades.")
    cells: dict[tuple[int, str], Cell] = defaultdict(Cell)
    for wh, fam, st, n in window_rows:
        if wh in skip:
            continue
        if st in occ:
            cells[(wh, fam)].occ_days += n
        elif st in avail:
            cells[(wh, fam)].avail_days += n
    fleet = [u for u in units if u["state_id"] not in excl]
    for u in fleet:
        name = names.get(u["state_id"] or 0, "")
        u["dias"] = (today - date.fromisoformat(u["since"])).days if u.get("since") else None
        u["estado"] = state_label(states.get(u["state_id"] or 0, ""))
        if u["warehouse_id"] in skip:
            continue
        c = cells[(u["warehouse_id"], u["familia"])]
        if u["state_id"] in occ:
            c.ocupadas += 1
        elif u["state_id"] in avail:
            c.disponibles += 1
        elif name == "to collect":
            c.recolectar += 1
        elif name in GARAGE:
            c.taller += 1
            c.taller_dias.append(u["dias"] or 0)

    season = {fam: _season(ly_now, ly_next, fam) for fam in {f for _, f in cells}}
    rows = balance(cells, season)
    moves = transfers(rows)
    whn = lambda wh: wh_names.get(wh, "Sin almacén")  # noqa: E731

    # ---------------- calidad de datos
    flagged = []
    for u in fleet:
        rule = QUALITY_RULES.get(names.get(u["state_id"] or 0, ""))
        if rule and u["dias"] is not None and u["dias"] > rule[0]:
            flagged.append((u, rule))
    total_by_wh = Counter(u["warehouse_id"] for u in fleet)
    flag_by_wh: dict[int, Counter] = defaultdict(Counter)
    for u, _ in flagged:
        flag_by_wh[u["warehouse_id"]][u["estado"]] += 1
    rule_states = [state_label(states[sid]) for sid in states if names[sid] in QUALITY_RULES]
    base = baseline(trend_rows, names, occ, avail, excl)
    ago = base.get((today - timedelta(weeks=COMPARE_WEEKS)).isoformat())
    prev_occ = sum(n for wh, _, st, n in prev_rows if st in occ and wh not in skip)
    prev_av = sum(n for wh, _, st, n in prev_rows if st in avail and wh not in skip)

    # ---------------- tarjetas
    tot_occ = sum(c.occ_days for c in cells.values())
    tot_av = sum(c.avail_days for c in cells.values())
    falta = sum(r["deficit"] for r in rows)
    sobra = sum(r["excedente"] for r in rows)
    movidas = sum(m["unidades"] for m in moves)
    def_rows = [r for r in rows if r["deficit"]]
    rescate = sum(min(r["deficit"], r["cell"].taller) for r in def_rows)
    cards = [
        card("flota_total", "Unidades en Odoo › Flota", len(units) + len(other), unit="count",
             hint=f"{len(units):,} de renta + {len(other):,} que no son de renta, al cierre del {today:%d/%m/%Y}"),
        card("flota_hoy", "Unidades de renta", len(fleet), unit="count",
             hint="Las que entran al balance y a la ocupación (sin estados excluidos)"),
        card("uso_disponible", "Uso de lo disponible (30 días)",
             round(tot_occ / (tot_occ + tot_av) * 100, 1) if tot_occ + tot_av else None,
             round(prev_occ / (prev_occ + prev_av) * 100, 1) if prev_occ + prev_av else None, unit="%",
             hint="Ocupadas ÷ (ocupadas + disponibles). No cuenta taller ni subasta. Contra los 30 días anteriores"),
        card("datos_revisar", "Unidades con dato por revisar", len(flagged), ago["revisar"] if ago else None,
             unit="count", higher_is_better=False,
             hint=f"{round(len(flagged) / len(fleet) * 100) if fleet else 0} % de la flota: llevan más días de lo normal en su estado"),
        card("deficit", "Unidades que faltan", falta, unit="count", higher_is_better=False,
             hint=f"En {len(def_rows)} combinaciones de familia y almacén, para las próximas 4 semanas"),
        card("excedente", "Disponibles que sobran", sobra, unit="count", higher_is_better=False,
             hint="Sobre la necesidad de cada almacén, dejando 1 de reserva"),
        card("traslados", "Unidades a trasladar (sugerido)", movidas, unit="count",
             hint=f"{len(moves)} traslados cubren {round(movidas / falta * 100) if falta else 0} % de lo que falta"),
        card("taller_rescate", "Faltantes que están en taller", rescate, unit="count",
             hint="Unidades de la misma familia y almacén en Servicio-Taller o Inspección que cubrirían el déficit"),
    ]

    # ---------------- gráficas
    by_wh: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        by_wh[r["wh"]][0] += r["deficit"]
        by_wh[r["wh"]][1] += r["excedente"]
    charts = [
        Chart(key="balance_almacen", title="Unidades que faltan y que sobran por almacén (próximas 4 semanas)",
              type="bar", unit="count", drill="warehouse_id",
              series=[ChartSeries(key="faltan", label="Faltan"), ChartSeries(key="sobran", label="Sobran")],
              data=[{"label": whn(wh), "_id": wh, "faltan": v[0], "sobran": v[1]}
                    for wh, v in by_wh.items() if v[0] or v[1]]),
        Chart(key="calidad_almacen", title="% de unidades con dato por revisar, por almacén", type="hbar", unit="%",
              drill="warehouse_id", series=[ChartSeries(key="valor", label="% por revisar")],
              data=[{"label": whn(wh), "_id": wh, "valor": round(sum(flag_by_wh[wh].values()) / n * 100, 1)}
                    for wh, n in total_by_wh.items() if n]),
    ]
    if len(base) > 1:
        charts.insert(0, Chart(
            key="linea_base", title=f"Línea base semanal: % de la flota con dato por revisar y uso de lo disponible "
                                    f"({TREND_WEEKS} semanas)", type="line", unit="%", ordered=True,
            series=[ChartSeries(key="revisar", label="% con dato por revisar"),
                    ChartSeries(key="uso", label="Uso de lo disponible (ese día)")],
            data=[{"label": f"{d[8:10]}/{d[5:7]}", "dia": d,
                   "revisar": round(v["revisar"] / v["flota"] * 100, 1) if v["flota"] else 0,
                   "uso": round(v["ocupadas"] / (v["ocupadas"] + v["disponibles"]) * 100, 1)
                   if v["ocupadas"] + v["disponibles"] else 0}
                  for d, v in sorted(base.items())]))

    # ---------------- tablas
    pct = lambda v: None if v is None else round(v, 1)  # noqa: E731
    tables = [
        Table(key="traslados", title="Traslados sugeridos (de mayor a menor)",
              columns=[Column(key="familia", label="Familia"), Column(key="de", label="De"),
                       Column(key="a", label="A"), Column(key="unidades", label="Unidades", type="number"),
                       Column(key="motivo", label="Por qué")],
              rows=[{"familia": m["familia"], "de": whn(m["de"]), "a": whn(m["a"]), "unidades": m["unidades"],
                     "motivo": f"{whn(m['a'])} usa el {m['uso_destino']:.0f} % de lo disponible; {whn(m['de'])} "
                               f"tiene {m['disp_origen']} disponibles y usa el {m['uso_origen'] or 0:.0f} %"}
                    for m in sorted(moves, key=lambda m: -m["unidades"])]),
        Table(key="taller_rescate", title="Déficit que se cubriría reparando lo que ya está en taller",
              columns=[Column(key="familia", label="Familia"), Column(key="almacen", label="Almacén"),
                       Column(key="faltan", label="Faltan", type="number"),
                       Column(key="taller", label="En taller", type="number"),
                       Column(key="dias", label="Días en taller (mediana)", type="days")],
              rows=[{"familia": r["familia"], "almacen": whn(r["wh"]), "faltan": r["deficit"],
                     "taller": r["cell"].taller,
                     "dias": sorted(r["cell"].taller_dias)[len(r["cell"].taller_dias) // 2]}
                    for r in sorted(def_rows, key=lambda r: -r["deficit"]) if r["cell"].taller]),
        Table(key="balance", title="Balance por familia y almacén (déficit primero)",
              columns=[Column(key="familia", label="Familia"), Column(key="almacen", label="Almacén"),
                       Column(key="estado", label="Situación"),
                       Column(key="demanda", label="Demanda (prom. diario 30 d)", type="number"),
                       Column(key="esperada", label="Demanda esperada 4 sem.", type="number"),
                       Column(key="ocupadas", label="Ocupadas hoy", type="number"),
                       Column(key="disponibles", label="Disponibles hoy", type="number"),
                       Column(key="recolectar", label="Por recolectar", type="number"),
                       Column(key="taller", label="En taller", type="number"),
                       Column(key="uso", label="Uso de lo disponible", type="percent"),
                       Column(key="unidades", label="Faltan (+) / sobran (−)", type="number")],
              rows=[{"familia": r["familia"] or "Sin familia", "almacen": whn(r["wh"]),
                     "estado": "Déficit" if r["deficit"] else "Excedente" if r["excedente"] else "Equilibrado",
                     "demanda": round(r["cell"].demanda, 1), "esperada": round(r["esperada"], 1),
                     "ocupadas": r["cell"].ocupadas, "disponibles": r["cell"].disponibles,
                     "recolectar": r["cell"].recolectar, "taller": r["cell"].taller, "uso": pct(r["uso"]),
                     "unidades": r["deficit"] or -r["excedente"]}
                    for r in sorted(rows, key=lambda r: (-r["deficit"], -r["excedente"], r["familia"]))
                    if r["cell"].capacidad or r["cell"].taller]),
        Table(key="calidad_almacen", title="Calidad de datos por almacén",
              columns=[Column(key="almacen", label="Almacén"), Column(key="unidades", label="Unidades", type="number"),
                       Column(key="revisar", label="Por revisar", type="number"),
                       Column(key="pct", label="% por revisar", type="percent"),
                       Column(key="pct_antes", label=f"% hace {COMPARE_WEEKS} semanas", type="percent"),
                       *[Column(key=f"e{i}", label=s, type="number") for i, s in enumerate(rule_states)]],
              rows=[{"almacen": whn(wh), "unidades": n, "revisar": sum(flag_by_wh[wh].values()),
                     "pct": round(sum(flag_by_wh[wh].values()) / n * 100, 1),
                     "pct_antes": round(ago["wh_revisar"][wh] / ago["wh_flota"][wh] * 100, 1)
                     if ago and ago["wh_flota"][wh] else None,
                     **{f"e{i}": flag_by_wh[wh].get(s, 0) for i, s in enumerate(rule_states)}}
                    for wh, n in sorted(total_by_wh.items(), key=lambda kv: -sum(flag_by_wh[kv[0]].values()))]),
        Table(key="calidad_detalle", title="Unidades con dato por revisar (más días primero)", ai_include=False,
              odoo_model="fleet.vehicle",
              columns=[Column(key="placa", label="Placa"), Column(key="serie", label="Serie"),
                       Column(key="equipo", label="Equipo"), Column(key="almacen", label="Almacén"),
                       Column(key="estado", label="Estado"), Column(key="desde", label="Desde", type="date"),
                       Column(key="dias", label="Días", type="days"), Column(key="revisar", label="Qué confirmar")],
              rows=[{"_id": u["id"], "placa": u["plate"] or u["name"], "serie": u["serie"], "equipo": u["product"],
                     "almacen": whn(u["warehouse_id"]), "estado": u["estado"], "desde": u["since"], "dias": u["dias"],
                     "revisar": rule[1]}
                    for u, rule in sorted(flagged, key=lambda x: -(x[0]["dias"] or 0))[:DETAIL_LIMIT]]),
    ]
    # ---------------- composición: todas las unidades de Flota, de renta y no
    if not ctx.warehouse_ids():
        tables.insert(0, Table(
            key="composicion", title="Composición de Odoo › Flota",
            columns=[Column(key="label", label="Unidades"), Column(key="n", label="Cantidad", type="number"),
                     Column(key="nota", label="Qué son")],
            rows=[{"label": "De renta (activas)", "n": len(units), "nota": "Equipos con producto de renta; entran al balance"},
                  {"label": "No son de renta (activas)", "n": len(other),
                   "nota": "Vehículos y transporte de la empresa (utilitarios, camiones, lowboys); no entran al balance"},
                  {"label": "Total activas en Flota", "n": len(units) + len(other), "nota": ""},
                  {"label": "Archivadas de renta", "n": archived.get(True, 0), "nota": "Vendidas o dadas de baja"},
                  {"label": "Archivadas que no son de renta", "n": archived.get(False, 0), "nota": "Vendidas o dadas de baja"},
                  {"label": "Total registradas en Flota", "n": len(units) + len(other) + sum(archived.values()),
                   "nota": "Activas + archivadas"}]))
    # ---------------- todas las unidades registradas en Flota (activas y archivadas), con especificación y disposición
    every = await asyncio.to_thread(store.all_units, wh_ids)
    tables.append(Table(
        key="todas_unidades", title=f"Todas las unidades registradas en Flota ({len(every):,}): especificación y disposición",
        ai_include=False, odoo_model="fleet.vehicle",
        columns=[Column(key="placa", label="Placa"), Column(key="serie", label="Serie"),
                 Column(key="no_serie", label="No. de serie"), Column(key="equipo", label="Equipo"),
                 Column(key="modelo", label="Modelo"), Column(key="familia", label="Familia"),
                 Column(key="subfamilia", label="SubFamilia"), Column(key="centro", label="Centro de costo"),
                 Column(key="propietario", label="Propietario"), Column(key="tipo", label="Tipo"),
                 Column(key="situacion", label="Situación"), Column(key="estado", label="Estado (último)"),
                 Column(key="almacen", label="Almacén (último)"), Column(key="desde", label="En el estado desde", type="date"),
                 Column(key="alta", label="Alta en Flota", type="date"), Column(key="baja", label="Archivada el", type="date")],
        rows=[{"_id": u["id"], "placa": u["plate"] or u["name"], "serie": u["serie"], "no_serie": u["serial_no"],
               "equipo": u["product"] or u["name"], "modelo": u["model"], "familia": u["familia"],
               "subfamilia": u["subfamilia"], "centro": u["cost_center"], "propietario": u["owner"],
               "tipo": "Renta" if u["rental"] else "No es de renta",
               "situacion": "Activa" if u["active"] else "Archivada (vendida o baja)",
               "estado": state_label(u["state"]) if u["state"] else "", "almacen": u["warehouse"],
               "desde": (u["state_date"] or "")[:10] or None, "alta": (u["created"] or "")[:10] or None,
               "baja": None if u["active"] else ((u["baja"] or "")[:10] or None)}
              for u in sorted(every, key=lambda u: (not u["active"], not u["rental"], u["warehouse"], u["familia"],
                                                    u["plate"] or u["name"]))]))
    rules_txt = "; ".join(f"{state_label(k)} más de {d} días" for k, (d, _) in QUALITY_RULES.items())
    ctx.note(f"Dato por revisar = {rules_txt}. Son puntos de partida para ajustar con Operaciones.")
    return cards, charts, tables
