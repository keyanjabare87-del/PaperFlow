import { MenuFoldOutlined, MenuUnfoldOutlined } from '@ant-design/icons'
import { Button, Layout, Tooltip } from 'antd'
import { useLocation } from 'react-router-dom'

import { ConnectionStatus } from './ConnectionStatus'
import { PAGE_TITLES } from './AppSidebar'

interface AppHeaderProps {
  collapsed: boolean
  onToggle: () => void
}

export function AppHeader({ collapsed, onToggle }: AppHeaderProps) {
  const location = useLocation()
  const title = PAGE_TITLES[location.pathname] ?? 'PaperFlow'

  return (
    <Layout.Header className="pf-header">
      <div style={{ display: 'flex', alignItems: 'center', minWidth: 0 }}>
        <Tooltip title={collapsed ? '展开导航' : '收起导航'}>
          <Button
            type="text"
            aria-label="切换导航"
            icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            onClick={onToggle}
          />
        </Tooltip>
        <span className="pf-header-title">{title}</span>
        <span className="pf-header-sub">本地优先 · 数据不出本机</span>
      </div>
      <ConnectionStatus />
    </Layout.Header>
  )
}
