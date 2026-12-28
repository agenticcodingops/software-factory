import test from 'node:test';
import assert from 'node:assert/strict';
import { discount } from '../src/price.ts';

test('discount', () => assert.ok(discount(100) < 100));
