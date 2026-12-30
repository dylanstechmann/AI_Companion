import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { parseInline, parseReport, reportFileName } from '../src/utils/reportMarkdown.js';

const text = (value) => ({ type: 'text', value });

test('parseReport keeps headings, numbering across nested bullets, tables, code, and line breaks', () => {
  const report = [
    '# Title', '', 'line one', 'line two',
    '1. first', '   - nested', '2. second', '', '3. third', '---',
    '| a | b |', '|:--|--:|', '| 1 | 2 |', '',
    '```python', '# not a heading', '  indented', '```', 'end',
  ].join('\r\n');

  assert.deepEqual(parseReport(report), [
    { type: 'heading', level: 1, line: [text('Title')] },
    { type: 'paragraph', lines: [[text('line one')], [text('line two')]] },
    { type: 'list', ordered: true, start: 1, depth: 0, items: [[text('first')]] },
    { type: 'list', ordered: false, start: 1, depth: 1, items: [[text('nested')]] },
    { type: 'list', ordered: true, start: 2, depth: 0, items: [[text('second')]] },
    { type: 'list', ordered: true, start: 3, depth: 0, items: [[text('third')]] },
    { type: 'table', rows: [[[text('a')], [text('b')]], [[text('1')], [text('2')]]] },
    { type: 'code', text: '# not a heading\n  indented' },
    { type: 'paragraph', lines: [[text('end')]] },
  ]);
  assert.deepEqual(parseReport(null), []);
  assert.deepEqual(parseReport('```\nnever closed'), [{ type: 'code', text: 'never closed' }]);
});

test('parseInline links only web addresses and leaves HTML as text', () => {
  assert.deepEqual(parseInline('See [the **UNESCO** page](https://a.example/x_(y)?b=1&c=2), *Camellia* and `a < b`'), [
    text('See '),
    { type: 'link', href: 'https://a.example/x_(y)?b=1&c=2', value: 'the UNESCO page' },
    text(', '),
    { type: 'italic', value: 'Camellia' },
    text(' and '),
    { type: 'code', value: 'a < b' },
  ]);
  assert.deepEqual(parseInline('(https://a.example/x_(y)). **[Tea](http://b.example)** ![pic](https://c.example/i.png)'), [
    text('('),
    { type: 'link', href: 'https://a.example/x_(y)', value: 'https://a.example/x_(y)' },
    text('). '),
    { type: 'bold', children: [{ type: 'link', href: 'http://b.example', value: 'Tea' }] },
    text(' '),
    { type: 'link', href: 'https://c.example/i.png', value: 'pic' },
  ]);
  for (const unsafe of ['[x](javascript:alert(1))', '[x](data:text/html,1)', '<a href="//evil.example">x</a>', '<img src=x onerror=alert(1)>', '2 * 3 * 4']) {
    assert.deepEqual(parseInline(unsafe), [text(unsafe)]);
  }
});

test('reportFileName makes a safe name in any language', () => {
  assert.equal(reportFileName('History of Tea: green/black?'), 'history-of-tea-green-black.pdf');
  assert.equal(reportFileName('../../etc/passwd'), 'etc-passwd.pdf');
  assert.equal(reportFileName('История чая'), 'история-чая.pdf');
  assert.equal(reportFileName('???'), 'research-report.pdf');
});

test('parseReport strips trailing heading hashes linearly without ReDoS', () => {
  assert.deepEqual(parseReport('## Heading ###'), [
    { type: 'heading', level: 2, line: [text('Heading')] },
  ]);
  for (const payload of [`# a${' '.repeat(32000)}!`, `# a${'#'.repeat(32000)}!`]) {
    const start = performance.now();
    const blocks = parseReport(payload);
    assert.ok(performance.now() - start < 100, 'heading parsing must stay linear');
    assert.equal(blocks[0].type, 'heading');
  }
});

test('the research panel never injects HTML, and older Safari can load its parser', () => {
  const read = (path) => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8');
  assert.equal(read('components/ResearchPanel.jsx').includes('dangerouslySetInnerHTML'), false);
  // Regex lookbehind is a load-time syntax error before Safari 16.4.
  assert.doesNotMatch(read('utils/reportMarkdown.js'), /\(\?<[=!]/);
});
