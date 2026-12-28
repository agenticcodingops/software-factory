// Run in the pinned planner installation. Both inputs are committed text, never loaded as modules.
const { parse } = require('@babel/parser');
const fs = require('node:fs');
const { stripTypeScriptTypes } = require('node:module');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const ts = /\.[cm]?ts$/.test(input.path);
const declarationFile = /\.d\.[cm]?ts$/.test(input.path);
const metadata = new Set(['start', 'end', 'loc', 'extra', 'leadingComments', 'trailingComments', 'innerComments']);
function shape(node) {
  return JSON.stringify(node, (key, value) => metadata.has(key) ? undefined : value);
}

function syntaxTree(text, tokens = false) {
  return parse(text, { sourceType: 'unambiguous', tokens, attachComment: false,
    createParenthesizedExpressions: true, plugins: ts ? [['typescript', { dts: declarationFile }]] : [] });
}

// The place on each line that decides if the line ran: its first word or literal. An operator, a bracket or `else`
// can stand outside the branch that it opens. Node removes a byte order mark before V8 counts.
function firstWords(text, tokens) {
  const mark = text.startsWith('\uFEFF') ? 1 : 0;
  const words = {};
  const others = {}; // for a line with only operators, and for the later lines of a template
  for (const token of tokens) {
    if (!token.type.label || token.type.label === 'eof') continue;
    for (let line = token.loc.start.line; line <= token.loc.end.line; line++) others[line] ??= token.start - mark;
    const word = text.slice(token.start, token.end);
    if (!/[\p{L}\p{N}_$"'`]/u.test(word) || ['else', 'export', 'default', 'async'].includes(word)) continue;
    words[token.loc.start.line] ??= token.start - mark;
  }
  return { ...others, ...words };
}

function inspect(text) {
  const tree = syntaxTree(text, true);
  const special = [];
  const statements = [];
  function walk(node) {
    if (!node || typeof node !== 'object') return;
    if (node.type === 'ImportDeclaration' || node.type === 'TSImportEqualsDeclaration') {
      special.push([node.start, node.end, 'import']);
      return;
    }
    if (declarationFile || node.declare || node.exportKind === 'type' ||
        ['TSInterfaceDeclaration', 'TSTypeAliasDeclaration', 'TSTypeAnnotation', 'TSDeclareFunction',
          'TSTypeParameterDeclaration', 'TSTypeParameterInstantiation'].includes(node.type) ||
        (node.type === 'ExportNamedDeclaration' && ['TSInterfaceDeclaration', 'TSTypeAliasDeclaration'].includes(node.declaration?.type))) {
      special.push([node.start, node.end, 'type']);
      return;
    }
    if (/Statement$|Declaration$/.test(node.type) && node.type !== 'BlockStatement') {
      statements.push([node.loc.start.line, node.loc.end.line, node.type]);
    }
    for (const [key, value] of Object.entries(node)) {
      if (metadata.has(key)) continue;
      if (Array.isArray(value)) value.forEach(walk);
      else walk(value);
    }
  }
  walk(tree.program);
  const lines = {};
  for (const token of tree.tokens) {
    if (!token.type.label || ['eof', '{', '}', '(', ')', '[', ']', ',', ';'].includes(token.type.label)) continue;
    const kind = special.find(([start, end]) => start <= token.start && token.end <= end)?.[2] ?? 'code';
    for (let line = token.loc.start.line; line <= token.loc.end.line; line++) {
      if (lines[line] !== 'code') lines[line] = kind;
    }
  }
  return { shape: shape(tree.program), lines, statements, words: firstWords(text, tree.tokens) };
}
let old, head;
try {
  head = inspect(input.head);
} catch (error) {
  if (!(error instanceof SyntaxError)) throw error;
  console.error(`${input.path}: ${error.message.split('\n')[0]}`);
  process.exit(1);
}
try {
  old = inspect(input.base);
} catch (error) {
  // This change can be the repair. Nothing of the old file can be compared, so all of it counts as code.
  if (!(error instanceof SyntaxError)) throw error;
  const lines = Object.fromEntries(input.base.split('\n').flatMap((text, index) => text.trim() ? [[index + 1, 'code']] : []));
  old = { shape: null, lines, statements: [] };
}
function runtimeShape(text) {
  if (!ts || declarationFile) return null;
  try {
    return shape(syntaxTree(stripTypeScriptTypes(text)).program);
  } catch (error) {
    if (error.code === 'ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX') return null;
    throw error;
  }
}
const runtime = old.shape === head.shape || old.shape === null ? null : runtimeShape(input.head);
const onlyTypes = declarationFile || (runtime !== null && runtime === runtimeShape(input.base));
// In a mixed diff, a layout hunk beside a real change also has to disappear from the plan.
// Reverse that hunk in memory. Only skip it if the resulting program has the identical tree.
const oldLines = input.base.split('\n');
const newLines = input.head.split('\n');
const hunks = input.hunks.filter(([base, oldCount, start, count]) => {
  if (input.hunks.length === 1 || head.shape === old.shape || old.shape === null) return true;
  const from = oldCount ? base - 1 : base;
  const at = count ? start - 1 : start;
  const restored = [...newLines.slice(0, at), ...oldLines.slice(from, from + oldCount), ...newLines.slice(at + count)].join('\n');
  try {
    if (shape(syntaxTree(restored).program) === head.shape) return false;
    if (runtime !== null && runtime === runtimeShape(restored)) {
      for (let line = start; line < start + count; line++) {
        if (head.lines[line] === 'code') head.lines[line] = 'type';
      }
    }
    return true;
  } catch (error) {
    if (error instanceof SyntaxError) return true; // Related hunks may only parse together.
    throw error;
  }
});
const removed = [];
const oldKinds = {};
for (const [base, oldCount, start, count] of hunks) {
  for (let line = base; line < base + oldCount; line++) {
    if (old.lines[line]) oldKinds[line] = old.lines[line];
  }
  const replacements = head.statements.filter(([s, e]) => start <= s && e < start + count);
  for (const [first, last, type] of old.statements) {
    if (first < base || last >= base + oldCount) continue;
    const match = replacements.findIndex(([, , kind]) => kind === type);
    if (match < 0) removed.push([first, last]);
    else replacements.splice(match, 1);
  }
}
process.stdout.write(JSON.stringify({ same: old.shape === head.shape, onlyTypes, lines: head.lines, words: head.words, hunks, oldKinds, removed }));
