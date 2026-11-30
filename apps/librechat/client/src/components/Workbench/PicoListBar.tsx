import { useCallback, useMemo, useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { ArrowDown, ArrowUp, ArrowUpDown, ListFilter, Search, X } from 'lucide-react';
import { cn } from '~/utils';

export type PicoSortDir = 'asc' | 'desc';
export type PicoSortState = { id: string; dir: PicoSortDir } | null;
export type PicoFilterChoice = { label: string; values: string[] };
export type PicoListFilter<Row> = { label: string; value: (row: Row) => string | null | undefined };
export type PicoListSort<Row> = { id: string; label: string; value: (row: Row) => string | number | null | undefined; type?: 'text' | 'number' };

export const cyclePicoSort = (cur: PicoSortState, id: string): PicoSortState =>
  !cur || cur.id !== id ? { id, dir: 'asc' } : cur.dir === 'asc' ? { id, dir: 'desc' } : null;

const isMissing = (v: string | number | null | undefined, type?: 'text' | 'number') =>
  v === null || v === undefined || (type === 'number' ? (typeof v === 'string' && !v.trim()) || !Number.isFinite(Number(v)) : !String(v).trim());

export function comparePicoValues(a: string | number | null | undefined, b: string | number | null | undefined, dir: PicoSortDir, type: 'text' | 'number' = 'text'): number {
  const am = isMissing(a, type);
  const bm = isMissing(b, type);
  if (am || bm) return am && bm ? 0 : am ? 1 : -1;
  const delta = type === 'number' ? Number(a) - Number(b) : String(a).localeCompare(String(b), 'zh-CN', { numeric: true });
  return dir === 'asc' ? delta : -delta;
}

export function sortPicoRows<Row>(rows: Row[], sort: PicoSortState, sorts: PicoListSort<Row>[]): Row[] {
  const spec = sort && sorts.find((item) => item.id === sort.id);
  return !sort || !spec ? rows : [...rows].sort((a, b) => comparePicoValues(spec.value(a), spec.value(b), sort.dir, spec.type ?? 'text'));
}

export function buildFilterChoices<Row>(rows: Row[], filters: PicoListFilter<Row>[], selected: Record<string, string[]>): PicoFilterChoice[] {
  return filters.map(({ label, value }) => {
    const raw = rows.map(value).filter((v): v is string => typeof v === 'string' && v.length > 0);
    return { label, values: [...new Set(raw.concat(selected[label] ?? []))].sort((a, b) => a.localeCompare(b, 'zh-CN')) };
  });
}

export function usePicoFilterState() {
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState<PicoSortState>(null);
  const [selected, setSelected] = useState<Record<string, string[]>>({});
  const toggleSort = useCallback((id: string) => setSort((prev) => cyclePicoSort(prev, id)), []);
  const toggleFilter = useCallback((label: string, value: string) => {
    setSelected((prev) => {
      const list = prev[label] ?? [];
      return { ...prev, [label]: list.includes(value) ? list.filter((i) => i !== value) : [...list, value] };
    });
  }, []);
  const clearFilters = useCallback(() => { setQuery(''); setSelected({}); }, []);
  return { query, setQuery, sort, toggleSort, selected, toggleFilter, clearFilters };
}

export function usePicoListControls<Row>(rows: Row[], options: { sorts?: PicoListSort<Row>[]; filters?: PicoListFilter<Row>[]; queryText?: (row: Row) => string }) {
  const { sorts = [], filters = [], queryText } = options;
  const state = usePicoFilterState();
  const choices = useMemo(() => buildFilterChoices(rows, filters, state.selected), [rows, filters, state.selected]);
  const needle = state.query.trim().toLowerCase();
  const hasSelectedFilter = Object.values(state.selected).some((v) => v.length > 0);
  const hasActiveFilter = hasSelectedFilter || needle.length > 0;
  const visibleRows = useMemo(() => {
    const filtered = rows.filter(
      (row) =>
        (!needle || !queryText || queryText(row).toLowerCase().includes(needle)) &&
        filters.every(({ label, value }) => {
          const picked = state.selected[label];
          if (!picked?.length) return true;
          const current = value(row);
          return typeof current === 'string' && picked.includes(current);
        }),
    );
    return sortPicoRows(filtered, state.sort, sorts);
  }, [rows, needle, queryText, filters, state.selected, state.sort, sorts]);
  return { ...state, choices, visibleRows, hasActiveFilter, hasSelectedFilter };
}

export function PicoFilterEmpty({ onClear, label = '暂无符合筛选的记录', className }: { onClear: () => void; label?: string; className?: string }) {
  return (
    <div className={cn('px-2 py-4 text-center text-xs text-[color:var(--pico-ink-2)]', className)}>
      <p role="status">{label}</p>
      <button type="button" className="mt-1 underline" onClick={onClear}>清除筛选</button>
    </div>
  );
}

type BarProps = {
  sorts?: Array<{ id: string; label: string }>;
  sort: PicoSortState;
  onToggleSort?: (id: string) => void;
  choices?: PicoFilterChoice[];
  selected: Record<string, string[]>;
  onToggleFilter: (label: string, value: string) => void;
  onClearFilters: () => void;
  query?: string;
  onQueryChange?: (next: string) => void;
  searchPlaceholder?: string;
  searchLabel?: string;
  className?: string;
};

export default function PicoListBar({
  sorts = [], sort, onToggleSort, choices = [], selected, onToggleFilter, onClearFilters,
  query = '', onQueryChange, searchPlaceholder = '搜索…', searchLabel = '筛选搜索', className,
}: BarProps) {
  const visibleChoices = choices.filter((c) => c.values.length > 0);
  const chips = Object.entries(selected).flatMap(([label, vals]) => vals.map((value) => ({ label, value })));
  const hasActiveFilter = chips.length > 0 || query.trim().length > 0;
  return (
    <div className={cn('mb-1.5 flex flex-col gap-1.5', className)}>
      {onQueryChange ? (
        <div className="relative">
          <Search size={12} aria-hidden="true" className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-[color:var(--pico-ink-3)]" />
          <input type="text" value={query} onChange={(e) => onQueryChange(e.target.value)} placeholder={searchPlaceholder} aria-label={searchLabel} className="h-7 w-full rounded-md border border-[color:var(--pico-line)] bg-[color:var(--pico-surface)] pl-6 pr-6 text-xs text-[color:var(--pico-ink)] outline-none placeholder:text-[color:var(--pico-ink-3)] focus:border-[color:var(--pico-ink-2)]" />
          {query ? <button type="button" aria-label="清空搜索" onClick={() => onQueryChange('')} className="absolute right-1.5 top-1/2 -translate-y-1/2 text-[color:var(--pico-ink-3)] hover:text-[color:var(--pico-ink)]"><X size={12} aria-hidden="true" /></button> : null}
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-1 text-[11.5px]">
        {sorts.map((item) => {
          const active = sort?.id === item.id;
          const dir = active ? sort.dir : null;
          return (
            <button key={item.id} type="button" aria-pressed={active} aria-label={`${item.label}排序（${dir === 'asc' ? '升序' : dir === 'desc' ? '降序' : '默认'}）`} onClick={() => onToggleSort?.(item.id)} className={cn('inline-flex items-center gap-0.5 rounded-md border px-1.5 py-0.5 transition-colors', active ? 'border-[color:var(--pico-ink-2)] bg-[color:var(--pico-surface-2)] font-medium text-[color:var(--pico-ink)]' : 'border-[color:var(--pico-line)] text-[color:var(--pico-ink-2)] hover:bg-[color:var(--pico-surface-2)]')}>
              <span>{item.label}</span>
              {dir === 'asc' ? <ArrowUp size={11} aria-hidden="true" /> : dir === 'desc' ? <ArrowDown size={11} aria-hidden="true" /> : <ArrowUpDown size={11} aria-hidden="true" className="opacity-60" />}
            </button>
          );
        })}
        {visibleChoices.length > 0 ? (
          <Popover.Root>
            <Popover.Trigger className="inline-flex items-center gap-1 rounded-md border border-[color:var(--pico-line)] px-1.5 py-0.5 text-[color:var(--pico-ink-2)] hover:bg-[color:var(--pico-surface-2)]">
              <ListFilter size={12} aria-hidden="true" />筛选
            </Popover.Trigger>
            <Popover.Portal>
              <Popover.Content align="start" sideOffset={4} aria-label="按列筛选" className="z-50 max-h-[var(--radix-popover-content-available-height)] overflow-y-auto rounded-lg border border-border-light bg-surface-primary p-3 text-xs shadow-lg">
                {visibleChoices.map(({ label, values }) => (
                  <fieldset key={label} className="mb-2 min-w-36 last:mb-0">
                    <legend className="font-medium text-text-primary">{label}</legend>
                    {values.map((value) => (
                      <label key={value} className="flex cursor-pointer items-center gap-2 py-1 text-text-secondary">
                        <input type="checkbox" checked={selected[label]?.includes(value) ?? false} onChange={() => onToggleFilter(label, value)} />
                        <span className="truncate">{value}</span>
                      </label>
                    ))}
                  </fieldset>
                ))}
              </Popover.Content>
            </Popover.Portal>
          </Popover.Root>
        ) : null}
      </div>
      {hasActiveFilter ? (
        <div className="flex flex-wrap items-center gap-1 text-[11px]">
          {chips.map(({ label, value }) => (
            <button key={`${label}：${value}`} type="button" onClick={() => onToggleFilter(label, value)} className="max-w-full truncate rounded-full bg-[color:var(--pico-surface-2)] px-2 py-0.5 text-[color:var(--pico-ink)] hover:opacity-80">
              {label}：{value} ×
            </button>
          ))}
          <button type="button" onClick={onClearFilters} className="text-[color:var(--pico-ink-2)] underline">清除筛选</button>
        </div>
      ) : null}
    </div>
  );
}
