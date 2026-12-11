"""Modelos tipados de respuesta de KPIs (contrato con el frontend y con la IA)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Unit = Literal["MXN", "%", "count", "days"]
Entity = Literal["cliente", "proveedor", "vendedor"]
CompareMode = Literal["previous", "year", "none"]
ModuleName = Literal["ventas", "comisiones", "rentas", "historico", "flota", "mantenimiento", "compras", "pronostico"]


MAX_YEARS = 3  # módulos que consultan Odoo en vivo
MAX_YEARS_LOCAL = 15  # módulos calculados con tablas propias (histórico de flota)
LOCAL_MODULES = {"historico", "flota"}


class KpiFilters(BaseModel):
    date_from: date
    date_to: date
    company_id: int | None = None
    warehouse_id: int | None = None
    branch_id: int | None = None
    compare: CompareMode = "previous"
    # Importes con o sin IVA (Ventas y facturación). Cobranza y cartera son dinero real: siempre con IVA;
    # comisiones siempre sin IVA (así se pagan).
    iva: Literal["sin", "con"] = "sin"
    # Alcance del usuario (lo fija el backend, ver auth.User.scope_filters):
    # varios almacenes/sucursales permitidos cuando no se elige uno, y modo estricto: una sección que no puede
    # filtrarse por ese alcance se oculta en lugar de mostrar datos de toda la empresa.
    allowed_warehouse_ids: list[int] | None = None
    allowed_branch_ids: list[int] | None = None
    strict_scope: bool = False
    local: bool = False  # módulo que no consulta Odoo (rango más amplio); se guarda en caché con los filtros

    @model_validator(mode="after")
    def _check(self) -> "KpiFilters":
        if self.date_to < self.date_from:
            raise ValueError("date_to debe ser mayor o igual a date_from")
        # El histórico de flota se lee de la base local, sin consultar Odoo: admite todo el histórico.
        if (self.date_to - self.date_from).days > 366 * (MAX_YEARS_LOCAL if self.local else MAX_YEARS):
            raise ValueError(f"El rango máximo es de {MAX_YEARS_LOCAL if self.local else MAX_YEARS} años")
        return self

    def previous(self) -> "KpiFilters | None":
        if self.compare == "none":
            return None
        if self.compare == "year":
            try:
                f, t = self.date_from.replace(year=self.date_from.year - 1), self.date_to.replace(year=self.date_to.year - 1)
            except ValueError:  # 29 de febrero
                f, t = self.date_from - timedelta(days=365), self.date_to - timedelta(days=365)
        elif self.date_from.day == 1:
            # Periodos que inician en día 1 (mes, trimestre, «este mes»): se comparan contra los mismos meses
            # calendario anteriores (octubre → septiembre completo; 1–18 nov → 1–18 oct), no contra N días atrás.
            n = (self.date_to.year - self.date_from.year) * 12 + self.date_to.month - self.date_from.month + 1
            y, m = divmod(self.date_from.year * 12 + self.date_from.month - 1 - n, 12)
            f = date(y, m + 1, 1)
            t = self.date_from - timedelta(days=1)
            if (self.date_to + timedelta(days=1)).day != 1:  # mes en curso: mismos días del periodo anterior
                t = min(t, f + (self.date_to - self.date_from))
        else:
            span = (self.date_to - self.date_from).days + 1
            t = self.date_from - timedelta(days=1)
            f = t - timedelta(days=span - 1)
        return self.model_copy(update={"date_from": f, "date_to": t, "compare": "none"})


class Period(BaseModel):
    date_from: date
    date_to: date


class KpiCard(BaseModel):
    key: str
    label: str
    value: float | None
    previous: float | None = None
    delta_pct: float | None = None
    unit: Unit = "MXN"
    higher_is_better: bool = True
    hint: str | None = None


class ChartSeries(BaseModel):
    key: str
    label: str


class Chart(BaseModel):
    key: str
    title: str
    type: Literal["line", "bar", "hbar", "donut", "stacked_bar"]
    unit: Unit = "MXN"
    x_key: str = "label"
    series: list[ChartSeries]
    data: list[dict[str, Any]]
    # Si las etiquetas del eje X son nombres de terceros (para anonimizar).
    entity: Entity | None = None
    # Drill-down: al hacer clic en una barra se aplica este filtro global con el "_id" de la fila.
    drill: Literal["warehouse_id", "branch_id", "vendedor"] | None = None
    # Eje X con orden propio (meses, días, rangos de antigüedad): no se reordena. Si es False, la pantalla
    # muestra las categorías siempre de menor a mayor.
    ordered: bool = False
    # Apartado (pestaña) donde se muestra; None = «Gráficas».
    section: str | None = None


class Column(BaseModel):
    key: str
    label: str
    type: Literal["text", "money", "number", "date", "percent", "days"] = "text"
    entity: Entity | None = None
    # Fondo con intensidad proporcional al valor (p. ej. % de participación).
    heat: bool = False


class Table(BaseModel):
    key: str
    title: str
    columns: list[Column]
    rows: list[dict[str, Any]]
    # False => es detalle línea por línea y NO se envía a la IA.
    ai_include: bool = True
    # Si se define, cada fila con "_id" enlaza al registro en Odoo (modelo indicado).
    odoo_model: str | None = None
    # Apartado (pestaña) donde se muestra; None = «Tablas».
    section: str | None = None
    # Renglones de totales fijos al pie (no se ordenan con la tabla).
    footer: list[dict[str, Any]] = Field(default_factory=list)


class ModuleKpis(BaseModel):
    module: ModuleName
    available: bool = True
    reason: str | None = None
    filters: KpiFilters
    period: Period
    previous_period: Period | None = None
    cards: list[KpiCard] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_at: datetime
