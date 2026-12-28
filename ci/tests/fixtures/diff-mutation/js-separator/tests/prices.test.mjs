import assert from 'node:assert/strict';
import test from 'node:test';
import {regular} from '../src/prices.mjs';
test('regular', () => assert.equal(regular(3), 6));
