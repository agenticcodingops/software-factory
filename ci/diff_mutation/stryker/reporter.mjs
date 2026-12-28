// Only the parent test runner writes the result. Discard captured test stdout and stderr.
export default async function* report(events) {
  let passed = 0;
  let assertions = 0;
  let errors = 0;
  for await (const { type, data } of events) {
    if (type === 'test:pass' && data.entryFile && data.details.type === 'test' && !data.skip && !data.todo) passed++;
    if (type === 'test:fail') {
      if (data.details.error?.cause?.code === 'ERR_ASSERTION') assertions++;
      else if (data.details.error?.failureType !== 'subtestsFailed') errors++;
    }
  }
  yield errors ? 'error' : assertions ? 'assertion' : passed ? 'passed' : 'no tests';
}
