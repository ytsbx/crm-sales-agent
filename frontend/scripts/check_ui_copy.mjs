import { readFileSync, readdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'
import ts from 'typescript'

const root = fileURLToPath(new URL('../src/', import.meta.url))
const casual = /谁加的|人再挂到|这批人不建客户|你刚才|这张单子|等它传完|搞定|不冒充|你填了|没选客户|还没记录方案/
function scan(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const file = join(dir, entry.name)
    if (entry.isDirectory()) {
      scan(file)
      continue
    }
    if (!/\.tsx?$/.test(file)) continue
    const source = ts.createSourceFile(file, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true)
    function visit(node) {
      if (ts.isStringLiteralLike(node) || ts.isTemplateTail(node) || ts.isJsxText(node)) {
        const value = node.text.trim()
        const reason = value.endsWith('。') ? '移除末尾句号' : value.match(casual)?.[0]
        if (reason) {
          console.error(file, source.getLineAndCharacterOfPosition(node.getStart()).line + 1, reason)
          process.exitCode = 1
        }
      }
      ts.forEachChild(node, visit)
    }
    visit(source)
  }
}
scan(root)
