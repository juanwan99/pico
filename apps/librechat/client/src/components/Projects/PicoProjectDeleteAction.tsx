import { Trash2 } from 'lucide-react';

type PicoProjectDeleteActionProps = {
  projectName: string;
  confirming: boolean;
  deleting: boolean;
  onRequest: () => void;
  onCancel: () => void;
  onConfirm: () => void;
};

export function PicoProjectDeleteAction({
  projectName,
  confirming,
  deleting,
  onRequest,
  onCancel,
  onConfirm,
}: PicoProjectDeleteActionProps) {
  if (confirming) {
    return (
      <div className="absolute right-2 top-2 z-10 flex items-center gap-1 rounded-lg border border-border-medium bg-white p-1 shadow-sm dark:bg-surface-secondary">
        <button
          type="button"
          onClick={onConfirm}
          disabled={deleting}
          className="rounded-md bg-red-600 px-2 py-1 text-[11px] font-medium text-white disabled:opacity-50"
        >
          确认删除
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="rounded-md px-2 py-1 text-[11px] text-text-secondary hover:bg-surface-hover"
        >
          取消
        </button>
      </div>
    );
  }
  return (
    <button
      type="button"
      onClick={onRequest}
      className="absolute right-2 top-2 z-10 inline-flex h-7 w-7 items-center justify-center rounded-md text-text-secondary opacity-0 transition-opacity hover:bg-red-50 hover:text-red-600 focus:opacity-100 group-hover/project:opacity-100"
      aria-label={`删除项目 ${projectName}`}
      title="删除项目"
    >
      <Trash2 className="h-3.5 w-3.5" />
    </button>
  );
}

export function PicoProjectDeleteError({ error }: { error: string | null }) {
  if (!error) {
    return null;
  }
  return (
    <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700">
      {error}
    </p>
  );
}

export default PicoProjectDeleteAction;
