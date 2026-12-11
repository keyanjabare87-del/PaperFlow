import { createBrowserRouter } from 'react-router-dom'

import { ErrorBoundary } from '../components/ErrorBoundary'
import { MainLayout } from '../layouts/MainLayout'
import { Assistant } from '../pages/Assistant'
import { Dashboard } from '../pages/Dashboard'
import { Discovery } from '../pages/Discovery'
import { Library } from '../pages/Library'
import { LocalImport } from '../pages/LocalImport'
import { Memory } from '../pages/Memory'
import { ModelSettings } from '../pages/ModelSettings'
import { NotFound } from '../pages/NotFound'
import { Research } from '../pages/Research'
import { SystemSettings } from '../pages/SystemSettings'
import { TaskCenter } from '../pages/TaskCenter'

export const router = createBrowserRouter([
  {
    path: '/',
    element: <MainLayout />,
    errorElement: <NotFound />,
    children: [
      {
        index: true,
        element: (
          <ErrorBoundary>
            <Dashboard />
          </ErrorBoundary>
        ),
      },
      {
        path: 'discovery',
        element: (
          <ErrorBoundary>
            <Discovery />
          </ErrorBoundary>
        ),
      },
      {
        path: 'library',
        element: (
          <ErrorBoundary>
            <Library />
          </ErrorBoundary>
        ),
      },
      {
        path: 'import',
        element: (
          <ErrorBoundary>
            <LocalImport />
          </ErrorBoundary>
        ),
      },
      {
        path: 'tasks',
        element: (
          <ErrorBoundary>
            <TaskCenter />
          </ErrorBoundary>
        ),
      },
      {
        path: 'research',
        element: (
          <ErrorBoundary>
            <Research />
          </ErrorBoundary>
        ),
      },
      {
        path: 'assistant',
        element: (
          <ErrorBoundary>
            <Assistant />
          </ErrorBoundary>
        ),
      },
      {
        path: 'memory',
        element: (
          <ErrorBoundary>
            <Memory />
          </ErrorBoundary>
        ),
      },
      {
        path: 'models',
        element: (
          <ErrorBoundary>
            <ModelSettings />
          </ErrorBoundary>
        ),
      },
      {
        path: 'settings',
        element: (
          <ErrorBoundary>
            <SystemSettings />
          </ErrorBoundary>
        ),
      },
      { path: '*', element: <NotFound /> },
    ],
  },
])
