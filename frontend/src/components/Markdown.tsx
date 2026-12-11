import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

/** 统一的 Markdown 渲染（聊天回答、比较报告共用）。 */
export function Markdown({ children }: { children: string }) {
  return (
    <div className="pf-markdown">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children: label }) => (
            <a href={href} target="_blank" rel="noreferrer">
              {label}
            </a>
          ),
          table: ({ children: content }) => (
            <div style={{ overflowX: 'auto' }}>
              <table>{content}</table>
            </div>
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  )
}
