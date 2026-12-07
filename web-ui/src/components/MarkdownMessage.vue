<script setup lang="ts">
import { computed, h, ref, type FunctionalComponent } from 'vue'
import { parseInline, parseMarkdown } from '../markdown'

const props = defineProps<{ content: string }>()
const blocks = computed(() => parseMarkdown(props.content))
const copyNotice = ref('')
const InlineText: FunctionalComponent<{ text: string }> = ({ text }) => parseInline(text).map(node => {
  if (node.kind === 'link') return h('a', { href: node.href, target: '_blank', rel: 'noopener noreferrer' }, node.text)
  if (node.kind === 'text') return node.text
  return h(node.kind, node.text)
})
InlineText.props = ['text']

async function copyCode(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copyNotice.value = '代码已复制。'
  } catch {
    copyNotice.value = '复制失败，请手动选取代码。'
  }
}
</script>

<template>
  <div class="markdown-message">
    <template v-for="(block, index) in blocks" :key="index">
      <section v-if="block.kind === 'code'" class="code-block">
        <div class="code-toolbar"><span>{{ block.language || '代码' }}</span><el-button text @click="copyCode(block.text)">复制代码</el-button></div>
        <pre tabindex="0"><code>{{ block.text }}</code></pre>
      </section>
      <component :is="block.ordered ? 'ol' : 'ul'" v-else-if="block.kind === 'list'">
        <li v-for="(item, i) in block.items" :key="i"><InlineText :text="item" /></li>
      </component>
      <p v-else-if="block.kind === 'plain'" class="plain-text">{{ block.text }}</p>
      <component :is="block.kind === 'heading' ? `h${block.level}` : block.kind === 'quote' ? 'blockquote' : 'p'" v-else>
        <InlineText :text="block.text" />
      </component>
    </template>
    <small v-if="copyNotice" role="status">{{ copyNotice }}</small>
  </div>
</template>
