import { useEffect, useState } from 'react';
import { deletePicoMemory, listPicoMemory, type PicoMemoryFile } from '~/data-provider/pico/api';
import PicoListBar, {
  PicoFilterEmpty,
  usePicoListControls,
  type PicoListFilter,
  type PicoListSort,
} from '~/components/Workbench/PicoListBar';

const MEMORY_SORTS: PicoListSort<PicoMemoryFile>[] = [
  { id: 'name', label: '名称', value: (f) => f.name },
  { id: 'length', label: '长度', type: 'number', value: (f) => f.text.trim().length },
];

const MEMORY_FILTERS: PicoListFilter<PicoMemoryFile>[] = [
  { label: '状态', value: (f) => (f.text.trim() ? '有内容' : '空内容') },
];

const memoryQueryText = (f: PicoMemoryFile) => `${f.name} ${f.text}`;

export default function MemoryStrip() {
  const [files, setFiles] = useState<PicoMemoryFile[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const {
    query,
    setQuery,
    sort,
    toggleSort,
    selected,
    toggleFilter,
    clearFilters,
    choices,
    visibleRows,
  } = usePicoListControls(files, {
    sorts: MEMORY_SORTS,
    filters: MEMORY_FILTERS,
    queryText: memoryQueryText,
  });

  const refresh = () => {
    void listPicoMemory()
      .then((payload) => setFiles(payload.files || []))
      .catch(() => setFiles([]));
  };

  useEffect(() => {
    refresh();
  }, []);

  const remove = (name: string) => {
    if (busy) {
      return;
    }
    setBusy(name);
    void deletePicoMemory(name)
      .then(() => refresh())
      .catch(() => undefined)
      .finally(() => setBusy(null));
  };

  return (
    <section className="mb-3" aria-label="跨窗记忆" data-testid="pico-memory-strip">
      <p className="mb-2 text-[12px] font-medium text-[#8c8c8c]">记忆</p>
      {files.length === 0 ? (
        <p className="rounded-lg bg-[#fafafa] px-3 py-2 text-[12px] text-[#8c8c8c] dark:bg-surface-tertiary">
          暂无跨窗短记
        </p>
      ) : (
        <>
          <PicoListBar
            sorts={MEMORY_SORTS}
            sort={sort}
            onToggleSort={toggleSort}
            choices={choices}
            selected={selected}
            onToggleFilter={toggleFilter}
            onClearFilters={clearFilters}
            query={query}
            onQueryChange={setQuery}
            searchPlaceholder="搜索记忆文件或内容…"
          />
          {visibleRows.length === 0 ? (
            <PicoFilterEmpty onClear={clearFilters} />
          ) : (
            <ul className="space-y-1.5">
              {visibleRows.map((file) => (
                <li
                  key={file.name}
                  data-testid="pico-memory-item"
                  className="rounded-lg border border-black/[0.05] bg-[#fafafa] px-2.5 py-2 dark:border-border-light dark:bg-surface-tertiary"
                >
                  <div className="flex items-start justify-between gap-2">
                    <p className="truncate text-[12px] font-medium">{file.name}</p>
                    <button
                      type="button"
                      data-testid="pico-memory-delete"
                      disabled={busy === file.name}
                      onClick={() => remove(file.name)}
                      className="shrink-0 text-[11px] text-[#8c8c8c] hover:text-[#c0392b] disabled:opacity-50"
                    >
                      删除
                    </button>
                  </div>
                  <p className="mt-0.5 line-clamp-3 whitespace-pre-wrap text-[11px] text-[#8c8c8c]">
                    {file.text.trim() || '（空）'}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
