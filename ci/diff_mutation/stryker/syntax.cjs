// Run in the pinned planner installation. All inputs are committed text, never loaded as modules.
const { parse } = require('@babel/parser');
const fs = require('node:fs');
const { stripTypeScriptTypes } = require('node:module');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const ts = /\.[cm]?ts$/.test(input.path);
const declarationFile = /\.d\.[cm]?ts$/.test(input.path);
const metadata = new Set(['start', 'end', 'loc', 'extra', 'leadingComments', 'trailingComments', 'innerComments']);
const plain = node => node?.type === 'ParenthesizedExpression' ? plain(node.expression) : node;
const typed = /^(ParenthesizedExpression|TS(As|Satisfies|NonNull)Expression|TSTypeAssertion)$/; // Node runs only what is in them
const inner = node => typed.test(node.type) ? inner(node.expression) : node;
// Parentheses show in the tree when they change it. An empty statement in a list, such as the semicolon after a function, does nothing.
function shape(node) {
  return JSON.stringify(node, (key, value) => metadata.has(key) ? undefined : typeof value === 'bigint' ? `${value}n`
    : Array.isArray(value) ? value.filter(item => item?.type !== 'EmptyStatement') : plain(value));
}

function syntaxTree(text, options = {}) {
  return parse(text, { sourceType: 'unambiguous', attachComment: false, createParenthesizedExpressions: true,
    plugins: ts ? [['typescript', { dts: declarationFile }]] : [], ...options });
}

function children(node) {
  return Object.entries(node).filter(([key]) => !metadata.has(key) && key !== 'tokens')
    .flatMap(([key, value]) => (Array.isArray(value) ? value : [value]).map(child => [key, child]))
    .filter(([, child]) => typeof child?.type === 'string');
}

function specialKind(node) {
  if (node.type === 'ImportDeclaration' || node.type === 'TSImportEqualsDeclaration') return 'import';
  return declarationFile || node.declare || node.exportKind === 'type' ||
    ['TSInterfaceDeclaration', 'TSTypeAliasDeclaration', 'TSTypeAnnotation', 'TSDeclareFunction',
      'TSTypeParameterDeclaration', 'TSTypeParameterInstantiation'].includes(node.type) ||
    (node.type === 'ExportNamedDeclaration' && ['TSInterfaceDeclaration', 'TSTypeAliasDeclaration'].includes(node.declaration?.type))
    ? 'type' : null;
}

function inspect(text) {
  const tree = syntaxTree(text, { tokens: true });
  const special = [];
  const statements = [];
  const values = new Set();
  const kinds = {}; // what a block belongs to, by where it begins
  const empty = []; // `[]` and `{}` as values have only brackets, and still are code
  (function walk(node, parent) {
    const kind = specialKind(node);
    if (kind) {
      special.push([node.start, node.end, kind]);
      return;
    }
    if (/Statement$|Declaration$/.test(node.type) && node.type !== 'BlockStatement') {
      statements.push([node.loc.start.line, node.loc.end.line, node.type]);
    }
    if (/^(Object|Array)Expression$/.test(node.type)) values.add(node.start);
    if (node.type === 'BlockStatement') kinds[node.start] = /Function|Method/.test(parent.type) ? 'function' : parent.type;
    if (node.elements?.length === 0 || (node.type === 'ObjectExpression' && !node.properties.length)) empty.push(node.loc.start.line);
    children(node).forEach(([, child]) => walk(child, node));
  })(tree.program, tree);
  const lines = {};
  const marks = new Set(); // every line with a token, also one with only brackets
  for (const token of tree.tokens) {
    if (!token.type.label || token.type.label === 'eof') continue;
    const bracket = ['{', '}', '(', ')', '[', ']', ',', ';'].includes(token.type.label);
    const kind = special.find(([start, end]) => start <= token.start && token.end <= end)?.[2] ?? 'code';
    for (let line = token.loc.start.line; line <= token.loc.end.line; line++) {
      marks.add(line);
      if (!bracket && lines[line] !== 'code') lines[line] = kind;
    }
  }
  for (const line of empty) lines[line] = 'code';
  const pairs = []; // of brackets, each end with its line and its number on that line
  const open = [];
  const seen = {};
  for (const token of tree.tokens) {
    const label = token.type.label;
    const line = token.loc.start.line;
    if (!['{', '${', '(', '[', '}', ')', ']'].includes(label)) continue;
    const end = { line, label, value: values.has(token.start), kind: kinds[token.start], index: seen[line] = (seen[line] ?? 0) + 1 };
    if (['}', ')', ']'].includes(label)) pairs.push({ open: open.pop(), close: end });
    else open.push(end);
  }
  return { shape: shape(tree.program), lines, statements, marks, pairs };
}

function refuse(message) {
  console.error(`${input.path}: ${message}`);
  process.exit(1);
}

// Stryker reads each file as a module. Node also takes some CommonJS that no module can have.
function strykerReads(failure) {
  try {
    syntaxTree(input.head, { sourceType: 'module' });
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    const reason = error.message.split('\n')[0];
    try {
      syntaxTree(input.head, { sourceType: 'script', allowReturnOutsideFunction: true });
    } catch {
      refuse(reason);
    }
    refuse(`StrykerJS cannot read this CommonJS syntax: ${reason}. Write it in another way, or exclude the path with a reason`);
  }
  if (failure) throw failure;
}

// The counters. A unit is a part of the code that can be skipped although the code around it runs. Each unit gets a counter
// where it begins. The counter writes at once, so it also counts in a process that a signal ends later.
function probe(text, wanted) {
  const tree = syntaxTree(text, { tokens: true });
  const firstWord = {}; // after the operators of the line
  for (const token of tree.tokens) {
    if (token.type.label && token.type.label !== 'eof' && !['in', 'instanceof'].includes(token.type.label) &&
        /[\p{L}\p{N}_$"'`[{]/u.test(text.slice(token.start, token.end))) {
      firstWord[token.loc.start.line] ??= token.start;
    }
  }
  for (const token of tree.tokens) { // a line with only operators, and the later lines of a template
    if (token.type.label === 'eof') continue;
    for (let line = token.loc.start.line; line <= token.loc.end.line; line++) firstWord[line] ??= token.start;
  }
  // Node reads the names in this list from the source text, so its entries stay as they are.
  const named = node => node.type === 'AssignmentExpression' && /^(module\s*\.\s*)?exports$/.test(text.slice(node.left.start, node.left.end));
  const units = [];
  const unit = (node, kind, at = node.start, end = node.end, line = node.loc.start.line) => units.push({ line, kind, at, end, from: node.start, to: node.end });
  // In these places a function or class without a name takes the name of its variable, and a counter around it would change that.
  // The body of a function has its own counter. A class has none, so there its line counts as not run.
  const wrap = (node, parent) => {
    const names = /^(VariableDeclarator|ObjectProperty|Assignment(Expression|Pattern)|Class(Private|Accessor)?Property)$/.test(parent.type);
    const type = names && inner(node).type;
    if (type === 'ClassExpression' && /^(\|\||&&|\?\?)=$/.test(parent.operator ?? '||=')) {
      if (!/^(VariableDeclarator|Class)/.test(parent.type)) unit(node, 'never');
    } else if (!/^(Function|ArrowFunction|Class)Expression$/.test(type)) unit(node, 'expression');
  };
  const entry = (block, owner = block) => {
    const last = block.directives?.at(-1);
    unit(owner, 'statement', last ? last.end : block.start + 1);
  };
  // `a?.b` can skip the rest of its chain, with the arguments, and in `a().b` the call can throw. A line that begins with a later
  // part of a chain needs its own counter.
  const optional = node => {
    const call = !/Member/.test(node.type);
    const before = call ? node.typeArguments ?? node.typeParameters ?? node.callee : node.object;
    const first = tree.tokens.find(token => token.type.label && token.start >= (call ? node.callee : before).end);
    const begins = place => firstWord[text.slice(0, place).split('\n').length] === place;
    if (call) {
      const open = tree.tokens.find(token => token.type.label === '(' && token.start >= before.end);
      if (/Call/.test(node.type) && node.callee.type !== 'Import' && begins(first.start)) units.push({ line: first.loc.start.line, kind: node.arguments.length ? 'call,' : 'call', at: open.end, end: open.end, from: first.start, to: open.end });
      // Not a part of its own line, but around the lines in it.
      for (const child of node.arguments) if (child.type !== 'SpreadElement') unit(child, 'expression', child.start, child.end, 0);
    } else if (node.computed) {
      unit(node.property, 'expression', node.property.start, node.property.end, begins(first.start) ? first.loc.start.line : 0);
    } else if (begins(node.property.start) || begins(first.start)) {
      const line = begins(node.property.start) ? node.property.loc.start.line : first.loc.start.line;
      // No counter can stand before a private name, so its line counts as not run.
      units.push({ line, kind: node.property.type === 'PrivateName' ? 'never' : 'property', at: node.property.start, end: node.property.end,
        from: first.start, to: node.property.end, name: node.property.name, dot: first.type.label === '.' ? first.start : null });
    }
  };
  const fieldUnit = (node, body) => {
    const { key, value, loc } = node;
    // Nothing outside the class can see a private field, so one before this field can count when an object gets its fields.
    // A parent class can return the same object twice, and a second private field on it is an error. So there the value counts.
    // A TypeScript field without a value can be only a type, and a value would change that.
    if (node.static || !owners.get(body)?.superClass || (ts && !value)) {
      unit(node, node.static ? 'static field' : 'field');
    } else if (!value) {
      const at = node.computed ? tree.tokens.find(token => token.type.label === ']' && token.start >= key.end).end : key.end;
      units.push({ line: loc.start.line, kind: 'value', at, from: node.start, to: node.end });
    } else if (!/^(Function|ArrowFunction|Class)Expression$/.test(inner(value).type)) {
      unit(value, 'expression', value.start, value.end, loc.start.line);
    } else {
      const name = key.type === 'PrivateName' ? `#${key.id.name}` : key.name ?? key.value;
      units.push({ line: loc.start.line, kind: node.computed ? 'never' : 'named', at: value.start, end: value.end, from: node.start, to: node.end, name: String(name) });
    }
  };
  const owners = new Map(); // the class of each class body
  const lists = { Program: 'body', BlockStatement: 'body', StaticBlock: 'body', SwitchCase: 'consequent' };
  const values = { CallExpression: 'arguments', OptionalCallExpression: 'arguments', NewExpression: 'arguments', ArrayExpression: 'elements',
    AssignmentExpression: 'right', VariableDeclarator: 'init', ReturnStatement: 'argument', BinaryExpression: 'right',
    SequenceExpression: 'expressions', TemplateLiteral: 'expressions', SpreadElement: 'argument', ThrowStatement: 'argument', AwaitExpression: 'argument' };
  (function walk(node, parent) {
    if (specialKind(node)) return;
    if (node.type === 'ClassBody') owners.set(node, parent);
    const isFunction = /Function|ObjectMethod|Class(Private)?Method/.test(node.type) && node.body;
    if (isFunction) {
      if (node.body.type === 'BlockStatement') entry(node.body, node);
      else unit(node.body, 'expression', node.body.start, node.body.end, node.loc.start.line);
      if (node.body.loc.start.line !== node.loc.start.line) {
        if (node.body.type === 'BlockStatement') entry(node.body);
        else unit(node.body, 'expression');
      }
    } else if (node.type === 'BlockStatement' && !/Function|Method/.test(parent.type)) {
      entry(node);
    }
    if (node.type === 'CatchClause') entry(node.body, node);
    if (/^(Optional(Member|Call)|Call|New)Expression$/.test(node.type) || (node.type === 'MemberExpression' &&
      node.object.type !== 'Super' && !/^(module|exports)$/.test(node.object.name))) optional(node);
    const isField = /^Class(Private|Accessor)?Property$/.test(node.type) && !node.abstract;
    if (isField) fieldUnit(node, parent);
    // A computed key runs with the object or the class, not with the method.
    if ((isFunction || isField) && node.computed) {
      const line = node.key.loc.start.line;
      unit(node.key, 'expression', node.key.start, node.key.end, node.key.start <= firstWord[line] && firstWord[line] < node.key.end ? line : 0);
    }
    // The text after `${...}` is reached when that value is known. A tag gets all of its text together, after the last value.
    if (node.type === 'TemplateLiteral') {
      node.quasis.slice(1).forEach((text, index) => {
        const value = parent.type === 'TaggedTemplateExpression' ? node.expressions.at(-1) : node.expressions[index];
        units.push({ line: 0, kind: 'after', at: value.start, end: value.end, from: text.start - 1, to: text.end + 1 });
      });
    }
    if (node.type === 'SwitchCase' && node.consequent.length) unit(node, 'statement', node.consequent[0].start);
    // The variables of `for (... of ...)` get a value for each item, so the lines in them count in the body.
    if (/^For(In|Of)Statement$/.test(node.type)) {
      const { left, body } = node;
      units.push({ line: 0, from: left.start, to: left.end, ...body.type === 'BlockStatement'
        ? { kind: 'statement', at: body.start + 1 } : { kind: 'branch', at: body.start, end: body.end } });
    }
    // The case before can fall through, and then this value is never compared.
    if (node.type === 'SwitchCase' && node.test) wrap(node.test, node);
    for (const [key, child] of children(node)) {
      const declared = child.type.startsWith('Export') ? child.declaration ?? child : child;
      if (lists[node.type] === key) {
        // A function declaration works wherever it stands, also after a return.
        if (!/^(FunctionDeclaration|EmptyStatement)$/.test(declared.type)) unit(child, 'statement');
        // The names in `const { a, b } = value()` have a value only after the whole statement.
        const patterns = declared.type === 'VariableDeclaration' ? declared.declarations.map(row => row.id)
          : declared.type === 'ExpressionStatement' && plain(declared.expression).type === 'AssignmentExpression' ? [plain(declared.expression).left] : [];
        // The entries of `module.exports = {...}` stay as they are, so they count there too.
        if (declared.type === 'ExpressionStatement') {
          for (let row = plain(declared.expression); row.type === 'AssignmentExpression'; row = plain(row.right)) if (named(row)) patterns.push(plain(row.right));
        }
        for (const row of patterns) if (/Pattern$|ObjectExpression$/.test(row.type)) units.push({ line: 0, kind: 'statement', at: child.end, from: row.start, to: row.end });
      } else if (/Statement$/.test(node.type) && ['consequent', 'alternate', 'body'].includes(key) && node.type !== 'LabeledStatement') {
        if (!/^(BlockStatement|FunctionDeclaration)$/.test(child.type)) unit(child, 'branch');
      } else if ((node.type === 'ConditionalExpression' && key !== 'test') || (node.type === 'LogicalExpression' && key === 'right') ||
          (node.type === 'AssignmentExpression' && key === 'right' && /^(\|\||&&|\?\?)=$/.test(node.operator)) ||
          (node.type === 'ForStatement' && key !== 'init') || (node.type === 'DoWhileStatement' && key === 'test') ||
          (node.type === 'OptionalMemberExpression' && key === 'property' && node.computed) ||
          (node.type === 'AssignmentPattern' && key === 'right') || (/^Class(Private|Accessor)?Property$/.test(node.type) && key === 'value')) {
        wrap(child, node);
      } else if ((values[node.type] === key || (key === 'value' && node.computed && parent.type === 'ObjectExpression')) && child.type !== 'SpreadElement' && child.start <= firstWord[child.loc.start.line] && firstWord[child.loc.start.line] < child.end) {
        wrap(child, node);
      } else if (node.type === 'VariableDeclarator' && key === 'init' && firstWord[node.loc.start.line] === node.start) {
        // The name begins the line, and an earlier variable can throw.
        if (!/^(Function|ArrowFunction|Class)Expression$/.test(inner(child).type)) unit(child, 'expression', child.start, child.end, node.loc.start.line);
        else if (node !== parent.declarations[0]) units.push({ line: node.loc.start.line, kind: 'named', at: child.start, end: child.end, from: node.start, to: node.end, name: node.id.name });
      } else if (node.type === 'ObjectExpression' && child.type === 'ObjectProperty' && lists.exported !== node) {
        // An earlier entry can throw. A spread of null adds nothing to the object.
        unit(child, 'entry', child.start, child.end, firstWord[child.loc.start.line] === child.start ? child.loc.start.line : 0);
      }
      if (named(node) && key === 'right' && child.type === 'ObjectExpression') lists.exported = child;
      walk(child, node);
    }
  })(tree.program, tree);
  // For a directive, a hashbang and anything else that no smaller part holds: the file itself was loaded.
  const { directives, body } = tree.program;
  const loaded = { line: 0, kind: 'statement', at: directives.at(-1)?.end ?? body[0]?.start ?? text.length };
  const chosen = new Map();
  const lines = {};
  for (const line of wanted) {
    // Every part that begins on the line must run. Without one, the innermost part around its first word decides.
    let own = units.filter(row => row.line === line);
    if (!own.length) {
      const place = firstWord[line];
      own = units.filter(row => row.from <= place && place < row.to).sort((a, b) => (a.to - a.from) - (b.to - b.from)).slice(0, 1);
      if (!own.length) own = [loaded];
    }
    lines[line] = own.map(row => {
      const name = `${row.kind} ${row.at}`;
      if (!chosen.has(name)) chosen.set(name, { ...row, id: chosen.size });
      return chosen.get(name).id;
    });
  }
  const edits = [];
  let field = '#__sfField';
  while (text.includes(field)) field += '_';
  // The consumer code can have its own variable with this name. An indirect eval does not see it.
  const world = /\bglobalThis\b(?!\s*[.[?])/.test(text) ? '(0,eval)("globalThis")' : 'globalThis';
  for (const { id, kind, at, end, name, dot } of chosen.values()) {
    const mark = JSON.stringify(`${input.number}:${id}\n`);
    // counters.cjs gives the first way. The second one is for a process that a test starts with other Node options. With Node's
    // permission model it cannot write, and the line counts as not run.
    const count = `(${world}.__sfRan??={})[${JSON.stringify(`${input.number}:${id}`)}]??=(${world}.__sfCount??` +
      `(line=>{const p=${world}.process;if(p&&!p.permission)p.getBuiltinModule('node:fs').appendFileSync('/ran/lines',line)}))(${mark})??1`;
    if (kind === 'statement') edits.push([at, 1, 0, `;${count};`]);
    else if (kind === 'branch') edits.push([at, 1, -end, `{${count};`], [end, 0, -at, '}']);
    else if (kind === 'property') {
      if (dot !== null) edits.push([dot, 1, 0, '', 1]);
      edits.push([at, 1, 0, `[(${count},${JSON.stringify(name)})]`, end - at]);
    } else if (kind.endsWith('field')) edits.push([at, 1, -end, `${kind.slice(0, -5)}${field}${id}=(${count},void 0);`]);
    else if (kind === 'value') edits.push([at, 1, 0, `=(${count},void 0);`]);
    else if (kind === 'named') edits.push([at, 1, -end, `(${count},{[${JSON.stringify(name)}]:`], [end, 0, -at, `}[${JSON.stringify(name)}])`]);
    else if (kind === 'after') edits.push([at, 1, -end, `(value=>(${count},value))((`], [end, 0, -at, '))']);
    else if (kind.startsWith('call')) edits.push([at, 0.5, 0, `...(${count},[])${kind.slice(4)}`]);
    else if (kind === 'entry') edits.push([at, 1, -end, `...(${count},null),`]);
    else if (kind === 'expression') edits.push([at, 1, -end, `(${count},`], [end, 0, -at, ')']);
  }
  // At one place, close the inner parts first, and open the outer ones first.
  edits.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);
  let source = '';
  let from = 0;
  for (const [at, , , addition, gone = 0] of edits) {
    source += text.slice(from, at) + addition;
    from = at + gone;
  }
  source += text.slice(from);
  syntaxTree(source);
  return { source, lines };
}

if (input.probe) {
  process.stdout.write(JSON.stringify(probe(input.head, input.probe)));
  process.exit(0);
}

let old, head;
try {
  head = inspect(input.head);
} catch (error) {
  if (!(error instanceof SyntaxError)) throw error;
  strykerReads(error);
}
strykerReads();
try {
  old = inspect(input.base);
} catch (error) {
  // This change can be the repair. Nothing of the old file can be compared, so all of it counts as code.
  if (!(error instanceof SyntaxError)) throw error;
  const lines = Object.fromEntries(input.base.split('\n').flatMap((text, index) => text.trim() ? [[index + 1, 'code']] : []));
  old = { shape: null, lines, statements: [], marks: new Set(Object.keys(lines).map(Number)) };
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
const oldLines = input.base.split('\n');
// The new text with some hunks taken back. From the last one to the first, so that the line numbers stay right.
function without(hunks) {
  const lines = input.head.split('\n');
  for (const [base, oldCount, start, count] of [...hunks].sort((a, b) => b[2] - a[2])) {
    const from = oldCount ? base - 1 : base;
    lines.splice(count ? start - 1 : start, count, ...oldLines.slice(from, from + oldCount));
  }
  return lines.join('\n');
}
function shapeWithout(hunks) {
  try {
    return shape(syntaxTree(without(hunks)).program);
  } catch (error) {
    if (error instanceof SyntaxError) return null; // Related hunks may only parse together.
    throw error;
  }
}
const span = (first, size) => Array.from({ length: size }, (_, index) => first + index);

// In a mixed diff, a layout hunk beside a real change also has to disappear from the plan. Take such hunks back one after
// another. Two of them can hide each other, so each is judged on the text without the ones before it.
const layout = [];
if (input.hunks.length > 1 && head.shape !== old.shape && old.shape !== null) {
  for (const hunk of [...input.hunks].reverse()) {
    if (shapeWithout([...layout, hunk]) === head.shape) layout.push(hunk);
    else if (runtime !== null) {
      let same = false;
      try { same = runtime === runtimeShape(without([hunk])); } catch (error) { if (!(error instanceof SyntaxError)) throw error; }
      for (const line of same ? span(hunk[2], hunk[3]) : []) if (head.lines[line] === 'code') head.lines[line] = 'type';
    }
  }
}
const hunks = input.hunks.filter(hunk => !layout.includes(hunk));

// A block comment can switch lines off or on that the diff does not name.
const hidden = [];
const revealed = [];
const kept = new Map(); // the unchanged lines, old number to new number
let before = 1;
let after = 1;
for (const [base, oldCount, start, count] of [...input.hunks, [oldLines.length + 1, 1, input.head.split('\n').length + 1, 1]]) {
  for (const end = oldCount ? base : base + 1; before < end; before++, after++) {
    kept.set(before, after);
    if (old.marks.has(before) && !head.marks.has(after)) hidden.push([before, after]);
    if (!old.marks.has(before) && head.marks.has(after)) revealed.push(after);
  }
  before += oldCount;
  after = count ? start + count : start + 1;
}

const removed = [];
const oldKinds = {};
for (const [base, oldCount, start, count] of hunks) {
  for (const line of span(base, oldCount)) if (old.lines[line]) oldKinds[line] = old.lines[line];
  const replacements = head.statements.filter(([s, e]) => start <= s && e < start + count);
  for (const [first, last, type] of old.statements) {
    if (first < base || last >= base + oldCount) continue;
    const match = replacements.findIndex(([, , kind]) => kind === type);
    if (match < 0) removed.push([first, last]);
    else replacements.splice(match, 1);
  }
}

// A hunk with only brackets or semicolons shows no code, but can change what the code around it does. One that parses without
// its hunk is a change of its own. The bracket of a new `if` does not parse without that `if`.
const silent = hunks.filter(([base, oldCount, start, count]) =>
  !span(start, count).some(line => head.lines[line]) && !span(base, oldCount).some(line => old.lines[line]));
const alone = row => { const found = shapeWithout([row]); return old.shape === null || (found !== null && found !== head.shape); };
const moved = new Map(); // by the line in the new file
if (!onlyTypes) {
  for (const hunk of silent) if (alone(hunk)) moved.set(hunk[2], hunk);
}
if (!onlyTypes && old.shape !== null) {
  // Beside other code in one hunk, compare the lines with only brackets in their order.
  const bare = (first, size, side) => span(first, size).filter(line => side.marks.has(line) && !side.lines[line]);
  for (const [base, oldCount, start, count] of hunks) {
    const was = bare(base, oldCount, old);
    bare(start, count, head).forEach((line, index) => {
      const row = [was[index], 1, line, 1];
      if (was[index] && oldLines[was[index] - 1].trim() !== input.head.split('\n')[line - 1].trim() && alone(row)) moved.set(line, row);
    });
  }
  // Each block must still hold the same unchanged code. A block whose first line changed is compared with the blocks of its kind that
  // begin in the same hunk: in their order when there are as many as before, and otherwise one of them must fit. Code that left a block is no surprise when a new block after its start holds it
  // now, such as a new function, and the reverse for code that came in. The first line of such a block shows code. For an item
  // of a list, code in its hunk is enough.
  const hunkOf = side => new Map(input.hunks.flatMap(([base, oldCount, start, count], index) =>
    (side === old ? span(base, oldCount) : span(start, count)).map(line => [line, index])));
  const oldHunk = hunkOf(old);
  const newHunk = hunkOf(head);
  const shown = (side, hunk) => { const lines = new Set([...hunk].filter(([line]) => side.lines[line] === 'code').map(([, index]) => index));
    return side.pairs.filter(({ open }) => hunk.has(open.line) && (side.lines[open.line] === 'code' || (open.value && lines.has(hunk.get(open.line))))); };
  const fresh = shown(head, newHunk);
  const gone = shown(old, oldHunk);
  const code = [...kept].filter(([from, to]) => old.lines[from] === 'code' && head.lines[to] === 'code');
  const holds = (pair, line) => pair.open.line < line && line < pair.close.line;
  const later = (pair, than) => pair.open.line > than.open.line || (pair.open.line === than.open.line && pair.open.index > than.open.index);
  for (const was of old.pairs) {
    const place = kept.get(was.open.line);
    let others = head.pairs.filter(({ open }) => place && open.line === place && open.index === was.open.index);
    if (!place) {
      const beside = (side, hunk, same) => side.pairs.filter(({ open }) => hunk.has(open.line) && hunk.get(open.line) === oldHunk.get(was.open.line) &&
        open.label === was.open.label && open.value === was.open.value && (!same || open.kind === was.open.kind))
        .sort((a, b) => a.open.line - b.open.line || a.open.index - b.open.index);
      others = beside(head, newHunk, true);
      const before = beside(old, oldHunk, true);
      if (!others.length) others = beside(head, newHunk, false);
      else if (was.open.kind && others.length === before.length) others = [others[before.indexOf(was)]];
    }
    const fits = is => !code.some(([from, to]) => holds(was, from) ? !holds(is, to) && !fresh.some(pair => later(pair, is) && holds(pair, to))
      : holds(is, to) && !gone.some(pair => later(pair, was) && holds(pair, from)));
    if (!others.length || others.some(fits)) continue;
    const { close } = others.at(-1);
    moved.set(close.line, [was.close.line, 1, close.line, 1]);
  }
}
const brackets = [...moved.values()].filter(([base, oldCount, start, count]) => span(start, count).some(line => head.marks.has(line)) ||
  span(base, oldCount).some(line => old.marks.has(line)) || !(hidden.length || revealed.length));
process.stdout.write(JSON.stringify({ same: old.shape === head.shape, onlyTypes, lines: head.lines, hunks, oldKinds, removed,
  hidden: hidden.map(([line, place]) => [line, place, old.lines[line] ?? null]), revealed, marks: [...head.marks], brackets }));
