// Check project navigation and the current intent offline. Supports inline Markdown links
// and plain ATX heading anchors, not HTML or reference-style links.
import { readFileSync, lstatSync } from 'node:fs'
import { posix as path } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const entries = ['README.md', 'AGENTS.md']
const required = ['docs/PROJECT.md', 'docs/CONSTITUTION.md']
const intent = 'plans/LAM-mvp/INTENT.md'
const pages = new Map()
const errors = []

function readPage(file) {
  const parts = file.split('/')
  for (let i = 1; i <= parts.length; i++) {
    const info = lstatSync(root + parts.slice(0, i).join('/'))
    if (info.isSymbolicLink() || (i === parts.length && !info.isFile())) {
      throw new Error('Expected a regular document: ' + file)
    }
  }
  const lines = readFileSync(root + file, 'utf8').split(/\r?\n/)
  const anchors = new Set()
  const links = []
  let fence
  let inComment = false
  for (const [index, line] of lines.entries()) {
    const marker = /^ {0,3}(`{3,}|~{3,})/.exec(line)?.[1]
    if (fence) {
      if (marker?.startsWith(fence) && !line.trim().slice(marker.length)) fence = undefined
      continue
    }
    if (marker) {
      fence = marker
      continue
    }
    // Count visible navigation only, including when a comment spans lines.
    let visible = ''
    let rest = line
    while (rest) {
      const marker = inComment ? '-->' : '<!--'
      const at = rest.indexOf(marker)
      if (!inComment) visible += at < 0 ? rest : rest.slice(0, at)
      if (at < 0) break
      if (!inComment) visible += ' ' // Never join link tokens across an HTML comment.
      inComment = !inComment
      rest = rest.slice(at + marker.length)
    }
    if (/^( {4}|\t)/.test(visible)) continue
    const title = /^ {0,3}#{1,6}\s+(.+)/.exec(visible)?.[1]
    if (title) {
      const slug = title.trim().toLowerCase().replace(/[^\p{L}\p{M}\p{N}_ -]/gu, '').replaceAll(' ', '-')
      let id = slug
      for (let n = 1; anchors.has(id); n++) id = slug + '-' + n
      anchors.add(id)
    }
    for (const match of visible.replace(/`[^`]*`/g, '').matchAll(/(?<![!\\])\[([^\[\]]+)\]\(([^)]*)\)/g)) {
      if (!match[1].trim()) continue
      const href = match[2].trim()
      if (/^(https?:\/\/|mailto:)/i.test(href)) continue
      links.push({ href, line: index + 1 })
    }
  }
  if (!anchors.size) errors.push(file + ' needs a heading')
  return { anchors, links }
}

for (const file of [...entries, ...required, intent]) pages.set(file, readPage(file))
for (const [file, page] of pages) {
  const destinations = new Set()
  for (const { href, line } of page.links) {
    const [relative, hash] = href.split(/#(.*)/s)
    const target = relative ? path.join(path.dirname(file), decodeURIComponent(relative)) : file
    const linked = pages.get(target)
    if (!href || href.startsWith('/') || !linked || (hash && !linked.anchors.has(decodeURIComponent(hash)))) {
      errors.push(file + ':' + line + ' invalid local link: ' + href)
      continue
    }
    destinations.add(target)
  }
  if (file === 'docs/PROJECT.md' && !destinations.has(intent)) {
    errors.push(file + ' needs a link to ' + intent)
  }
  if (entries.includes(file)) {
    for (const target of required) {
      if (!destinations.has(target)) errors.push(file + ' needs a link to ' + target)
    }
  }
}
if (errors.length) {
  for (const error of errors) console.error(error)
  process.exitCode = 1
} else {
  console.log('Documentation OK: both entry points link to the project and constitution.')
}
