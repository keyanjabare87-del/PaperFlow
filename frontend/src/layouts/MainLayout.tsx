import { Layout } from 'antd'
import { useState } from 'react'
import { Outlet } from 'react-router-dom'

import { AppHeader } from '../components/AppHeader'
import { AppSidebar } from '../components/AppSidebar'

export function MainLayout() {
  const [collapsed, setCollapsed] = useState(false)

  return (
    <Layout className="pf-shell">
      <AppSidebar collapsed={collapsed} onBreakpoint={setCollapsed} />
      <Layout>
        <AppHeader collapsed={collapsed} onToggle={() => setCollapsed((v) => !v)} />
        <Layout.Content>
          <div className="pf-content">
            <Outlet />
          </div>
        </Layout.Content>
      </Layout>
    </Layout>
  )
}
