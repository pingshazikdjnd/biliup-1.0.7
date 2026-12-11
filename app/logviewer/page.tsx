'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { Layout, Nav, Spin, Typography, Card, Button, Toast, Tabs } from '@douyinfe/semi-ui'
import type { PlainTab } from '@douyinfe/semi-ui/lib/es/tabs'
import {
  IconCustomerSupport,
  IconRefresh,
  IconClear,
  IconSave,
} from '@douyinfe/semi-icons'
import { AuthGuard } from '../lib/auth-guard'
import ProtectedLayout from '../lib/protected-layout'
import { proxy } from '../lib/api-streamer'

const MAX_LOG_LINES = 2000
const REPLAY_WINDOW_LINES = 50
const INITIAL_RECONNECT_DELAY_MS = 1000
const MAX_RECONNECT_DELAY_MS = 30000
const MAX_RECONNECT_ATTEMPTS = 10

type ConnectionStatus = 'connecting' | 'connected' | 'reconnecting' | 'failed'

interface ReplayDedupState {
  tail: string[]
  nextIndices: number[] | null
  remainingWindow: number
}

const LOG_TABS: PlainTab[] = [
  { itemKey: 'ds_update', tab: '主程序运行日志' },
  { itemKey: 'download', tab: 'stream-gears下载日志' },
  { itemKey: 'mesio', tab: 'mesio下载日志' },
  { itemKey: 'upload', tab: 'biliup-rs上传日志' },
]

// 日志内容组件
interface LogContentProps {
  logs: string[]
  isLoading: boolean
}

const LogContent = ({ logs, isLoading }: LogContentProps) => {
  const logContainerRef = useRef<HTMLDivElement>(null)
  const autoScrollRef = useRef(true)

  const handleScroll = () => {
    const container = logContainerRef.current
    if (!container) return
    const distanceFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight
    autoScrollRef.current = distanceFromBottom <= 50
  }

  useEffect(() => {
    if (isLoading || logs.length === 0) {
      autoScrollRef.current = true
      return
    }
    const container = logContainerRef.current
    if (!container) return
    if (autoScrollRef.current) {
      container.scrollTop = container.scrollHeight
    }
  }, [logs, isLoading])

  if (isLoading) {
    return (
      <div
        style={{
          flex: 1,
          minHeight: 0,
          display: 'flex',
          justifyContent: 'center',
          alignItems: 'center',
        }}
      >
        <Spin size="large" />
      </div>
    )
  }

  return (
    <div
      className="log-container"
      ref={logContainerRef}
      onScroll={handleScroll}
      style={{
        flex: 1,
        minHeight: 0,
        overflow: 'auto',
        padding: 12,
        backgroundColor: 'var(--semi-color-bg-1)',
        borderRadius: 4,
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-all',
      }}
    >
      {logs.length > 0 ? (
        logs.map((log, index) => (
          <div key={index} style={{ marginBottom: 2 }}>
            {log}
          </div>
        ))
      ) : (
        <div style={{ color: 'var(--semi-color-text-2)', textAlign: 'center', marginTop: 20 }}>
          暂无日志内容
        </div>
      )}
    </div>
  )
}

export default function LogViewer() {
  return (
    <AuthGuard>
      <ProtectedLayout>
        <LogViewerContent />
      </ProtectedLayout>
    </AuthGuard>
  )
}

function LogViewerContent() {
  const { Header, Content } = Layout
  const [logs, setLogs] = useState<string[]>([])
  const [connectionStatus, setConnectionStatus] = useState<ConnectionStatus>('connecting')
  const [isLoading, setIsLoading] = useState(true)
  const [activeTab, setActiveTab] = useState('ds_update')

  const wsRef = useRef<WebSocket | null>(null)
  const logsRef = useRef<string[]>([])
  const replayDedupRef = useRef<ReplayDedupState | null>(null)
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconnectAttemptRef = useRef(0)
  const isUnmountedRef = useRef(false)

  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
  }, [])

  const closeWebSocket = useCallback(() => {
    if (wsRef.current) {
      const prevWs = wsRef.current
      wsRef.current = null
      prevWs.close()
    }
  }, [])

  const connectWebSocket = useCallback(
    (isReconnect = false) => {
      const openSocket = (reconnectMode: boolean) => {
        if (isUnmountedRef.current) return
        clearReconnectTimer()
        closeWebSocket()

        if (!reconnectMode) {
          reconnectAttemptRef.current = 0
          replayDedupRef.current = null
          logsRef.current = []
          setConnectionStatus('connecting')
          setIsLoading(true)
          setLogs([])
        } else {
          setConnectionStatus('reconnecting')
        }

        // 创建新的WebSocket连接
        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
        const configuredApi = process.env.NEXT_PUBLIC_API_SERVER?.trim()
        const server = configuredApi
          ? configuredApi.replace(/^http/i, 'ws').replace(/\/+$/, '')
          : `${protocol}//${window.location.host}`

        // 获取认证信息
        const auth = typeof window !== 'undefined' ? localStorage.getItem('auth') : null
        // 由于WebSocket API不支持自定义头部，我们将认证信息作为URL参数传递
        // 注意：这不是最佳安全实践，但在当前架构下是可行的解决方案（默认 access log 可能记录查询参数）
        const wsUrl = auth
          ? `${server}/ws/logs?file=${activeTab}.log&authorization=Basic%20${encodeURIComponent(auth)}`
          : `${server}/ws/logs?file=${activeTab}.log`

        const ws = new WebSocket(wsUrl)
        wsRef.current = ws

        ws.onopen = () => {
          if (isUnmountedRef.current || wsRef.current !== ws) {
            ws.close()
            return
          }
          reconnectAttemptRef.current = 0
          setConnectionStatus('connected')
          setIsLoading(false)
          if (reconnectMode) {
            const tailSnapshot = logsRef.current.slice(-REPLAY_WINDOW_LINES)
            replayDedupRef.current =
              tailSnapshot.length > 0
                ? {
                    tail: tailSnapshot,
                    nextIndices: null,
                    remainingWindow: REPLAY_WINDOW_LINES,
                  }
                : null
          } else {
            replayDedupRef.current = null
            logsRef.current = []
            setLogs([])
          }
          Toast.success(reconnectMode ? '日志连接已恢复' : '日志连接已建立')
        }

        ws.onmessage = event => {
          if (isUnmountedRef.current || wsRef.current !== ws) return
          const line = String(event.data)
          const dedup = replayDedupRef.current
          if (dedup) {
            if (dedup.remainingWindow <= 0) {
              replayDedupRef.current = null
            } else if (dedup.nextIndices === null) {
              const matches: number[] = []
              for (let i = 0; i < dedup.tail.length; i += 1) {
                if (dedup.tail[i] === line) {
                  matches.push(i + 1)
                }
              }
              if (matches.length > 0) {
                dedup.remainingWindow -= 1
                const hasMore = matches.some(idx => idx < dedup.tail.length)
                if (!hasMore || dedup.remainingWindow <= 0) {
                  replayDedupRef.current = null
                } else {
                  dedup.nextIndices = matches
                }
                return
              }
              replayDedupRef.current = null
            } else {
              const nextMatches = dedup.nextIndices
                .filter(idx => idx < dedup.tail.length && dedup.tail[idx] === line)
                .map(idx => idx + 1)
              if (nextMatches.length > 0) {
                dedup.remainingWindow -= 1
                const hasMore = nextMatches.some(idx => idx < dedup.tail.length)
                if (!hasMore || dedup.remainingWindow <= 0) {
                  replayDedupRef.current = null
                } else {
                  dedup.nextIndices = nextMatches
                }
                return
              }
              replayDedupRef.current = null
            }
          }

          const prev = logsRef.current
          const next =
            prev.length >= MAX_LOG_LINES
              ? [...prev.slice(prev.length - MAX_LOG_LINES + 1), line]
              : [...prev, line]
          logsRef.current = next
          setLogs(next)
        }

        ws.onerror = error => {
          if (isUnmountedRef.current || wsRef.current !== ws) return
          console.error('WebSocket错误:', error)
          if (!reconnectMode && reconnectAttemptRef.current === 0) {
            Toast.error('连接错误，正在重试')
          }
          setIsLoading(false)
        }

        ws.onclose = () => {
          if (isUnmountedRef.current || wsRef.current !== ws) return
          wsRef.current = null
          setIsLoading(false)
          const attempt = reconnectAttemptRef.current
          if (attempt >= MAX_RECONNECT_ATTEMPTS) {
            clearReconnectTimer()
            setConnectionStatus('failed')
            Toast.error('连接已中断，请检查服务状态或重新登录后点击刷新')
            return
          }
          setConnectionStatus('reconnecting')
          const delay = Math.min(INITIAL_RECONNECT_DELAY_MS * 2 ** attempt, MAX_RECONNECT_DELAY_MS)
          reconnectAttemptRef.current = attempt + 1
          clearReconnectTimer()
          reconnectTimerRef.current = setTimeout(() => {
            reconnectTimerRef.current = null
            openSocket(true)
          }, delay)
        }
      }

      openSocket(isReconnect)
    },
    [activeTab, clearReconnectTimer, closeWebSocket]
  )

  useEffect(() => {
    isUnmountedRef.current = false
    return () => {
      isUnmountedRef.current = true
      clearReconnectTimer()
      closeWebSocket()
    }
  }, [clearReconnectTimer, closeWebSocket])

  useEffect(() => {
    connectWebSocket(false)

    return () => {
      clearReconnectTimer()
      closeWebSocket()
    }
  }, [connectWebSocket, clearReconnectTimer, closeWebSocket])

  const handleFileChange = (value: string) => {
    reconnectAttemptRef.current = 0
    setActiveTab(value)
  }

  const handleRefresh = () => {
    clearReconnectTimer()
    reconnectAttemptRef.current = 0
    connectWebSocket(false)
  }

  const handleClear = () => {
    replayDedupRef.current = null
    logsRef.current = []
    setLogs([])
  }

  const handleDownloadLog = async () => {
    try {
      const res = await proxy(`/static/${activeTab}.log`)
      const blob = await res.blob()
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${activeTab}.log`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (e: unknown) {
      const message = e instanceof Error ? e.message : '未知错误'
      Toast.error(`下载日志失败: ${message}`)
    }
  }

  return (
    <>
      <Header style={{ backgroundColor: 'var(--semi-color-bg-1)', flexShrink: 0 }}>
        <Nav
          style={{ border: 'none' }}
          header={
            <>
              <div
                style={{
                  backgroundColor: 'rgba(var(--semi-blue-4), 1)',
                  borderRadius: 'var(--semi-border-radius-large)',
                  color: 'var(--semi-color-bg-0)',
                  display: 'flex',
                  padding: '6px',
                }}
              >
                <IconCustomerSupport size="large" />
              </div>
              <h4 style={{ marginLeft: '12px' }}>实时日志</h4>
            </>
          }
          mode="horizontal"
        ></Nav>
      </Header>
      <Content
        style={{
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          padding: 12,
          backgroundColor: 'var(--semi-color-bg-0)',
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
        }}
      >
        <Card
          style={{
            flex: 1,
            minHeight: 0,
            minWidth: 0,
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
          }}
          bodyStyle={{
            flex: 1,
            minHeight: 0,
            minWidth: 0,
            display: 'flex',
            flexDirection: 'column',
            overflow: 'hidden',
            boxSizing: 'border-box',
            padding: 16,
          }}
        >
          <Tabs
            type="line"
            collapsible="auto"
            tabList={LOG_TABS}
            activeKey={activeTab}
            onChange={handleFileChange}
            contentStyle={{ display: 'none' }}
            style={{ flexShrink: 0 }}
          />
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: 8,
              alignItems: 'center',
              justifyContent: 'space-between',
              padding: '10px 0',
              flexShrink: 0,
            }}
          >
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
              <Button
                icon={<IconSave />}
                onClick={handleDownloadLog}
                type="primary"
                theme="solid"
                size="small"
              >
                下载
              </Button>
              <Button icon={<IconRefresh />} onClick={handleRefresh} theme="light" size="small">
                刷新
              </Button>
              <Button icon={<IconClear />} onClick={handleClear} theme="light" size="small">
                清空
              </Button>
            </div>
            <Typography.Text
              type={
                connectionStatus === 'connected'
                  ? 'success'
                  : connectionStatus === 'reconnecting' || connectionStatus === 'connecting'
                    ? 'warning'
                    : 'danger'
              }
              style={{
                display: 'flex',
                alignItems: 'center',
                whiteSpace: connectionStatus === 'failed' ? 'normal' : 'nowrap',
              }}
            >
              {connectionStatus === 'connected'
                ? '已连接'
                : connectionStatus === 'connecting'
                  ? '连接中...'
                  : connectionStatus === 'reconnecting'
                    ? '已断开，重连中...'
                    : '连接已中断，请检查服务状态或重新登录后点击刷新'}
            </Typography.Text>
          </div>
          <LogContent logs={logs} isLoading={isLoading} />
        </Card>
      </Content>
    </>
  )
}