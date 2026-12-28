// Node captures child stdout and stderr. Only the parent reporter emits a verdict.

// A test that fails in one of these ways failed itself. A failed hook, a file that does not load and a crash are no verdict on a mutant.
const FAILED = new Set(['testCodeFailure', 'uncaughtException', 'unhandledRejection', 'testTimeoutFailure', 'expectedFailure']);

export default async function* report(events) {
  let passed = 0;
  let failures = 0;
  let errors = 0;
  let diagnostic = '';
  let stderr = '';
  let cancelled = []; // tests that ended with the test or suite around them: that one says why
  for await (const { type, data } of events) {
    if (type === 'test:stderr' && stderr.length < 1500) stderr += data.message.slice(0, 1500 - stderr.length);
    if (type !== 'test:pass' && type !== 'test:fail') continue;
    const reason = type === 'test:fail' ? data.details.error?.failureType ?? 'unknown' : null;
    const file = data.entryFile ?? data.file; // a helper file can define a subtest
    const registered = Boolean(data.entryFile) && data.details?.type === 'test';
    const below = cancelled.filter(row => row.file === file && row.nesting > data.nesting);
    if (below.length && reason !== 'cancelledByParent' && reason !== 'subtestsFailed') {
      cancelled = cancelled.filter(row => !below.includes(row));
      // The time limit of a suite is a time limit of the registered tests in it. A test that fails itself ends its subtests.
      if (reason === 'testTimeoutFailure') failures += below.filter(row => row.registered).length;
      else if (!registered || !FAILED.has(reason)) errors += below.length;
    }
    if (data.skip !== undefined || data.todo !== undefined) continue; // the reason can be an empty text
    if (reason === null) {
      if (registered) passed++;
      continue;
    }
    if (reason === 'subtestsFailed') continue;
    if (reason === 'cancelledByParent') cancelled.push({ file, nesting: data.nesting, registered });
    else if (registered && FAILED.has(reason)) failures++;
    else if (reason !== 'testTimeoutFailure' || !below.some(row => row.registered)) errors++;
    if (diagnostic.length < 2000) {
      diagnostic += JSON.stringify([data.file, data.name, data.details.error?.message]).slice(0, 2000 - diagnostic.length) + '\n';
    }
  }
  errors += cancelled.length;
  const verdict = errors ? 'error' : failures ? 'failed test' : passed ? 'passed' : 'no tests';
  yield verdict + '\n';
  if (verdict !== 'passed') yield (diagnostic + stderr).slice(0, 3500);
}
