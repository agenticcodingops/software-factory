// Node captures child stdout and stderr. Only the parent reporter emits a verdict.
export default async function* report(events) {
  let passed = 0;
  let failures = 0;
  let errors = 0;
  let diagnostic = '';
  let stderr = '';
  const coverage = {};
  for await (const { type, data } of events) {
    if (type === 'test:stderr' && stderr.length < 1500) stderr += data.message.slice(0, 1500 - stderr.length);
    if (type === 'test:coverage') {
      for (const file of data.summary.files) {
        if (file.path.startsWith('/project/')) {
          coverage[file.path.slice('/project/'.length)] = file.lines.filter(row => row.count > 0).map(row => row.line);
        }
      }
    }
    if (data.skip || data.todo) continue;
    const registered = data.entryFile && data.details?.type === 'test';
    if (type === 'test:pass' && registered) passed++;
    if (type !== 'test:fail') continue;
    const error = data.details.error;
    if (error?.failureType === 'subtestsFailed') continue;
    if (registered && error?.failureType === 'testCodeFailure') failures++;
    else errors++;
    if (diagnostic.length < 2000) {
      diagnostic += JSON.stringify([data.file, data.name, error?.message]).slice(0, 2000 - diagnostic.length) + '\n';
    }
  }
  const verdict = errors ? 'error' : failures ? 'failed test' : passed ? 'passed' : 'no tests';
  yield verdict + '\n';
  if (verdict !== 'passed') yield (diagnostic + stderr).slice(0, 3500);
  else if (process.env.NODE_V8_COVERAGE) yield JSON.stringify(coverage);
}
