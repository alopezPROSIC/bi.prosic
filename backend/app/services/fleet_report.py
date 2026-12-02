"""Reporte semanal de Balance de flota por correo, para Operaciones.

Apagado mientras FLEET_REPORT_RECIPIENTS esté vacío. Se envía el día FLEET_REPORT_WEEKDAY a SUMMARY_HOUR, una vez
por semana, con lo mismo que muestra el módulo «Balance de flota»: tarjetas, traslados sugeridos, déficit que se
cubriría con lo que está en taller y calidad de datos por almacén. Solo lectura: no toca Odoo.
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..cache import Cache
from ..config import Settings
from ..odoo_client import OdooClient
from ..schemas.kpis import KpiFilters, ModuleKpis
from .commission_plan import get_plan_store
from .registry import get_module_kpis
from .summary import _send

log = logging.getLogger("prosic.fleet_report")
TOP = 10


def recipients(settings: Settings) -> list[str]:
    return [r.strip() for r in settings.FLEET_REPORT_RECIPIENTS.split(",") if r.strip()]


def enabled(settings: Settings) -> bool:
    return bool(settings.SMTP_HOST and recipients(settings))


def _num(v: Any, unit: str = "") -> str:
    if v is None:
        return "—"
    if unit == "%":
        return f"{v:,.1f} %"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"


def _table(k: ModuleKpis, key: str, cols: list[tuple[str, str]], limit: int = TOP) -> str:
    t = next((t for t in k.tables if t.key == key), None)
    if not t or not t.rows:
        return "<p style='color:#666'>Sin renglones.</p>"
    types = {c.key: c.type for c in t.columns}
    head = "".join(f"<th style='text-align:left;padding:4px 8px;border-bottom:1px solid #ccc'>{html.escape(lbl)}</th>"
                   for _, lbl in cols)
    body = ""
    for r in t.rows[:limit]:
        cells = "".join(
            f"<td style='padding:4px 8px;border-bottom:1px solid #eee'>"
            f"{html.escape(_num(r.get(c), '%' if types.get(c) == 'percent' else '') if types.get(c) in ('number', 'percent', 'days') else str(r.get(c) or ''))}</td>"
            for c, _ in cols)
        body += f"<tr>{cells}</tr>"
    more = f"<p style='color:#666;font-size:12px'>…y {len(t.rows) - limit} más en el BI.</p>" if len(t.rows) > limit else ""
    return f"<table style='border-collapse:collapse;font-size:13px'><tr>{head}</tr>{body}</table>{more}"


def render(k: ModuleKpis, dashboard: str) -> tuple[str, str]:
    cards = {c.key: c for c in k.cards}
    falta = cards.get("deficit")
    subject = f"Balance de flota · faltan {_num(falta.value if falta else None)} unidades"
    tiles = "".join(
        f"<td style='padding:8px 12px;border:1px solid #ddd'><div style='font-size:12px;color:#555'>{html.escape(c.label)}</div>"
        f"<div style='font-size:20px;font-weight:600'>{_num(c.value, c.unit if c.unit == '%' else '')}</div>"
        f"<div style='font-size:11px;color:#777'>{html.escape(c.hint or '')}</div></td>"
        for c in k.cards)
    body = f"""<div style="font-family:Arial,sans-serif;color:#1d2b2a;max-width:900px">
<h2 style="margin:0 0 4px">Balance de flota</h2>
<p style="color:#555;margin:0 0 12px">{html.escape(' '.join(k.notes[:1]))}</p>
<table style="border-collapse:collapse;margin-bottom:16px"><tr>{tiles}</tr></table>
<h3>Traslados sugeridos</h3>
{_table(k, "traslados", [("familia", "Familia"), ("de", "De"), ("a", "A"), ("unidades", "Unidades"), ("motivo", "Por qué")])}
<h3>Déficit que se cubriría reparando lo que ya está en taller</h3>
{_table(k, "taller_rescate", [("familia", "Familia"), ("almacen", "Almacén"), ("faltan", "Faltan"), ("taller", "En taller"), ("dias", "Días en taller (mediana)")])}
<h3>Calidad de datos por almacén</h3>
{_table(k, "calidad_almacen", [("almacen", "Almacén"), ("unidades", "Unidades"), ("revisar", "Por revisar"), ("pct", "% por revisar"), ("pct_antes", "% hace 4 semanas")], limit=50)}
<p style="font-size:12px;color:#777;margin-top:16px">Sugerencias calculadas con el Histórico de flota; no consideran
distancias ni costos y no se capturan en Odoo. Detalle completo: <a href="{html.escape(dashboard)}">{html.escape(dashboard)}</a></p>
</div>"""
    return subject, body


async def build(odoo: OdooClient, cache: Cache, settings: Settings) -> tuple[str, str]:
    today = datetime.now(ZoneInfo(settings.ODOO_TZ)).date()
    # Mismos filtros que «Este mes» en la pantalla: comparte la caché con quien abra el módulo ese día
    filters = KpiFilters(date_from=today.replace(day=1), date_to=today, compare="previous")  # type: ignore[arg-type]
    k = await get_module_kpis(odoo, cache, settings, "flota", filters)
    if not k.available:
        raise RuntimeError(k.reason or "Balance de flota no disponible")
    base = settings.cors_origins[0].rstrip("/") if settings.cors_origins else ""
    return render(k, f"{base}/flota" if base else "/flota")


async def send(odoo: OdooClient, cache: Cache, settings: Settings) -> dict[str, Any]:
    if not enabled(settings):
        raise RuntimeError("Configura SMTP y los destinatarios del reporte de flota")
    subject, body = await build(odoo, cache, settings)
    to = recipients(settings)
    await asyncio.to_thread(_send, settings, subject, body, to)
    log.info("Reporte de flota enviado a %d destinatario(s)", len(to))
    return {"sent_to": to, "subject": subject}


async def maybe_send(odoo: OdooClient, cache: Cache, settings: Settings) -> None:
    if not enabled(settings):
        return
    now = datetime.now(ZoneInfo(settings.ODOO_TZ))
    if now.weekday() != settings.FLEET_REPORT_WEEKDAY or now.hour < settings.SUMMARY_HOUR:
        return
    week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    store = get_plan_store(settings.HISTORY_DB_PATH)
    if store.get("fleet_report:last_week") == week:
        return
    store.set("fleet_report:last_week", week)  # se marca antes: un SMTP caído no provoca reenvíos en bucle
    try:
        await send(odoo, cache, settings)
    except Exception as exc:  # noqa: BLE001
        log.error("No se pudo enviar el reporte de flota: %s", exc)
