/**
 * Left/school directory: venue folder tree. Fields first; documents lazy on expand.
 * Avoids N× materials?field_id= fan-out that stalled the sidebar 2–3s+.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  PicoHttpError,
  listEduFields,
  searchEduSchoolMaterials,
  type EduSchoolField,
  type EduSchoolMaterial,
} from '~/data-provider/pico/api';
import { PicoIcon } from '~/components/ui/pico-icons';
import { groupSchoolTree } from '~/utils/picoSchoolTree';
import { cn } from '~/utils';
import PicoListBar, {
  PicoFilterEmpty,
  buildFilterChoices,
  comparePicoValues,
  usePicoFilterState,
  type PicoListFilter,
} from './PicoListBar';

const isForbidden = (err: unknown) =>
  (err instanceof PicoHttpError && err.status === 403) ||
  /\b403\b/.test(err instanceof Error ? err.message : String(err));
const SORTS = [{ id: 'name', label: '名称' }];
const fieldOwnerLabel = (f: EduSchoolField) => (f.followed === true ? '关注的部门' : '我的部门');
const fieldTypeLabel = (f: EduSchoolField) =>
  f.type === 'semi_permanent' ? '长期部门' : f.type === 'personal' ? '我的资料' : f.type === 'temporary' ? '临时小组' : '其他';
const docKindLabel = (i: EduSchoolMaterial) =>
  i.kind === 'material' ? '材料' : i.kind === 'table' ? '数据表' : i.kind === 'page' ? '页面' : '其他';
const FIELD_FILTERS: PicoListFilter<EduSchoolField>[] = [
  { label: '归属', value: fieldOwnerLabel },
  { label: '部门类型', value: fieldTypeLabel },
];
const DOC_FILTERS: PicoListFilter<EduSchoolMaterial>[] = [{ label: '文档类型', value: docKindLabel }];

export default function SchoolFilesDirectory({ className }: { className?: string }) {
  const [fields, setFields] = useState<EduSchoolField[]>([]);
  const [itemsByField, setItemsByField] = useState<Record<string, EduSchoolMaterial[]>>({});
  const [loadedFields, setLoadedFields] = useState<Record<string, boolean>>({});
  const [loadingFields, setLoadingFields] = useState<Record<string, boolean>>({});
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchHits, setSearchHits] = useState<EduSchoolMaterial[]>([]);
  const [searching, setSearching] = useState(false);
  const inflight = useRef<Record<string, Promise<void>>>({});
  const searchSeq = useRef(0);
  const { query, setQuery, sort, toggleSort, selected, toggleFilter, clearFilters: resetBar } = usePicoFilterState();
  const clearFilters = useCallback(() => {
    resetBar();
    setSearchHits([]);
  }, [resetBar]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setBusy(true);
      setError(null);
      try {
        const row = await listEduFields();
        if (cancelled) return;
        setFields(Array.isArray(row.fields) ? row.fields : []);
        if (row.configured === false) {
          setError('学校材料口还没接通');
        }
      } catch (err) {
        if (cancelled) return;
        setError(isForbidden(err) ? '无权看这份材料' : '学校文件现在列不出');
      } finally {
        if (!cancelled) setBusy(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const trimmedQuery = query.trim();
  useEffect(() => {
    const seq = ++searchSeq.current;
    if (!trimmedQuery) { setSearchHits([]); setSearching(false); return; }
    setSearching(true);
    setError(null);
    const timer = window.setTimeout(() => {
      void searchEduSchoolMaterials(trimmedQuery, '')
        .then((row) => {
          if (seq !== searchSeq.current) return;
          setSearchHits(Array.isArray(row.items) ? row.items : []);
          if (row.configured === false) setError('学校材料口还没接通');
        })
        .catch((err) => {
          if (seq !== searchSeq.current) return;
          setSearchHits([]);
          setError(isForbidden(err) ? '无权看这份材料' : '学校文档搜索失败');
        })
        .finally(() => { if (seq === searchSeq.current) setSearching(false); });
    }, 120);
    return () => window.clearTimeout(timer);
  }, [trimmedQuery]);

  useEffect(() => {
    setExpanded((prev) => Object.fromEntries(Object.entries(prev).filter(([, v]) => v)));
  }, [trimmedQuery, selected]);

  const ensureFieldLoaded = useCallback(async (fieldId: string) => {
    if (!fieldId || fieldId === 'other' || loadedFields[fieldId]) return;
    if (inflight.current[fieldId]) { await inflight.current[fieldId]; return; }
    setLoadingFields((prev) => ({ ...prev, [fieldId]: true }));
    const task = (async () => {
      try {
        const row = await searchEduSchoolMaterials('', fieldId);
        const list = (Array.isArray(row.items) ? row.items : []).map((i) => ({ ...i, fieldId: i.fieldId || fieldId }));
        setItemsByField((prev) => ({ ...prev, [fieldId]: list }));
        setLoadedFields((prev) => ({ ...prev, [fieldId]: true }));
        if (row.configured === false) setError('学校材料口还没接通');
      } catch (err) {
        setExpanded((prev) => ({ ...prev, [fieldId]: false }));
        setError(isForbidden(err) ? '无权看这份材料' : '学校文档现在列不出');
      } finally {
        setLoadingFields((prev) => ({ ...prev, [fieldId]: false }));
        delete inflight.current[fieldId];
      }
    })();
    inflight.current[fieldId] = task;
    await task;
  }, [loadedFields]);

  const toggleField = useCallback(
    (fieldId: string, currentOpen: boolean) => {
      const nextOpen = !currentOpen;
      setExpanded((prev) => ({ ...prev, [fieldId]: nextOpen }));
      if (nextOpen) void ensureFieldLoaded(fieldId);
    },
    [ensureFieldLoaded],
  );

  const items = useMemo(() => {
    const byId = new Map<string, EduSchoolMaterial>();
    for (const item of Object.values(itemsByField).flat()) if (item.id) byId.set(item.id, item);
    for (const item of searchHits) if (item.id) byId.set(item.id, item);
    return [...byId.values()];
  }, [itemsByField, searchHits]);
  const groups = useMemo(() => groupSchoolTree(fields, items), [fields, items]);
  const choices = useMemo(
    () => [...buildFilterChoices(fields, FIELD_FILTERS, selected), ...buildFilterChoices(items, DOC_FILTERS, selected)],
    [fields, items, selected],
  );

  const needle = trimmedQuery.toLowerCase();
  const pickedOwners = selected['归属'] ?? [];
  const pickedTypes = selected['部门类型'] ?? [];
  const pickedDocs = selected['文档类型'] ?? [];
  const hasActiveFilter = needle.length > 0 || pickedOwners.length > 0 || pickedTypes.length > 0 || pickedDocs.length > 0;

  const visibleGroups = useMemo(() => {
    const next = groups.flatMap((group) => {
      const fieldKey = group.field.id || 'other';
      if (pickedOwners.length && !pickedOwners.includes(fieldOwnerLabel(group.field))) return [];
      if (pickedTypes.length && !pickedTypes.includes(fieldTypeLabel(group.field))) return [];
      const fieldNameMatches = !needle || (group.field.name || group.field.id || '').toLowerCase().includes(needle);
      const isLoaded = !!loadedFields[fieldKey] || fieldKey === 'other';
      const hitIds = new Set(searchHits.filter((i) => (i.fieldId || 'other') === fieldKey).map((i) => i.id));
      const docMatch = (item: EduSchoolMaterial) =>
        hitIds.has(item.id) || (item.title || item.id || '').toLowerCase().includes(needle) || docKindLabel(item).toLowerCase().includes(needle);
      const filteredItems = group.items.filter(
        (item) => (!pickedDocs.length || pickedDocs.includes(docKindLabel(item))) && (!needle || fieldNameMatches || docMatch(item)),
      );
      if (needle && !fieldNameMatches && filteredItems.length === 0) return [];
      if (pickedDocs.length && (isLoaded || hitIds.size > 0) && filteredItems.length === 0) return [];
      const sortedItems = sort
        ? [...filteredItems].sort((a, b) => comparePicoValues(a.title || a.id, b.title || b.id, sort.dir, 'text'))
        : filteredItems;
      return [{ ...group, items: sortedItems, autoOpen: needle.length > 0 && filteredItems.some(docMatch) }];
    });
    return sort
      ? [...next].sort((a, b) => comparePicoValues(a.field.name || a.field.id, b.field.name || b.field.id, sort.dir, 'text'))
      : next;
  }, [groups, pickedOwners, pickedTypes, pickedDocs, needle, loadedFields, searchHits, sort]);

  return (
    <div className={cn('flex min-h-0 flex-1 flex-col px-2.5 py-2', className)} data-testid="school-files-directory">
      <p className="pico-type-sidebar pico-type-medium mb-1.5 text-[color:var(--pico-ink)]">学校材料</p>
      <PicoListBar sorts={SORTS} sort={sort} onToggleSort={toggleSort} choices={choices} selected={selected} onToggleFilter={toggleFilter} onClearFilters={clearFilters} query={query} onQueryChange={setQuery} searchPlaceholder="筛部门或文档…" searchLabel="筛选学校材料" />
      <div className="min-h-0 flex-1 overflow-y-auto">
        {error ? (
          <p className="pico-type-sidebar text-[#b42318]" role="status">
            {error}
          </p>
        ) : null}
        {busy && groups.length === 0 ? (
          <p className="pico-type-aux text-[color:var(--pico-ink-3)]">正在列出有权的部门…</p>
        ) : null}
        {searching ? <p className="pico-type-aux py-0.5 text-[color:var(--pico-ink-3)]">正在搜索文档…</p> : null}
        {visibleGroups.map((group) => {
          const fieldKey = group.field.id || 'other';
          const isOpen = expanded[fieldKey] !== undefined ? !!expanded[fieldKey] : group.autoOpen;
          const isLoading = !!loadingFields[fieldKey];
          const hasLoaded = !!loadedFields[fieldKey] || fieldKey === 'other' || group.autoOpen;
          return (
            <section key={fieldKey} className="py-0.5" data-testid={`school-dir-folder-${fieldKey}`}>
              <button
                type="button"
                className="pico-type-sidebar flex w-full items-center gap-1 py-0.5 text-left text-[color:var(--pico-ink)]"
                aria-expanded={isOpen}
                data-testid={`school-dir-folder-toggle-${fieldKey}`}
                onClick={() => toggleField(fieldKey, isOpen)}
              >
                <span className="w-4 shrink-0 text-[color:var(--pico-ink-2)]">{isOpen ? '▾' : '▸'}</span>
                <PicoIcon
                  name={isOpen ? 'folder-open' : 'folder'}
                  size="sm"
                  className="shrink-0 text-[color:var(--pico-ink-2)]"
                />
                <span className="min-w-0 truncate">{group.field.name || group.field.id}</span>
              </button>
              {isOpen ? (
                isLoading || !hasLoaded ? (
                  <p className="pico-type-aux py-0.5 pl-5 text-[color:var(--pico-ink-3)]">正在列出文档…</p>
                ) : group.items.length === 0 ? (
                  <p className="pico-type-aux py-0.5 pl-5 text-[color:var(--pico-ink-3)]">这里没有文档</p>
                ) : (
                  <ul className="pl-5">
                    {group.items.map((row) =>
                      row.id ? (
                        <li
                          key={row.id}
                          className="pico-type-sidebar flex items-center gap-1 py-0.5 text-[color:var(--pico-ink)]"
                        >
                          <PicoIcon name="file" size="sm" className="shrink-0 text-[color:var(--pico-ink-2)]" />
                          <span className="min-w-0 truncate">{row.title || row.id}</span>
                        </li>
                      ) : null,
                    )}
                  </ul>
                )
              ) : null}
            </section>
          );
        })}
        {!busy && !searching && hasActiveFilter && groups.length > 0 && visibleGroups.length === 0 ? (
          <PicoFilterEmpty onClear={clearFilters} />
        ) : null}
        {!busy && groups.length === 0 && !error ? (
          <p className="pico-type-sidebar text-[color:var(--pico-ink-2)]">还没有有权的部门</p>
        ) : null}
      </div>
    </div>
  );
}
