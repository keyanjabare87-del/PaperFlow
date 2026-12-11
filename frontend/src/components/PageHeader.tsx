import type { ReactNode } from 'react'

interface PageHeaderProps {
  title: string
  description?: ReactNode
  extra?: ReactNode
}

/** 页面标题区（与 Dashboard 的 .pf-page-head 保持同一视觉语言）。 */
export function PageHeader({ title, description, extra }: PageHeaderProps) {
  return (
    <div className="pf-page-head">
      <div>
        <h1 className="pf-page-title">{title}</h1>
        {description ? <p className="pf-page-desc">{description}</p> : null}
      </div>
      {extra ? <div className="pf-page-extra">{extra}</div> : null}
    </div>
  )
}
