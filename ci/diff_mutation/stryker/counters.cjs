// Loaded before the consumer code, so that a test that mocks node:fs does not see the counters and does not stop them.
const { openSync, writeSync } = require('node:fs');
let file = null;
try { file = openSync('/ran/lines', 'a'); } catch { /* A process under Node's permission model cannot write. Its lines count as not run. */ }
globalThis.__sfCount = file === null ? () => {} : name => writeSync(file, name);
