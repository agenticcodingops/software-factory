import assert from 'node:assert/strict';
import test from 'node:test';
import {quote} from '../src/quote.mjs';
test('quote', () => assert.equal(quote(4), 8));
