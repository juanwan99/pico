#!/usr/bin/env node
/**
 * #1901 · Office 预览截断提示夹具与 iframe 断言（PPT 超 24 页、XLSX 超 40 行/16 列与多工作表及反例）。
 * 现网浏览器执行流与每日清单登记见步 2 PR。
 */
import assert from 'node:assert/strict';
import { realpathSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { crc32, deflateRawSync } from 'node:zlib';

const MIME_PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation';
const MIME_XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const NS_REL = 'http://schemas.openxmlformats.org/package/2006/relationships';
const NS_DOC = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';

// preview.py 与 ResultPanel.tsx 原文，单测逐字核对源码。
export const copy = {
  pptxNote: total => `共 ${total} 页，这里只显示前 24 页，完整内容请下载`,
  xlsxTrunc: '只显示前 40 行、16 列，完整内容请下载',
  xlsxSheets: count => `本文件共 ${count} 张表，这里只显示当前一张`,
  emptySheet: '空表',
  closePreview: '关闭预览',
};

const xmlEsc = v => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');
const colRef = col1 => {
  let out = '';
  for (let n = col1; n > 0; n = Math.floor((n - 1) / 26)) out = String.fromCharCode(65 + ((n - 1) % 26)) + out;
  return out;
};
const pack = (len, fields) => {
  const b = Buffer.alloc(len);
  for (const [off, bytes, val] of fields) (bytes === 4 ? b.writeUInt32LE(val, off) : b.writeUInt16LE(val, off));
  return b;
};

function buildZip(entries) {
  const local = [];
  const central = [];
  let offset = 0;
  for (const [name, content] of entries) {
    const nb = Buffer.from(name, 'utf8');
    const raw = Buffer.from(content, 'utf8');
    const comp = deflateRawSync(raw);
    const sum = crc32(raw) >>> 0;
    local.push(pack(30, [[0, 4, 0x04034b50], [4, 2, 20], [6, 2, 0x0800], [8, 2, 8],
      [14, 4, sum], [18, 4, comp.length], [22, 4, raw.length], [26, 2, nb.length]]), nb, comp);
    central.push(pack(46, [[0, 4, 0x02014b50], [4, 2, 20], [6, 2, 20], [8, 2, 0x0800], [10, 2, 8],
      [16, 4, sum], [20, 4, comp.length], [24, 4, raw.length], [28, 2, nb.length], [42, 4, offset]]), nb);
    offset += 30 + nb.length + comp.length;
  }
  const cd = Buffer.concat(central);
  return Buffer.concat([...local, cd, pack(22, [[0, 4, 0x06054b50],
    [8, 2, entries.length], [10, 2, entries.length], [12, 4, cd.length], [16, 4, offset]])]);
}

function ooxmlZip(mainPath, relsPath, mainCt, itemCt, mainXml, rels, items) {
  const ct = items.map(([p]) => `<Override PartName="/${p}" ContentType="${itemCt}"/>`).join('');
  return buildZip([
    ['[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      `<Default Extension="xml" ContentType="application/xml"/><Override PartName="/${mainPath}" ContentType="${mainCt}"/>${ct}</Types>`],
    ['_rels/.rels', `<Relationships xmlns="${NS_REL}"><Relationship Id="rId1" Type="${NS_DOC}/officeDocument" Target="${mainPath}"/></Relationships>`],
    [mainPath, mainXml],
    [relsPath, `<Relationships xmlns="${NS_REL}">${rels.join('')}</Relationships>`],
    ...items,
  ]);
}

const range = (n, fn) => Array.from({ length: n }, (_, i) => fn(i));

export function buildPptx(slideCount) {
  const ids = range(slideCount, i => `<p:sldId id="${256 + i}" r:id="rId${i + 1}"/>`);
  const rels = range(slideCount, i => `<Relationship Id="rId${i + 1}" Type="${NS_DOC}/slide" Target="slides/slide${i + 1}.xml"/>`);
  const items = range(slideCount, i => [`ppt/slides/slide${i + 1}.xml`,
    '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">' +
    '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>' +
    '<p:sp><p:nvSpPr><p:cNvPr id="2" name="T"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>' +
    '<p:spPr><a:xfrm><a:off x="100000" y="100000"/><a:ext cx="4000000" cy="1000000"/></a:xfrm></p:spPr>' +
    `<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>幻灯片-${i + 1}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>`]);
  return ooxmlZip('ppt/presentation.xml', 'ppt/_rels/presentation.xml.rels',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml',
    'application/vnd.openxmlformats-officedocument.presentationml.slide+xml',
    `<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="${NS_DOC}" ` +
    `xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><p:sldIdLst>${ids.join('')}</p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/></p:presentation>`,
    rels, items);
}

export function buildXlsx(sheets) {
  const tags = sheets.map(([name], i) => `<sheet name="${xmlEsc(name)}" sheetId="${i + 1}" r:id="rId${i + 1}"/>`);
  const rels = sheets.map((_, i) => `<Relationship Id="rId${i + 1}" Type="${NS_DOC}/worksheet" Target="worksheets/sheet${i + 1}.xml"/>`);
  const items = sheets.map(([, rows], i) => [`xl/worksheets/sheet${i + 1}.xml`,
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' +
    rows.map((row, r) => `<row r="${r + 1}">${row.map((cell, c) => {
      const ref = colRef(c + 1) + (r + 1);
      if (cell === null || cell === undefined) return `<c r="${ref}"/>`;
      return typeof cell === 'number'
        ? `<c r="${ref}" t="n"><v>${cell}</v></c>`
        : `<c r="${ref}" t="inlineStr"><is><t xml:space="preserve">${xmlEsc(cell)}</t></is></c>`;
    }).join('')}</row>`).join('') + '</sheetData></worksheet>']);
  return ooxmlZip('xl/workbook.xml', 'xl/_rels/workbook.xml.rels',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml',
    `<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="${NS_DOC}"><sheets>${tags.join('')}</sheets></workbook>`,
    rels, items);
}

export const fixtures = [
  { key: 'ppt25', name: 'p1901-ppt25.pptx', mime: MIME_PPTX, build: () => buildPptx(25),
    expect: { slides: 24, deckNotes: 1, include: ['幻灯片-1', '幻灯片-24', copy.pptxNote(25)], exclude: ['幻灯片-25'] } },
  { key: 'ppt24', name: 'p1901-ppt24.pptx', mime: MIME_PPTX, build: () => buildPptx(24),
    expect: { slides: 24, deckNotes: 0, include: ['幻灯片-1', '幻灯片-24'], exclude: ['完整内容请下载'] } },
  { key: 'xls40x16', name: 'p1901-xls40x16.xlsx', mime: MIME_XLSX,
    build: () => buildXlsx([['Sheet1', range(40, r => range(16, c => `r${r + 1}c${c + 1}`))]]),
    expect: { rows: 40, previewNotes: 0, include: ['r1c1', 'r40c16'], exclude: ['只显示前 40 行、16 列', '本文件共'] } },
  { key: 'xlsTrailEmpty', name: 'p1901-xls-trail.xlsx', mime: MIME_XLSX,
    build: () => buildXlsx([['Sheet1', range(5, r => [...range(16, c => `t${r + 1}c${c + 1}`), null, '', '   '])]]),
    expect: { rows: 5, previewNotes: 0, include: ['t1c1', 't1c16'], exclude: ['只显示前 40 行、16 列', '本文件共'] } },
  { key: 'xlsEmpty', name: 'p1901-xls-empty.xlsx', mime: MIME_XLSX, build: () => buildXlsx([['Sheet1', []]]),
    expect: { tables: 0, previewNotes: 0, include: [copy.emptySheet], exclude: ['只显示前 40 行、16 列', '本文件共'] } },
  { key: 'xls17Cols', name: 'p1901-xls17c.xlsx', mime: MIME_XLSX,
    build: () => buildXlsx([['Sheet1', [[...range(16, c => `c${c + 1}`), 0], [...range(16, c => `d${c + 1}`), 'hidden17']]]]),
    expect: { rows: 2, previewNotes: 1, include: ['c16', copy.xlsxTrunc], exclude: ['hidden17', '本文件共'] } },
  { key: 'xls41Rows3Sheets', name: 'p1901-xls41r3s.xlsx', mime: MIME_XLSX,
    build: () => buildXlsx([
      ['总表', range(41, r => [`row-${r + 1}`, r === 0 ? '<script>alert(1)</script>' : 'ok'])],
      ['附表一', [['x']]], ['附表二', [['y']]],
    ]),
    expect: { rows: 40, previewNotes: 2, include: ['row-1', '<script>alert(1)</script>', 'row-40', copy.xlsxTrunc, copy.xlsxSheets(3)], exclude: ['row-41'] } },
  { key: 'xls2Sheets', name: 'p1901-xls2s.xlsx', mime: MIME_XLSX,
    build: () => buildXlsx([['主表', [['主表首行']]], ['副表', [['副表首行']]]]),
    expect: { rows: 1, previewNotes: 1, include: ['主表首行', copy.xlsxSheets(2)], exclude: ['只显示前 40 行、16 列'] } },
];

export async function assertPreviewFrame(frame, rawHtml, expect) {
  assert.ok(!/<script/i.test(rawHtml), 'raw preview HTML must not contain <script');
  assert.equal(await frame.locator('script').count(), 0);
  for (const [k, sel] of [['slides', 'section.slide'], ['rows', 'table tr'], ['tables', 'table'],
    ['deckNotes', '.deck-note'], ['previewNotes', '.preview-note']]) {
    if (expect[k] != null) assert.equal(await frame.locator(sel).count(), expect[k], k);
  }
  const text = await frame.locator('body').innerText();
  for (const needle of expect.include) assert.ok(text.includes(needle), `missing: ${needle}`);
  for (const needle of expect.exclude) assert.ok(!text.includes(needle), `unexpected: ${needle}`);
}

if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  console.error('p-workbench-office-preview-live: 现网浏览器执行流将在 #1901 步 2 PR 合入，当前仅导出夹具与 iframe 断言');
  process.exitCode = 1;
}
