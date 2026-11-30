import { useLocation } from "react-router-dom";
import { useFilters } from "../hooks/useFilters";
import { useFilterOptions } from "../hooks/useKpis";
import { PRESETS, type PresetKey } from "../lib/dates";
import type { CompareMode } from "../types/api";

const toId = (v: string) => (v ? Number(v) : null);

export function FilterBar() {
  const { state, setPreset, setRange, update } = useFilters();
  const { data: opts } = useFilterOptions();
  // «Todo el histórico» solo se ofrece en el Histórico de flota (los demás módulos consultan Odoo en vivo).
  const { pathname } = useLocation();
  const isHist = pathname.startsWith("/historico");
  const noWarehouse = pathname.startsWith("/comisiones") || pathname.startsWith("/vendedores"); // por sucursal / por vendedor
  const warehouses = (opts?.warehouses ?? []).filter((w) => !state.companyId || !w.company_id || w.company_id === state.companyId);
  // Usuario limitado a un almacén/sucursal: el backend lo fuerza; aquí solo se muestra bloqueado.
  const lockedWh = opts?.scope?.warehouse_id ?? null;
  const lockedBr = opts?.scope?.branch_id ?? null;

  // Fichas de lo que se aparta de lo normal (como la barra de selecciones de Qlik): cada una se quita con ×.
  const defPreset: PresetKey = isHist ? "all" : "this_month";
  const fmt = (d: string) => d.split("-").reverse().join("/");
  const chips: { key: string; label: string; clear: () => void }[] = [];
  if (state.preset !== defPreset)
    chips.push({
      key: "periodo",
      label: state.preset === "custom" ? `${fmt(state.dateFrom)} – ${fmt(state.dateTo)}` : PRESETS.find((p) => p.key === state.preset)?.label ?? "",
      clear: () => setPreset(defPreset),
    });
  const company = (opts?.companies.length ?? 0) > 1 ? opts?.companies.find((c) => c.id === state.companyId) : undefined;
  if (company) chips.push({ key: "cia", label: company.name, clear: () => update({ companyId: null, warehouseId: null }) });
  const branch = lockedBr === null ? opts?.branches.find((b) => b.id === state.branchId) : undefined;
  if (branch) chips.push({ key: "suc", label: branch.name, clear: () => update({ branchId: null }) });
  const wh = lockedWh === null && !noWarehouse ? opts?.warehouses.find((w) => w.id === state.warehouseId) : undefined;
  if (wh) chips.push({ key: "alm", label: wh.name, clear: () => update({ warehouseId: null }) });
  if (state.iva === "con") chips.push({ key: "iva", label: "Con IVA", clear: () => update({ iva: "sin" }) });
  if (state.compare !== "previous")
    chips.push({ key: "cmp", label: state.compare === "year" ? "Contra año anterior" : "Sin comparación", clear: () => update({ compare: "previous" }) });
  const clearAll = () => {
    update({ companyId: null, warehouseId: null, branchId: null, iva: "sin", compare: "previous" });
    setPreset(defPreset);
  };

  return (
    <div className="space-y-2">
    <div className="flex flex-wrap items-end gap-2 text-sm" role="group" aria-label="Filtros globales">
      <label className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2">Periodo</span>
        <select className="input" value={state.preset} onChange={(e) => setPreset(e.target.value as PresetKey)}>
          {PRESETS.filter((p) => isHist || p.key !== "all").map((p) => (
            <option key={p.key} value={p.key}>
              {p.label}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2">Desde</span>
        <input type="date" className="input" value={state.dateFrom} max={state.dateTo} onChange={(e) => e.target.value && setRange(e.target.value, state.dateTo)} />
      </label>
      <label className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2">Hasta</span>
        <input type="date" className="input" value={state.dateTo} min={state.dateFrom} onChange={(e) => e.target.value && setRange(state.dateFrom, e.target.value)} />
      </label>
      {(opts?.companies.length ?? 0) > 1 && (
        <label className="flex flex-col gap-0.5">
          <span className="text-xs text-ink-2">Compañía</span>
          <select className="input max-w-[12rem]" value={state.companyId ?? ""} onChange={(e) => update({ companyId: toId(e.target.value), warehouseId: null })}>
            <option value="">Todas</option>
            {opts!.companies.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {(opts?.branches.length ?? 0) > 0 && (
        <label className="flex flex-col gap-0.5">
          <span className="text-xs text-ink-2">Sucursal</span>
          <select
            className="input max-w-[12rem]"
            value={lockedBr ?? state.branchId ?? ""}
            disabled={lockedBr !== null}
            title={lockedBr !== null ? "Tu usuario está limitado a esta sucursal" : undefined}
            onChange={(e) => update({ branchId: toId(e.target.value) })}
          >
            {lockedBr === null && <option value="">{opts?.scope?.branch_ids?.length ? "Todas las mías" : "Todas"}</option>}
            {opts!.branches.map((b) => (
              <option key={b.id} value={b.id}>
                {b.name}
              </option>
            ))}
          </select>
        </label>
      )}
      <label className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2">Almacén</span>
        <select
          className="input max-w-[12rem]"
          value={noWarehouse ? "" : lockedWh ?? state.warehouseId ?? ""}
          disabled={lockedWh !== null || noWarehouse}
          title={noWarehouse ? "Las comisiones se calculan por sucursal: usa el filtro de Sucursal" : lockedWh !== null ? "Tu usuario está limitado a este almacén" : undefined}
          onChange={(e) => update({ warehouseId: toId(e.target.value) })}
        >
          {noWarehouse && <option value="">No aplica (por sucursal)</option>}
          {lockedWh === null && !noWarehouse && <option value="">{opts?.scope?.warehouse_ids?.length ? "Todos los míos" : "Todos"}</option>}
          {warehouses.map((w) => (
            <option key={w.id} value={w.id}>
              {w.name}
            </option>
          ))}
        </select>
      </label>
      <div className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2" id="iva-label">Importes</span>
        <div className="inline-flex rounded-lg border border-line bg-surface p-0.5" role="group" aria-labelledby="iva-label">
          {(["sin", "con"] as const).map((v) => (
            <button
              key={v}
              type="button"
              aria-pressed={state.iva === v}
              onClick={() => update({ iva: v })}
              title={v === "con" ? "Ventas y facturación con IVA. Cobrado y cartera siempre son con IVA; comisiones, sin IVA." : "Importes sin IVA (después de descuentos)"}
              className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${state.iva === v ? "bg-accent text-accent-ink" : "text-ink-2 hover:text-ink"}`}
            >
              {v === "sin" ? "Sin IVA" : "Con IVA"}
            </button>
          ))}
        </div>
      </div>
      <label className="flex flex-col gap-0.5">
        <span className="text-xs text-ink-2">Comparar con</span>
        <select className="input" value={state.compare} onChange={(e) => update({ compare: e.target.value as CompareMode })}>
          <option value="previous">Periodo anterior</option>
          <option value="year">Mismo periodo año anterior</option>
          <option value="none">Sin comparación</option>
        </select>
      </label>
    </div>
    {chips.length > 0 && (
      <div className="flex flex-wrap items-center gap-1.5 text-xs" aria-label="Filtros activos">
        <span className="text-ink-2">Filtrando:</span>
        {chips.map((c) => (
          <span key={c.key} className="inline-flex items-center gap-1 rounded-full border border-accent/40 bg-accent/10 py-0.5 pl-2.5 pr-1 font-medium text-ink">
            {c.label}
            <button type="button" onClick={c.clear} className="rounded-full px-1 text-ink-2 hover:bg-accent/20 hover:text-ink" aria-label={`Quitar filtro ${c.label}`} title="Quitar">
              ×
            </button>
          </span>
        ))}
        {chips.length > 1 && (
          <button type="button" onClick={clearAll} className="ml-1 text-ink-2 underline-offset-2 hover:text-ink hover:underline">
            Limpiar todo
          </button>
        )}
      </div>
    )}
    </div>
  );
}
