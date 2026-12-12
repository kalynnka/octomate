import type { SyntaxNode } from '@lezer/common'
import { parser as javascript } from '@lezer/javascript'
import { parser as python } from '@lezer/python'

export type DocumentSymbol = {
  name: string
  kind: 'class' | 'function' | 'method' | 'interface' | 'type' | 'enum' | 'variable' | 'field'
    | 'object' | 'array' | 'string' | 'number' | 'boolean' | 'null'
  detail?: string
  line: number
  end: number
  depth: number
}

const typescript = javascript.configure({ dialect: 'ts' })
const tsx = javascript.configure({ dialect: 'ts jsx' })
const jsx = javascript.configure({ dialect: 'jsx' })
const json = javascript.configure({ top: 'SingleExpression' })

function jsonSymbols(text: string, lineAt: (position: number) => number): DocumentSymbol[] {
  const symbols: DocumentSymbol[] = []
  const containers: number[] = []
  const kinds = new Map<string, DocumentSymbol['kind']>([
    ['ObjectExpression', 'object'], ['ArrayExpression', 'array'], ['String', 'string'],
    ['Number', 'number'], ['UnaryExpression', 'number'], ['BooleanLiteral', 'boolean'], ['null', 'null'],
  ])
  const label = (node: SyntaxNode) => text.slice(node.from, node.to).replace(/^"|"$/g, '')
  json.parse(text).iterate({
    enter(ref) {
      const depth = containers.length - 1
      if (ref.name === 'ObjectExpression' || ref.name === 'ArrayExpression') containers.push(0)
      if (!ref.type.is('Expression') || depth < 0) return
      const node = ref.node
      const parent = node.parent
      const kind = kinds.get(node.name)
      if (!kind || !parent) return
      const key = parent.name === 'Property' ? parent.getChild('String') : null
      if (parent.name !== 'ArrayExpression' && (!key || key.from === node.from)) return
      symbols.push({
        name: key ? label(key) : String(containers[depth]++),
        kind, depth, line: lineAt(key?.from ?? node.from), end: lineAt(node.to - 1),
        detail: kind === 'array' || kind === 'object' ? undefined : label(node).slice(0, 120),
      })
    },
    leave(ref) {
      if (ref.name === 'ObjectExpression' || ref.name === 'ArrayExpression') containers.pop()
    },
  })
  return symbols
}

function declaration(node: SyntaxNode, parent?: DocumentSymbol): [DocumentSymbol['kind'], SyntaxNode | null, number?] | undefined {
  switch (node.name) {
    case 'ClassDeclaration': return ['class', node.getChild('VariableDefinition')]
    case 'ClassDefinition': return ['class', node.getChild('VariableName')]
    case 'InterfaceDeclaration': return ['interface', node.getChild('TypeDefinition')]
    case 'TypeAliasDeclaration': return ['type', node.getChild('TypeDefinition')]
    case 'EnumDeclaration': return ['enum', node.getChild('TypeDefinition')]
    case 'FunctionDeclaration': return ['function', node.getChild('VariableDefinition')]
    case 'FunctionDefinition': return [parent?.kind === 'class' ? 'method' : 'function', node.getChild('VariableName')]
    case 'MethodDeclaration':
    case 'MethodType': return ['method', node.getChild('PropertyDefinition') ?? node.getChild('PrivatePropertyDefinition')]
    case 'PropertyDeclaration':
    case 'PropertyType': return ['field', node.getChild('PropertyDefinition') ?? node.getChild('PrivatePropertyDefinition')]
    case 'VariableDefinition': {
      if (node.parent?.name !== 'VariableDeclaration') return
      const next = node.nextSibling
      const equals = next?.name === 'TypeAnnotation' ? next.nextSibling : next
      const value = equals?.name === 'Equals' ? equals.nextSibling : null
      if (value?.name === 'ArrowFunction' || value?.name === 'FunctionExpression') return ['function', node, value.to]
      if (!parent) return ['variable', node, value?.to]
      break
    }
    case 'AssignStatement':
      if (node.firstChild?.name === 'VariableName' && (!parent || parent.kind === 'class')) return [parent ? 'field' : 'variable', node.firstChild]
  }
}

export function documentSymbols(name: string, rows: string[]): DocumentSymbol[] {
  const extension = name.split('.').at(-1)!.toLowerCase()
  const parser = extension.startsWith('py') ? python : extension === 'tsx' ? tsx
    : extension.endsWith('ts') ? typescript : jsx
  const text = rows.join('\n')
  let offset = 0
  const starts = rows.map(row => {
    const start = offset
    offset += row.length + 1
    return start
  })
  const lineAt = (position: number) => {
    let low = 0
    let high = starts.length
    while (low < high) {
      const middle = (low + high) >>> 1
      if (starts[middle] <= position) low = middle + 1
      else high = middle
    }
    return low
  }
  if (extension === 'json' || extension === 'jsonc') return jsonSymbols(text, lineAt)
  const symbols: DocumentSymbol[] = []
  const stack: { symbol: DocumentSymbol; to: number }[] = []
  parser.parse(text).iterate({
    enter(ref) {
      if (ref.type.isAnonymous) return
      while (stack.length && stack.at(-1)!.to <= ref.from) stack.pop()
      const result = declaration(ref.node, stack.at(-1)?.symbol)
      if (!result || !result[1] || result[1].from === result[1].to) return
      const [kind, id, to = ref.to] = result
      const symbol = { name: text.slice(id.from, id.to), kind, line: lineAt(id.from), end: lineAt(to - 1), depth: stack.length }
      symbols.push(symbol)
      stack.push({ symbol, to })
    },
  })
  return symbols
}
