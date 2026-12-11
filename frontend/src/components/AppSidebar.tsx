import {
  ApiOutlined,
  BookOutlined,
  DashboardOutlined,
  DatabaseOutlined,
  FolderOpenOutlined,
  MessageOutlined,
  ExperimentOutlined,
  SearchOutlined,
  SettingOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { Layout, Menu } from 'antd'
import { useLocation, useNavigate } from 'react-router-dom'

export const NAV_ITEMS = [
  { key: '/', icon: <DashboardOutlined />, label: '概览' },
  { key: '/discovery', icon: <SearchOutlined />, label: '论文发现' },
  { key: '/library', icon: <BookOutlined />, label: '我的文献库' },
  { key: '/import', icon: <FolderOpenOutlined />, label: '本地导入' },
  { key: '/tasks', icon: <ThunderboltOutlined />, label: '任务中心' },
  { key: '/research', icon: <ExperimentOutlined />, label: '研究 Agent' },
  { key: '/assistant', icon: <MessageOutlined />, label: 'AI 助手' },
  { key: '/memory', icon: <DatabaseOutlined />, label: '长期记忆' },
  { key: '/models', icon: <ApiOutlined />, label: '模型设置' },
  { key: '/settings', icon: <SettingOutlined />, label: '系统设置' },
]

export const PAGE_TITLES: Record<string, string> = {
  '/': '概览',
  '/discovery': '论文发现',
  '/library': '我的文献库',
  '/import': '本地导入',
  '/tasks': '任务中心',
  '/research': '研究 Agent',
  '/assistant': 'AI 助手',
  '/memory': '长期记忆',
  '/models': '模型设置',
  '/settings': '系统设置',
}

interface AppSidebarProps {
  collapsed: boolean
  onBreakpoint?: (broken: boolean) => void
}

export function AppSidebar({ collapsed, onBreakpoint }: AppSidebarProps) {
  const navigate = useNavigate()
  const location = useLocation()
  const selected =
    NAV_ITEMS.find((item) => item.key !== '/' && location.pathname.startsWith(item.key))
      ?.key ?? '/'

  return (
    <Layout.Sider
      className="pf-sider"
      width={228}
      collapsedWidth={72}
      collapsible
      collapsed={collapsed}
      breakpoint="lg"
      onBreakpoint={onBreakpoint}
      trigger={null}
      theme="light"
    >
      <div className="pf-logo">
        <img src="/paperflow.svg" alt="PaperFlow" />
        {!collapsed && (
          <div>
            <div className="pf-logo-title">PaperFlow</div>
            <span className="pf-logo-sub">科研文献工作台</span>
          </div>
        )}
      </div>
      <Menu
        mode="inline"
        selectedKeys={[selected]}
        items={NAV_ITEMS}
        onClick={({ key }) => navigate(key)}
        style={{ borderInlineEnd: 'none', paddingTop: 8 }}
      />
    </Layout.Sider>
  )
}
