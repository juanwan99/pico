import {
  artifactsForRun,
  conversationFiles,
  isBookkeepingArtifact,
  isDerivedArtifact,
  latestArtifactsByFilename,
  primaryDeliverables,
} from '../picoLatestArtifacts';

describe('artifactsForRun', () => {
  it('keeps only files from the given run', () => {
    const out = artifactsForRun(
      [
        { id: 'a', run_id: 'run-1' },
        { id: 'b', run_id: 'run-2' },
        { id: 'c', run_id: 'run-1' },
      ],
      'run-1',
    );
    expect(out.map((item) => item.id)).toEqual(['a', 'c']);
  });

  it('returns the full list when no run id is given', () => {
    const items = [{ id: 'a', run_id: 'run-1' }];
    expect(artifactsForRun(items, null).map((item) => item.id)).toEqual(['a']);
  });

  it('keeps unlabeled files when the ledger has no run_id yet', () => {
    const out = artifactsForRun([{ id: 'a' }, { id: 'b' }], 'run-1');
    expect(out.map((item) => item.id)).toEqual(['a', 'b']);
  });

  it('hides other-run files when the latest run produced none', () => {
    const out = artifactsForRun([{ id: 'old', run_id: 'run-old' }], 'run-new');
    expect(out).toEqual([]);
  });
});

it('keeps the latest plan in the panel and delivery strip without linking it', () => {
  const plan = { id: 'latest', run_id: 'run', title: '计划.md', kind: 'plan' };
  const files = conversationFiles([plan, { ...plan, id: 'old' }]);
  expect(files.artifacts).toEqual([plan]);
  expect(primaryDeliverables(artifactsForRun(files.artifacts, 'run'))).toEqual([plan]);
  expect(files.byFilename.size).toBe(0);
});

it('keeps the newest plan ahead of a same-name file from an older run', () => {
  const upload = { id: 'upload', kind: 'md', title: '计划.md', run_id: 'old' };
  const plan = { ...upload, id: 'plan', kind: 'plan', run_id: 'current' };
  const files = conversationFiles([plan, upload]);
  expect(files.artifacts).toEqual([plan]);
  expect(primaryDeliverables(artifactsForRun(files.artifacts, 'current'))).toEqual([plan]);
  expect(files.byFilename.has(plan.title)).toBe(false);
  expect(conversationFiles([upload, plan]).byFilename.get(upload.title)).toBe(upload);
});

it('keeps every display chip in main order and excludes sidecars only from links', () => {
  const items = [
    { id: 'plan', kind: 'plan', title: '计划.md' },
    { id: 'old', kind: 'md', title: '计划.md' },
    { id: 'text', kind: 'kb_text', title: '资料.pdf' },
    { id: 'excerpt', kind: 'edu_excerpt', title: '摘要.json' },
    { id: 'pdf', kind: 'pdf', title: '资料.pdf' },
  ];
  const files = conversationFiles(items);
  expect(files.artifacts).toEqual(latestArtifactsByFilename(items));
  expect([...files.byFilename.values()]).toEqual([items[4]]);
});

describe('latestArtifactsByFilename', () => {
  it('keeps the newest chip when the same filename repeats', () => {
    const out = latestArtifactsByFilename([
      { id: 'new', title: 'Live Observe.pptx', user_label: 'Live Observe.pptx' },
      { id: 'old', title: 'Live Observe.pptx', user_label: 'Live Observe.pptx' },
      { id: 'other', title: 'notes.docx', user_label: 'notes.docx' },
    ]);
    expect(out.map((item) => item.id)).toEqual(['new', 'other']);
  });
});

describe('isBookkeepingArtifact', () => {
  it('recognizes shared summary bookkeeping titles and ignores normal files', () => {
    expect(isBookkeepingArtifact({ kind: 'doc', title: '回复摘要' })).toBe(true);
    expect(isBookkeepingArtifact({ kind: 'md', title: 'summary' })).toBe(true);
    expect(isBookkeepingArtifact({ kind: 'doc', title: 'Run Summary' })).toBe(true);
    expect(isBookkeepingArtifact({ kind: 'docx', title: '回复摘要.docx' })).toBe(false);
    expect(isBookkeepingArtifact(null)).toBe(false);
  });
});

describe('isDerivedArtifact', () => {
  it('flags kb_text/edu_excerpt sidecars but keeps originals', () => {
    expect(isDerivedArtifact({ kind: 'kb_text' })).toBe(true);
    expect(isDerivedArtifact({ kind: 'edu_excerpt' })).toBe(true);
    expect(isDerivedArtifact({ kind: 'docx' })).toBe(false);
    expect(isDerivedArtifact(null)).toBe(false);
  });
});

describe('primaryDeliverables', () => {
  it('hides sidecar images when an office file is present', () => {
    const out = primaryDeliverables([
      { id: 'deck', title: '办公尺752.pptx', kind: 'pptx' },
      { id: 'cover', title: '决策会封面图.jpg', kind: 'jpg' },
      { id: 'diagram', title: '传导图.png', kind: 'png' },
    ]);
    expect(out.map((item) => item.id)).toEqual(['deck']);
  });

  it('keeps images when they are the only deliverable', () => {
    const out = primaryDeliverables([{ id: 'cover', title: '示意图.jpg', kind: 'jpg' }]);
    expect(out.map((item) => item.id)).toEqual(['cover']);
  });
});
