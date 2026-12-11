import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { useAuth } from "../hooks/useAuth";
import { useFilters } from "../hooks/useFilters";
import { canSee } from "../lib/permissions";
import type { Column, ModuleName, PinnedTable } from "../types/api";
import { DataTable } from "./DataTable";

/** Tablas propias (Datos de Odoo) fijadas en el módulo; se ejecutan con el periodo del filtro del módulo. */
export function usePinnedTables(module: ModuleName) {
  const { user } = useAuth();
  const { filters } = useFilters();
  return useQuery({
    queryKey: ["pinned", module, filters.date_from, filters.date_to],
    queryFn: () => api.datos.pinned(module, filters),
    enabled: canSee(user, "datos"),
    staleTime: 5 * 60_000,
  });
}

function toTable(t: PinnedTable) {
  const columns: Column[] = (t.columnas ?? []).map((c) => ({
    key: c.key,
    label: c.label,
    type: c.type === "datetime" ? "text" : c.type,
    entity: null,
    heat: c.key === "pct",
  }));
  const totals = t.totales ?? {};
  const footer = Object.keys(totals).length
    ? [{ ...totals, [columns[0]?.key ?? "_"]: "Total" } as Record<string, string | number | null>]
    : [];
  const title = `${t.nombre}${t.periodo ? ` · ${t.periodo.desde} a ${t.periodo.hasta}` : ""}${t.truncado ? " (recortada)" : ""}`;
  return { key: `mi-${t.id}`, title, columns, rows: t.filas ?? [], footer };
}

export function PinnedTables({ tables }: { tables: PinnedTable[] }) {
  return (
    <div className="space-y-4">
      {tables.map((t) =>
        t.error ? (
          <section key={t.id} className="card p-4 text-sm">
            <h3 className="font-semibold">{t.nombre}</h3>
            <p className="mt-1 text-warn">{t.error}</p>
          </section>
        ) : (
          <DataTable key={t.id} table={toTable(t)} />
        ),
      )}
      <p className="text-xs text-muted">
        Tablas armadas en <Link to="/datos" className="text-brand hover:underline">Datos de Odoo</Link> con «Mostrar en el módulo».
        Siguen el periodo del filtro de arriba.
      </p>
    </div>
  );
}
