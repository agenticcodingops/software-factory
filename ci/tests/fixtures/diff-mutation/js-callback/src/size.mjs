import { readFile } from 'node:fs';

export function size(path, done) {
  readFile(path, 'utf8', (error, text) => done(error, text.trim().length + 1));
}
