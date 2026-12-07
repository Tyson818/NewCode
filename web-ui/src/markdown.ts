// 受限 Markdown 子集，只产生固定类型节点。未识别的语法保留为文本。
export type Inline = { kind: 'text' | 'code' | 'strong' | 'em' | 'link'; text: string; href?: string }
export type Block =
  | { kind: 'code'; text: string; language: string }
  | { kind: 'plain' | 'paragraph' | 'heading' | 'quote'; text: string; level?: number }
  | { kind: 'list'; ordered: boolean; items: string[] }

export function safeMarkdownUrl(raw: string): string | undefined {
  if (!/^https?:\/\//i.test(raw) || /[\s\u0000-\u001f\u007f\\]/.test(raw)) return
  try {
    const url = new URL(raw)
    if (url.hostname && !url.username && !url.password) return url.href
  } catch { /* 无效 URL 保留为文本。 */ }
}

export function parseInline(source: string): Inline[] {
  const nodes: Inline[] = []
  const tokens = /`([^`\n]{1,2048})`|(!?)\[([^\[\]\n]{0,512})\]\(([^()\n]{0,2048})\)|\*\*([^*\n]{1,512})\*\*|\*([^*\n]{1,512})\*/g
  let end = 0
  for (const match of source.matchAll(tokens)) {
    if (match.index > end) nodes.push({ kind: 'text', text: source.slice(end, match.index) })
    const [, code, image, label, target, strong, em] = match
    if (code !== undefined) nodes.push({ kind: 'code', text: code })
    else if (image === '!') nodes.push({ kind: 'text', text: label })
    else if (label !== undefined) {
      const href = safeMarkdownUrl(target)
      nodes.push(href ? { kind: 'link', text: label || href, href } : { kind: 'text', text: label })
    } else if (strong !== undefined) nodes.push({ kind: 'strong', text: strong })
    else nodes.push({ kind: 'em', text: em })
    end = match.index + match[0].length
  }
  if (end < source.length) nodes.push({ kind: 'text', text: source.slice(end) })
  return nodes
}

export function parseMarkdown(source: string): Block[] {
  if (source.length > 64_000) return [{ kind: 'plain', text: source }]
  const lines = source.split(/\r?\n/)
  const blocks: Block[] = []
  const fence = /^ {0,3}(`{3,}|~{3,})\s*([\w+-]{0,24})\s*$/
  const heading = /^ {0,3}(#{1,6})\s+(.+)$/
  const quote = /^ {0,3}>\s?(.*)$/
  const list = /^ {0,3}([-+*]|\d{1,9}\.)\s+(.+)$/
  for (let i = 0; i < lines.length;) {
    const line = lines[i++]
    if (!line.trim()) continue
    const marker = line.match(fence)
    const title = line.match(heading)
    const quoted = line.match(quote)
    const bullet = line.match(list)
    if (marker) {
      const close = new RegExp('^ {0,3}' + marker[1][0] + '{' + marker[1].length + ',}\\s*$')
      const start = i
      while (i < lines.length && !close.test(lines[i])) i++
      if (i === lines.length) blocks.push({ kind: 'plain', text: lines.slice(start - 1).join('\n') })
      else blocks.push({ kind: 'code', text: lines.slice(start, i++).join('\n'), language: marker[2] })
    } else if (title) blocks.push({ kind: 'heading', text: title[2], level: title[1].length })
    else if (quoted) {
      const body = [quoted[1]]
      while (i < lines.length && quote.test(lines[i])) body.push(lines[i++].match(quote)![1])
      blocks.push({ kind: 'quote', text: body.join('\n') })
    } else if (bullet) {
      const ordered = bullet[1].endsWith('.')
      const items = [bullet[2]]
      while (i < lines.length) {
        const next = lines[i].match(list)
        if (!next || next[1].endsWith('.') !== ordered) break
        items.push(next[2]); i++
      }
      blocks.push({ kind: 'list', ordered, items })
    } else {
      const body = [line]
      while (i < lines.length && lines[i].trim() && ![fence, heading, quote, list].some(pattern => pattern.test(lines[i]))) body.push(lines[i++])
      blocks.push({ kind: 'paragraph', text: body.join('\n') })
    }
  }
  return blocks
}
