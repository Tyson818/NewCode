import { describe, expect, it } from 'vitest'
import { createSSRApp, h, defineComponent, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { parseMarkdown, safeMarkdownUrl } from './markdown'
import MarkdownMessage from './components/MarkdownMessage.vue'
import ChatTranscript from './components/ChatTranscript.vue'

function render(component: Component, props: Record<string, unknown>) {
  const app = createSSRApp({ render: () => h(component, props) })
  app.component('ElButton', defineComponent({ template: '<button><slot /></button>' }))
  return renderToString(app)
}

describe('安全 Markdown', () => {
  it('渲染标题、列表、引用、围栏代码和复制控件', async () => {
    const content = '# 示例\n\n- **加粗**\n- *强调*\n\n> 引用\n\n```ts\n  const x = "<tag>"\n```'
    const html = (await render(MarkdownMessage, { content })).replace(/<!--.*?-->/g, '')
    expect(html).toContain('<h1>示例</h1>')
    expect(html).toContain('<ul>')
    expect(html).toContain('<strong>加粗</strong>')
    expect(html).toContain('<em>强调</em>')
    expect(html).toContain('<blockquote>引用</blockquote>')
    expect(html).toContain('  const x = &quot;&lt;tag&gt;&quot;')
    expect(html).toContain('复制代码')
    expect(parseMarkdown(content).at(-1)).toEqual({ kind: 'code', text: '  const x = "<tag>"', language: 'ts' })
  })

  it('HTML 和图片只展示为文字，危险协议不产生链接', async () => {
    const html = await render(MarkdownMessage, { content: [
      '<script>alert(1)</script>', '<img src=https://example.com/tracker onerror=alert(1)>',
      '![替代文字](https://example.com/remote.png)', '[危险](javascript:alert)', '[数据](data:text/html,test)',
      '[协议相对](//example.com)', '[正常](https://example.com/path)',
    ].join('\n\n') })
    expect(html).toContain('&lt;script&gt;')
    expect(html).toContain('替代文字')
    expect(html).not.toMatch(/<(script|img)\b|remote\.png|href="javascript:|href="data:|href="\/\//)
    expect(html.match(/<a /g)).toHaveLength(1)
    expect(html).toContain('rel="noopener noreferrer"')
    for (const url of ['https://user:pass@example.com', 'https://exa\tmple.com', '/local', 'https:\\evil.example']) {
      expect(safeMarkdownUrl(url)).toBeUndefined()
    }
  })

  it('未闭合围栏回退纯文本，流式草稿不解析 Markdown', async () => {
    const unfinished = '```js\n[link](https://example.com)'
    expect(parseMarkdown(unfinished)).toEqual([{ kind: 'plain', text: unfinished }])
    const html = await render(ChatTranscript, { sessionId: 's', historyTruncated: true, chat: [
      { id: 'draft', role: 'assistant', content: '**流式草稿**', pending: true },
      { id: 'final', role: 'assistant', content: '**最终文字**' },
      { id: 'preview', role: 'assistant', content: '**历史预览**', previewTruncated: true },
    ] })
    expect(html).toContain('**流式草稿**')
    expect(html).toContain('**历史预览**')
    expect(html.match(/<strong>最终文字<\/strong>/g)).toHaveLength(1)
  })
})
