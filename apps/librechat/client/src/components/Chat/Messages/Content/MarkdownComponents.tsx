import React, { memo, useMemo, useRef, useEffect } from 'react';
import { defaultUrlTransform, type UrlTransform } from 'react-markdown';
import { useRecoilValue } from 'recoil';
import { useToastContext } from '@librechat/client';
import { PermissionTypes, Permissions, apiBaseUrl } from 'librechat-data-provider';
import Mermaid, { MermaidErrorBoundary } from '~/components/Messages/Content/Mermaid';
import CodeBlock from '~/components/Messages/Content/CodeBlock';
import useHasAccess from '~/hooks/Roles/useHasAccess';
import { useFileDownload } from '~/data-provider';
import { useCodeBlockContext } from '~/Providers';
import { PicoArtifactLinkContext, usePicoArtifactLinkContext } from '~/Providers/PicoArtifactLinkContext';
import { PicoIcon } from '~/components/ui/pico-icons';
import { handleDoubleClick, triggerDownload } from '~/utils';
import { useLocalize } from '~/hooks';
import store from '~/store';

type TCodeProps = {
  inline?: boolean;
  className?: string;
  children: React.ReactNode;
};

const isSingleLineCode = (children: React.ReactNode): boolean => {
  if (typeof children === 'string') {
    return !children.includes('\n');
  }
  if (Array.isArray(children)) {
    return children.every((child) => typeof child === 'string' && !child.includes('\n'));
  }
  return false;
};

const singleText = (children: React.ReactNode): string | null => {
  if (typeof children === 'string') {
    return children;
  }
  if (Array.isArray(children) && children.every((child) => typeof child === 'string')) {
    return children.join('');
  }
  return null;
};

function ArtifactFileLink({ text, onOpen }: { text: string; onOpen: () => void }) {
  return (
    <button
      type="button"
      data-testid="pico-artifact-file-link"
      title="在结果区打开"
      onClick={(event) => {
        event.preventDefault();
        event.stopPropagation();
        onOpen();
      }}
      className="inline-flex max-w-full items-center gap-1 rounded-md border border-[color:var(--pico-line)] bg-[color:var(--pico-surface-2)] px-1.5 py-0.5 align-baseline font-medium text-[color:var(--pico-accent-dark)] hover:border-[color:var(--pico-accent)]"
    >
      <span className="truncate">{text}</span>
      <PicoIcon name="arrow" size="sm" className="shrink-0" />
    </button>
  );
}

const createMarkdownCode = (linkArtifacts: boolean) =>
  memo(function MarkdownCode({ className, children }: TCodeProps) {
    const canRunCode = useHasAccess({
      permissionType: PermissionTypes.RUN_CODE,
      permission: Permissions.USE,
    });
    const match = /language-(\w+)/.exec(className ?? '');
    const lang = match && match[1];
    const isMath = lang === 'math';
    const isMermaid = lang === 'mermaid';
    const isSingleLine = isSingleLineCode(children);
    const artifactLink = usePicoArtifactLinkContext();

    const { getNextIndex, resetCounter } = useCodeBlockContext();
    const blockIndex = useRef(getNextIndex(isMath || isMermaid || isSingleLine)).current;

    useEffect(() => {
      resetCounter();
    }, [children, resetCounter]);

    if (isMath) {
      return <>{children}</>;
    } else if (isMermaid) {
      const content = typeof children === 'string' ? children : String(children);
      return (
        <MermaidErrorBoundary code={content}>
          <Mermaid id={`mermaid-${blockIndex}`}>{content}</Mermaid>
        </MermaidErrorBoundary>
      );
    } else if (isSingleLine) {
      const text = singleText(children);
      const artifact =
        linkArtifacts && !lang && text?.trim() ? artifactLink?.findArtifact(text) : null;
      if (artifact && text) {
        return (
          <ArtifactFileLink
            text={text.trim()}
            onOpen={() => artifactLink?.openArtifact(artifact.id)}
          />
        );
      }
      return (
        <code onDoubleClick={handleDoubleClick} className={className}>
          {children}
        </code>
      );
    } else {
      return (
        <CodeBlock
          lang={lang ?? 'text'}
          codeChildren={children}
          blockIndex={blockIndex}
          allowExecution={canRunCode}
        />
      );
    }
  });

export const code = createMarkdownCode(false);
code.displayName = 'MarkdownCode';

/** AI reply markdown only: inline code matching a conversation file becomes openable. */
export const codeWithArtifactLinks = createMarkdownCode(true);
codeWithArtifactLinks.displayName = 'MarkdownCodeWithArtifactLinks';

type TStrongProps = {
  children: React.ReactNode;
};

export const strong: React.ElementType = memo(function MarkdownStrong({ children }: TStrongProps) {
  const artifactLink = usePicoArtifactLinkContext();
  const text = singleText(children);
  const artifact = text?.trim() ? artifactLink?.findArtifact(text) : null;
  if (artifact && text) {
    return (
      <ArtifactFileLink
        text={text.trim()}
        onOpen={() => artifactLink?.openArtifact(artifact.id)}
      />
    );
  }
  return <strong>{children}</strong>;
});
strong.displayName = 'MarkdownStrong';

export const codeNoExecution: React.ElementType = memo(function MarkdownCodeNoExecution({
  className,
  children,
}: TCodeProps) {
  const match = /language-(\w+)/.exec(className ?? '');
  const lang = match && match[1];

  if (lang === 'math') {
    return children;
  } else if (lang === 'mermaid') {
    const content = typeof children === 'string' ? children : String(children);
    return <Mermaid>{content}</Mermaid>;
  } else if (isSingleLineCode(children)) {
    return (
      <code onDoubleClick={handleDoubleClick} className={className}>
        {children}
      </code>
    );
  } else {
    return <CodeBlock lang={lang ?? 'text'} codeChildren={children} allowExecution={false} />;
  }
});
codeNoExecution.displayName = 'MarkdownCodeNoExecution';

type TAnchorProps = {
  href: string;
  children: React.ReactNode;
};

export const a: React.ElementType = memo(function MarkdownAnchor({ href, children }: TAnchorProps) {
  const user = useRecoilValue(store.user);
  const { showToast } = useToastContext();
  const localize = useLocalize();

  const {
    file_id = '',
    filename = '',
    filepath,
  } = useMemo(() => {
    const pattern = new RegExp(`(?:files|outputs)/${user?.id}/([^\\s]+)`);
    const match = href.match(pattern);
    if (match && match[0]) {
      const path = match[0];
      const parts = path.split('/');
      const name = parts.pop();
      const file_id = parts.pop();
      return { file_id, filename: name, filepath: path };
    }
    return { file_id: '', filename: '', filepath: '' };
  }, [user?.id, href]);

  const { refetch: downloadFile } = useFileDownload(user?.id ?? '', file_id, { direct: false });
  const props: { target?: string; onClick?: React.MouseEventHandler } = { target: '_blank' };

  const label = (
    <PicoArtifactLinkContext.Provider value={null}>{children}</PicoArtifactLinkContext.Provider>
  );
  if (!file_id || !filename) {
    return (
      <a href={href} {...props}>
        {label}
      </a>
    );
  }

  const handleDownload = async (event: React.MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    try {
      const stream = await downloadFile();
      if (stream.data == null || stream.data === '') {
        console.error('Error downloading file: No data found');
        showToast({
          status: 'error',
          message: localize('com_ui_download_error'),
        });
        return;
      }
      triggerDownload(stream.data, filename);
    } catch (error) {
      console.error('Error downloading file:', error);
    }
  };

  props.onClick = handleDownload;
  props.target = '_blank';

  const domainServerBaseUrl = `${apiBaseUrl()}/api`;

  return (
    <a
      href={
        filepath?.startsWith('files/')
          ? `${domainServerBaseUrl}/${filepath}`
          : `${domainServerBaseUrl}/files/${filepath}`
      }
      {...props}
    >
      {label}
    </a>
  );
});
a.displayName = 'MarkdownAnchor';

type TParagraphProps = {
  children: React.ReactNode;
};

export const p: React.ElementType = memo(function MarkdownParagraph({ children }: TParagraphProps) {
  return <p className="mb-2 whitespace-pre-wrap">{children}</p>;
});
p.displayName = 'MarkdownParagraph';

type TTableProps = {
  children: React.ReactNode;
};

export const table: React.ElementType = memo(function MarkdownTable({ children }: TTableProps) {
  return (
    <div className="markdown-table-wrapper w-full max-w-full">
      <table>{children}</table>
    </div>
  );
});
table.displayName = 'MarkdownTable';

// Keep react-markdown's URL filtering for links and all other attributes.
export const markdownUrlTransform: UrlTransform = (url, key, node) =>
  node.tagName === 'img' && key === 'src' && /^(data|blob):/i.test(url)
    ? url
    : defaultUrlTransform(url);

type TImageProps = {
  src?: string;
  alt?: string;
  title?: string;
  className?: string;
  style?: React.CSSProperties;
};

export const img: React.ElementType = memo(function MarkdownImage({
  src,
  alt,
  title,
  className,
  style,
}: TImageProps) {
  const fixedSrc = src?.startsWith('/images/') ? `${apiBaseUrl()}${src}` : src;
  if (fixedSrc) {
    const url = document.createElement('a');
    url.href = fixedSrc;
    if (
      url.origin !== window.location.origin &&
      url.protocol !== 'data:' &&
      url.protocol !== 'blob:'
    ) {
      return (
        <a href={url.href} target="_blank" rel="noopener noreferrer">
          {alt?.trim() || '查看图片'}
        </a>
      );
    }
  }

  return <img src={fixedSrc} alt={alt} title={title} className={className} style={style} />;
});
img.displayName = 'MarkdownImage';
