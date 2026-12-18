import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import Landing from '../Landing';

jest.mock(
  'librechat-data-provider',
  () => ({
    apiBaseUrl: () => '',
    EModelEndpoint: { azureOpenAI: 'azureOpenAI', openAI: 'openAI' },
  }),
  { virtual: true },
);

jest.mock('~/utils', () => ({
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

const mockSubmitMessage = jest.fn();

jest.mock('~/hooks/Messages/useSubmitMessage', () => ({
  __esModule: true,
  default: () => ({ submitMessage: mockSubmitMessage }),
}));

const mockHandleFiles = jest.fn();

jest.mock('~/hooks', () => ({
  useAuthContext: () => ({ user: { name: '老师' } }),
  useFileHandlingNoChatContext: () => ({
    handleFileChange: jest.fn(),
    handleFiles: mockHandleFiles,
  }),
}));

jest.mock('~/components/Chat/Input/Files/FileFormChat', () => ({
  __esModule: true,
  default: () => <div data-testid="file-form-chat" />,
}));

jest.mock('~/components/Chat/SchoolMaterialsBar', () => ({
  __esModule: true,
  default: () => null,
}));

jest.mock('~/components/Chat/ArchiveFolderBar', () => ({
  __esModule: true,
  default: () => null,
}));

jest.mock('~/Providers', () => ({
  useOptionalChatFormContext: () => ({
    setValue: jest.fn(),
  }),
  useOptionalChatContext: () => ({
    setConversation: jest.fn(),
  }),
}));

jest.mock('~/components/Chat/Input/WorkspaceSelector', () => ({
  __esModule: true,
  default: () => <div data-testid="workspace-selector">工作空间</div>,
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: () => <span data-testid="pico-icon" />,
}));

jest.mock('~/utils/picoModelPref', () => ({
  consumePendingModel: () => null,
  getPicoModelMode: () => 'pico-fast',
  getPicoPlanOn: () => true,
  labelForPicoModel: (id: string) => id,
  normalizePicoModelMode: (id: string) => id,
  PICO_DUAL_MODELS: [{ id: 'pico-fast', label: '快速' }],
  patchConversationModel: (prev: { model?: string } | null, id: string) =>
    prev ? { ...prev, model: id } : prev,
  patchConversationPlan: (prev: { pico_plan?: boolean } | null, on: boolean) =>
    prev ? { ...prev, pico_plan: on } : prev,
  setPicoModelMode: jest.fn(),
  setPicoPlanOn: jest.fn(),
}));

jest.mock('~/hooks/Pico/usePointsMeter', () => ({
  usePointsMeter: jest.fn(),
}));

const { usePointsMeter } = jest.requireMock('~/hooks/Pico/usePointsMeter') as {
  usePointsMeter: jest.Mock;
};

describe('Landing composer chrome', () => {
  beforeEach(() => {
    sessionStorage.removeItem('pico:composerMaterials');
    mockHandleFiles.mockReset();
    mockSubmitMessage.mockReset();
    usePointsMeter.mockReturnValue({ turnForMessage: () => null });
  });

  it('U1: idle composer is one input + plus, no 调用技能与指令 second layer', () => {
    render(<Landing centerFormOnLanding />);
    const input = screen.getByTestId('text-input');
    expect(input).toHaveAttribute('placeholder', '发消息');
    expect(screen.getByTestId('composer-plus')).toBeInTheDocument();
    expect(screen.queryByText(/调用技能与指令/)).not.toBeInTheDocument();
    expect(screen.queryByText('默认权限')).not.toBeInTheDocument();
    expect(screen.queryByText('工作空间')).not.toBeInTheDocument();
    expect(screen.queryByText('日常办公')).not.toBeInTheDocument();
    expect(screen.queryByTestId('composer-plus-menu')).not.toBeInTheDocument();
  });

  it('C1: plus, input, and send sit in the composer; tools on the toolbar', () => {
    render(<Landing centerFormOnLanding />);
    const row = screen.getByTestId('composer-one-row');
    const toolbar = screen.getByTestId('composer-toolbar');
    expect(row).toContainElement(screen.getByTestId('composer-plus'));
    expect(row).toContainElement(screen.getByTestId('text-input'));
    expect(row).toContainElement(screen.getByTestId('send-button'));
    expect(row).toContainElement(screen.getByTestId('composer-mode-switch'));
    expect(row).toContainElement(screen.getByTestId('composer-plan-toggle'));
    expect(toolbar).toContainElement(screen.getByTestId('composer-plus'));
    expect(toolbar).toContainElement(screen.getByTestId('send-button'));
    expect(toolbar).not.toContainElement(screen.getByTestId('text-input'));
    expect(screen.getByTestId('composer-plus').textContent?.trim()).not.toBe('+');
  });

  it('材料 stays closed until the chip is pressed', () => {
    render(<Landing centerFormOnLanding />);
    expect(screen.queryByTestId('composer-materials-panel')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('composer-materials-toggle'));
    const panel = screen.getByTestId('composer-materials-panel');
    expect(panel).toBeInTheDocument();
    expect(panel.className).toMatch(/max-sm:absolute/);
    expect(panel.className).toMatch(/max-sm:max-h-\[32vh\]/);
  });

  it('greeting is product copy, not the account name', () => {
    render(<Landing centerFormOnLanding />);
    expect(screen.getByRole('heading', { name: 'Pico，我帮你' })).toBeInTheDocument();
    expect(screen.getByText('直接说就行')).toBeInTheDocument();
    expect(screen.queryByText(/老师，直接说就行/)).not.toBeInTheDocument();
  });

  it('plus opens the file picker; 快速/深度 sit as a switch', () => {
    render(<Landing centerFormOnLanding />);
    expect(screen.queryByTestId('composer-plus-menu')).not.toBeInTheDocument();
    expect(screen.getByTestId('composer-plus-mode-pico-fast')).toHaveTextContent('快速');
    expect(screen.getByTestId('composer-plus-mode-pico-deep')).toHaveTextContent('深度');
    expect(screen.getByTestId('composer-plan-toggle')).toHaveTextContent('先计划');
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'false');
    const input = screen.getByTestId('composer-plus-file-input') as HTMLInputElement;
    const click = jest.spyOn(input, 'click');
    fireEvent.click(screen.getByTestId('composer-plus'));
    expect(click).toHaveBeenCalled();
    expect(screen.queryByTestId('composer-plus-menu')).not.toBeInTheDocument();
    expect(screen.queryByText('默认权限')).not.toBeInTheDocument();
    expect(screen.queryByText(/工作空间/)).not.toBeInTheDocument();
  });

  it('T3: leftover pico:planOn storage does not press 先计划 on a new home', () => {
    render(<Landing centerFormOnLanding />);
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'false');
  });

  it('先计划 is a pressable toggle next to 快速/深度', () => {
    render(<Landing centerFormOnLanding />);
    const toggle = screen.getByTestId('composer-plan-toggle');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
  });

  it('plus file input stays in the composer', () => {
    render(<Landing centerFormOnLanding />);
    expect(screen.getByTestId('composer-plus-file-input')).toBeInTheDocument();
    expect(screen.queryByTestId('composer-plus-attach')).not.toBeInTheDocument();
  });

  it('paste of a document attaches instead of inserting the filename', () => {
    render(<Landing centerFormOnLanding />);
    const input = screen.getByTestId('text-input') as HTMLTextAreaElement;
    const file = new File(['OLE'], '教师教学计划.doc', { type: 'application/msword' });
    fireEvent.paste(input, {
      clipboardData: {
        files: [file],
        types: ['Files'],
        items: [{ kind: 'file', type: file.type, getAsFile: () => file }],
        getData: () => '教师教学计划.doc',
      },
    });
    expect(mockHandleFiles).toHaveBeenCalledTimes(1);
    expect(mockHandleFiles.mock.calls[0][0][0].name).toMatch(/教师教学计划\.doc$/);
    expect(input.value).not.toBe('教师教学计划.doc');
  });

  it('Enter during IME composition does not send or clear (#1798)', () => {
    render(<Landing centerFormOnLanding />);
    const input = screen.getByTestId('text-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '请帮我写一份 jiaoan' } });
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229 });
    fireEvent.keyDown(input, { key: 'Process' });
    expect(mockSubmitMessage).not.toHaveBeenCalled();
    expect(input.value).toBe('请帮我写一份 jiaoan');

    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    expect(mockSubmitMessage).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(mockSubmitMessage).toHaveBeenCalledWith({ text: '请帮我写一份 jiaoan' });
    expect(input.value).toBe('');
  });

  it('a refused send keeps the composer text (#1798)', () => {
    mockSubmitMessage.mockReturnValueOnce(false);
    render(<Landing centerFormOnLanding />);
    const input = screen.getByTestId('text-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '很长的一段材料' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(mockSubmitMessage).toHaveBeenCalledTimes(1);
    expect(input.value).toBe('很长的一段材料');
  });

  it('docks the composer at the bottom of the landing column', () => {
    const { container } = render(<Landing centerFormOnLanding />);
    const landing = container.querySelector('.pico-wb-landing');
    expect(landing?.className).toMatch(/h-full/);
    const dock = screen.getByTestId('pico-wb-home-composer-dock');
    expect(dock.className).toMatch(/shrink-0/);
    expect(dock).toContainElement(screen.getByTestId('pico-wb-home-composer'));
  });
});
