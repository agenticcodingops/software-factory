// Node captures child stdout and stderr. Only the parent reporter emits a verdict.
import { readdirSync, readFileSync } from 'node:fs';
import { join, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

// A test that fails in one of these ways failed itself. A failed hook, a file that does not load and a crash are no verdict on a mutant.
const FAILED = new Set(['testCodeFailure', 'uncaughtException', 'unhandledRejection', 'testTimeoutFailure']);

// The parts of one loaded script that ran. V8 nests its ranges: the innermost one gives the count of a place.
function executed(functions) {
  const ranges = functions.flatMap(row => row.ranges).sort((a, b) => a.startOffset - b.startOffset || b.endOffset - a.endOffset);
  const open = [];
  const parts = [];
  let position = 0;
  function advance(to) {
    if (to > position && open.at(-1)?.count > 0) parts.push([position, to]);
    position = Math.max(position, to);
  }
  for (const range of ranges) {
    while (open.length && open.at(-1).endOffset <= range.startOffset) {
      advance(open.at(-1).endOffset);
      open.pop();
    }
    advance(range.startOffset);
    open.push(range);
  }
  while (open.length) {
    advance(open.at(-1).endOffset);
    open.pop();
  }
  return parts;
}

// Each test process writes a file. One module can be in several of them, or twice in one with another query string.
function coverage(folder) {
  const root = process.cwd() + sep;
  const files = {};
  for (const name of readdirSync(folder)) {
    if (!/^coverage-.*\.json$/.test(name)) continue;
    let scripts;
    try {
      scripts = JSON.parse(readFileSync(join(folder, name), 'utf8')).result;
    } catch {
      continue; // A process that was killed while it wrote. What only that process ran counts as not run.
    }
    for (const { url, functions } of scripts) {
      if (!url.startsWith('file:')) continue;
      const path = fileURLToPath(url);
      if (path.startsWith(root) && !path.includes('/node_modules/')) (files[path.slice(root.length)] ??= []).push(...executed(functions));
    }
  }
  for (const [path, parts] of Object.entries(files)) {
    const merged = [];
    for (const [start, end] of parts.sort((a, b) => a[0] - b[0])) {
      if (merged.length && start <= merged.at(-1)[1]) merged.at(-1)[1] = Math.max(merged.at(-1)[1], end);
      else merged.push([start, end]);
    }
    files[path] = merged;
  }
  return files;
}

export default async function* report(events) {
  let passed = 0;
  let failures = 0;
  let errors = 0;
  let diagnostic = '';
  let stderr = '';
  for await (const { type, data } of events) {
    if (type === 'test:stderr' && stderr.length < 1500) stderr += data.message.slice(0, 1500 - stderr.length);
    if (data.skip || data.todo) continue;
    const registered = data.entryFile && data.details?.type === 'test';
    if (type === 'test:pass' && registered) passed++;
    if (type !== 'test:fail') continue;
    const error = data.details.error;
    if (error?.failureType === 'subtestsFailed') continue;
    if (registered && FAILED.has(error?.failureType)) failures++;
    else errors++;
    if (diagnostic.length < 2000) {
      diagnostic += JSON.stringify([data.file, data.name, error?.message]).slice(0, 2000 - diagnostic.length) + '\n';
    }
  }
  const verdict = errors ? 'error' : failures ? 'failed test' : passed ? 'passed' : 'no tests';
  yield verdict + '\n';
  if (verdict !== 'passed') yield (diagnostic + stderr).slice(0, 3500);
  else if (process.env.NODE_V8_COVERAGE) yield JSON.stringify(coverage(process.env.NODE_V8_COVERAGE));
}
