import test from 'node:test';
import assert from 'node:assert/strict';
import { discount } from '../src/price.mjs';

test('discount', () => assert.equal(discount(100), 90));
