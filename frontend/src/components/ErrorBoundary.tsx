import { Button, Result } from 'antd'
import { Component, type ErrorInfo, type ReactNode } from 'react'

interface Props {
  children: ReactNode
}

interface State {
  error: Error | null
}

/**
 * 渲染错误边界：单个页面抛错时保留导航，不让整页白屏。
 * 只捕获渲染/生命周期错误，不吞掉 API 错误（那些由 QueryState 展示）。
 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null }

  static getDerivedStateFromError(error: Error): State {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // 只记录到控制台，不上报、不写后端（本地优先，不外发数据）
    console.error('[PaperFlow] 页面渲染异常', error, info.componentStack)
  }

  render() {
    const { error } = this.state
    if (!error) return this.props.children
    return (
      <Result
        status="error"
        title="页面渲染出错"
        subTitle={error.message}
        extra={[
          <Button key="reset" type="primary" onClick={() => this.setState({ error: null })}>
            重试渲染
          </Button>,
          <Button key="reload" onClick={() => window.location.reload()}>
            刷新页面
          </Button>,
        ]}
      />
    )
  }
}
