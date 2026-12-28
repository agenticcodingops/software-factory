// Loaded before the consumer code, so that a test that mocks node:fs does not see the counters and does not stop them.
const { openSync, writeSync } = require('node:fs');
const file = openSync('/ran/lines', 'a');
globalThis.__sfCount = name => writeSync(file, name);
