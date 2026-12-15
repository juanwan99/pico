import React, { useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import PicoProjectDeleteAction, {
  PicoProjectDeleteError,
} from '../PicoProjectDeleteAction';

type DeleteCall = {
  id: string;
  onSuccess?: () => void;
  onError?: (error: unknown) => void;
};

function Harness({ mutate }: { mutate: (id: string, options: DeleteCall) => void }) {
  const [confirmingId, setConfirmingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <article>
        <span>项目甲</span>
        <PicoProjectDeleteAction
          projectName="项目甲"
          confirming={confirmingId === 'p1'}
          deleting={false}
          onRequest={() => {
            setError(null);
            setConfirmingId('p1');
          }}
          onCancel={() => setConfirmingId(null)}
          onConfirm={() => {
            setError(null);
            mutate('p1', {
              onSuccess: () => setConfirmingId(null),
              onError: (err) =>
                setError(err instanceof Error ? err.message : '删除项目失败，请重试'),
            });
          }}
        />
      </article>
      <PicoProjectDeleteError error={error} />
    </>
  );
}

describe('PicoProjectDeleteAction', () => {
  it('asks for confirmation before deleting and cancel restores the trash button', () => {
    const mutate = jest.fn();
    render(<Harness mutate={mutate} />);
    fireEvent.click(screen.getByRole('button', { name: '删除项目 项目甲' }));
    expect(mutate).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '确认删除' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(screen.getByRole('button', { name: '删除项目 项目甲' })).toBeInTheDocument();
    expect(mutate).not.toHaveBeenCalled();
  });

  it('shows delete error and keeps the card when the request fails', () => {
    const mutate = jest.fn((_id: string, options: DeleteCall) => {
      options.onError?.(new Error('删除项目失败，请重试'));
    });
    render(<Harness mutate={mutate} />);
    fireEvent.click(screen.getByRole('button', { name: '删除项目 项目甲' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    expect(mutate).toHaveBeenCalledWith('p1', expect.objectContaining({ onError: expect.any(Function) }));
    expect(screen.getByRole('alert')).toHaveTextContent('删除项目失败，请重试');
    expect(screen.getByText('项目甲')).toBeInTheDocument();
  });
});
