import test from 'node:test';
import assert from 'node:assert/strict';
import { discount } from '../src/price.ts';

import expected from 'fixture-price';

test('discount', () => assert.equal(discount(100), expected));
