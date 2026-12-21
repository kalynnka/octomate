import assert from 'node:assert/strict'
import { test } from 'node:test'
import { documentSymbols } from '../src/features/workbench/symbols.ts'

test('JSONC symbols preserve nesting, source ranges and scalar values through comments and trailing commas', () => {
  const rows = ['{', '  // target', '  "compilerOptions": {', '    "lib": ["es2023", "DOM"],',
    '    "strict": true,', '    "paths": {"src/*": ["app/*"]},', '  },', '  "limit": -2,', '}']
  assert.deepEqual(documentSymbols('tsconfig.json', rows).map(s => [s.name, s.kind, s.line, s.end, s.depth, s.detail]), [
    ['compilerOptions', 'object', 3, 7, 0, undefined], ['lib', 'array', 4, 4, 1, undefined],
    ['0', 'string', 4, 4, 2, 'es2023'], ['1', 'string', 4, 4, 2, 'DOM'], ['strict', 'boolean', 5, 5, 1, 'true'],
    ['paths', 'object', 6, 6, 1, undefined], ['src/*', 'array', 6, 6, 2, undefined], ['0', 'string', 6, 6, 3, 'app/*'],
    ['limit', 'number', 8, 8, 0, '-2'],
  ])
})

test('partial JSON arrays keep their indexes across nested values', () => {
  assert.deepEqual(documentSymbols('data.jsonc', ['[null, {"nested": [0, 1]},', ' "last"']).map(s => [s.name, s.depth]),
    [['0', 0], ['1', 0], ['nested', 1], ['0', 2], ['1', 2], ['2', 0]])
})

test('Python symbols include nested definitions and exclude strings and comments', () => {
  const rows = ['# def fake(): pass', 'class Worker:', '    @staticmethod', '    async def run():',
    '        def inner(): pass', '        return "class Ghost:"', '', 'def finish(): pass']
  assert.deepEqual(documentSymbols('main.py', rows), [
    { name: 'Worker', kind: 'class', line: 2, end: 6, depth: 0 },
    { name: 'run', kind: 'method', line: 4, end: 6, depth: 1 },
    { name: 'inner', kind: 'function', line: 5, end: 5, depth: 2 },
    { name: 'finish', kind: 'function', line: 8, end: 8, depth: 0 },
  ])
})

test('TSX symbols preserve scope, repeated names and line numbers across CRLF and Unicode', () => {
  const rows = ['// 你好 👋', 'interface Item {', '  run(): void', '}', 'class Work {', '  run() {}', '}',
    'export const App = () => <p>function fake()</p>', 'type Data = string', 'enum Mode { A }']
  assert.deepEqual(documentSymbols('app.tsx', rows.map(row => row + '\r')).map(s => [s.name, s.kind, s.line, s.depth]), [
    ['Item', 'interface', 2, 0], ['run', 'method', 3, 1], ['Work', 'class', 5, 0], ['run', 'method', 6, 1],
    ['App', 'function', 8, 0], ['Data', 'type', 9, 0], ['Mode', 'enum', 10, 0],
  ])
})

test('declarators use their own initializers and private methods keep their names', () => {
  const symbols = documentSymbols('helpers.ts', ['const a = 2, get = () => a', 'class Box { #read() {} }'])
  assert.deepEqual(symbols.map(s => [s.name, s.kind]), [
    ['a', 'variable'], ['get', 'function'], ['Box', 'class'], ['#read', 'method'],
  ])
})

test('partially loaded files retain open scopes and ignore local variables', () => {
  assert.deepEqual(documentSymbols('service.mjs', ['export function start() {', '  const local = 1', '  return local']), [
    { name: 'start', kind: 'function', line: 1, end: 3, depth: 0 },
  ])
})
