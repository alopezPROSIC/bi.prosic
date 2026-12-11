import { type ReactNode, useEffect, useMemo, useState } from "react";
import type { ModuleKpis } from "../types/api";
import { ChartCard } from "./ChartCard";
import { DataTable } from "./DataTable";
import { KpiCard } from "./KpiCard";
import { EmptyState, Notes } from "./States";

/** Contenido adicional del módulo que va en su propio apartado (p. ej. el panel de comisiones). */
export interface ExtraSection {
  name: string;
  node: ReactNode;
  position?: "start" | "end";
}

const CHARTS = "Gráficas";
const TABLES = "Tablas";

/** Pinta tarjetas, gráficas y tablas de un ModuleKpis (se reutiliza en el asistente). Las tarjetas quedan arriba;
 * gráficas y tablas se agrupan en apartados (pestañas) para no tener que desplazarse tanto. Al imprimir se
 * muestran todos los apartados. */
export function ModuleView({ data, compact = false, extras = [] }: { data: ModuleKpis; compact?: boolean; extras?: ExtraSection[] }) {
  const sections = useMemo(() => {
    const out = new Map<string, ReactNode[]>();
    const add = (name: string, node: ReactNode) => {
      if (!out.has(name)) out.set(name, []);
      out.get(name)!.push(node);
    };
    for (const e of extras.filter((x) => x.position === "start")) add(e.name, e.node);
    const charts = data.charts;
    for (const c of charts) add(c.section ?? CHARTS, <ChartCard key={c.key} chart={c} />);
    for (const t of data.tables) add(t.section ?? TABLES, <DataTable key={t.key} table={t} />);
    for (const e of extras.filter((x) => x.position !== "start")) add(e.name, e.node);
    return [...out.entries()];
  }, [data, extras]);

  const storageKey = `bi-tab:${data.module}`;
  const [active, setActive] = useState<string>(() => sessionStorage.getItem(storageKey) ?? "");
  const current = sections.some(([n]) => n === active) ? active : sections[0]?.[0] ?? "";
  useEffect(() => {
    if (current) sessionStorage.setItem(storageKey, current);
  }, [current, storageKey]);

  if (!data.available) {
    return (
      <EmptyState title="Módulo no disponible en Odoo">
        {data.reason}
        <br />
        Revisa <code>odoo_mapping.py</code> o instala el módulo correspondiente.
      </EmptyState>
    );
  }

  const cards = data.cards.length > 0 && (
    <div className={`grid gap-3 ${compact ? "grid-cols-2 sm:grid-cols-3" : "grid-cols-2 md:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-6"}`}>
      {data.cards.map((c) => (
        <KpiCard key={c.key} kpi={c} />
      ))}
    </div>
  );

  if (compact) {
    const charts = data.charts.slice(0, 2);
    return (
      <div className="space-y-4">
        {cards}
        {charts.length > 0 && (
          <div className="grid grid-cols-1 gap-4">
            {charts.map((c) => (
              <ChartCard key={c.key} chart={c} />
            ))}
          </div>
        )}
      </div>
    );
  }

  const body = (nodes: ReactNode[], name: string) =>
    name === CHARTS || nodes.every((n) => (n as { type?: unknown })?.type === ChartCard) ? (
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">{nodes}</div>
    ) : (
      <div className="space-y-4">{nodes}</div>
    );

  return (
    <div className="space-y-4">
      {cards}
      {sections.length > 1 && (
        <div role="tablist" className="flex gap-1 overflow-x-auto border-b border-line print:hidden">
          {sections.map(([name, nodes]) => (
            <button
              key={name}
              role="tab"
              aria-selected={name === current}
              onClick={() => setActive(name)}
              className={`-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm transition-colors ${
                name === current ? "border-brand font-semibold text-ink" : "border-transparent text-ink-2 hover:text-ink"
              }`}
            >
              {name}
              <span className="ml-1.5 rounded-full bg-line/60 px-1.5 text-[11px] text-ink-2">{nodes.length}</span>
            </button>
          ))}
        </div>
      )}
      {sections.map(([name, nodes]) => (
        <div key={name} role="tabpanel" className={name === current ? "" : "hidden print:block"}>
          {sections.length > 1 && <h2 className="mb-2 hidden text-sm font-semibold print:block">{name}</h2>}
          {body(nodes, name)}
        </div>
      ))}
      <Notes notes={data.notes} />
    </div>
  );
}
