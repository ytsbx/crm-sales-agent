import { memo } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'

/**
 * AI 回复统一 Markdown 渲染。
 *
 * 之前 /agent、右侧 Copilot、详情页 AI 分析都直接把 `message.content`
 * 塞进 `white-space: pre-wrap` 的 div 里，模型输出的 `**加粗**`、编号、
 * 表格会原样露出星号，长回答挤成一整块灰底文字，所以看起来"很粗糙"。
 *
 * 这里只负责把 Markdown 变成 React 节点，不启用 raw HTML，避免模型输出
 * 变成可执行 HTML；链接统一新窗口打开。
 */

const components: Components = {
  a: ({ node: _node, ...props }) => (
    <a {...props} target="_blank" rel="noreferrer noopener" />
  ),
  table: ({ node: _node, children, ...props }) => (
    <div className="agent-markdown-table-wrap">
      <table {...props}>{children}</table>
    </div>
  ),
}

function MarkdownMessage({
  content,
  variant = 'chat',
  className,
}: {
  content: string
  /** chat：对话气泡；compact：详情页分析块，行距和段落间距更紧。 */
  variant?: 'chat' | 'compact'
  className?: string
}) {
  if (!content.trim()) return null
  return (
    <div className={`agent-markdown agent-markdown-${variant}${className ? ` ${className}` : ''}`}>
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {content}
      </ReactMarkdown>
    </div>
  )
}

// 保留已完成回复的渲染结果，输入或流式更新时只解析发生变化的消息。
export default memo(MarkdownMessage)
