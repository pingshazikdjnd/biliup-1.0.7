'use client'

import { useState, useMemo, useCallback, useEffect } from 'react'
import { usePathname } from 'next/navigation'
import Link from 'next/link'
import { Button, Nav } from '@douyinfe/semi-ui'
import { OnSelectedData } from '@douyinfe/semi-ui/lib/es/navigation'
import { Layout as SeLayout } from '@douyinfe/semi-ui/lib/es/layout'
import {
  IconCloudStroked,
  IconCustomerSupport,
  IconDoubleChevronLeft,
  IconDoubleChevronRight,
  IconStar,
  IconVideoListStroked,
  IconHome,
  IconSetting,
  IconHistory,
} from '@douyinfe/semi-icons'
import Image from 'next/image'
import ThemeButton from '../ui/ThemeButton'
import { useSystemTheme, useTheme, usePageTitle } from './utils'
import { useWindowSize } from 'react-use';
import { useAuth } from './auth-context'
import styles from '../page.module.css'

const ROUTE_TITLES: Record<string, string> = {
  '/': '主页 - biliup',
  '/streamers': '录播管理 - biliup',
  '/history': '历史记录 - biliup',
  '/upload-manager': '投稿管理 - biliup',
  '/upload-manager/add': '新建投稿模板 - biliup',
  '/upload-manager/edit': '编辑投稿模板 - biliup',
  '/dashboard': '空间配置 - biliup',
  '/job': '直播历史 - biliup',
  '/logviewer': '实时日志 - biliup',
  '/status': '任务平台 - biliup',
}

function resolvePageTitle(pathname: string): string {
  const normalized = pathname === '/' ? '/' : pathname.replace(/\/+$/, '')
  return ROUTE_TITLES[normalized] ?? 'biliup'
}

function resolveSelectedKey(pathname: string): string {
  const firstSegment = pathname.replace(/^\/+/, '').split('/')[0] || ''
  if (!firstSegment) return 'home'
  if (firstSegment === 'logviewer') return 'logViewer'
  return firstSegment
}

export default function ProtectedLayout({ children }: { children: React.ReactNode }) {
  const { Sider } = SeLayout
  const pathname = usePathname()
  const { logout } = useAuth()
  usePageTitle(resolvePageTitle(pathname))
  const initialSelectedKey = resolveSelectedKey(pathname)
  const initOpenKeys =
    initialSelectedKey === 'streamers' || initialSelectedKey === 'history' ? ['manager'] : []

  const [openKeys, setOpenKeys] = useState<string[]>(initOpenKeys)
  const [selectedKeys, setSelectedKeys] = useState<any>([initialSelectedKey])

  useEffect(() => {
    const nextKey = resolveSelectedKey(pathname)
    setSelectedKeys([nextKey])
    if (nextKey === 'streamers' || nextKey === 'history') {
      setOpenKeys(prev => (prev.includes('manager') ? prev : [...prev, 'manager']))
    }
  }, [pathname])

  const { width } = useWindowSize()
  const [isCollapsed, setIsCollapsed] = useState(width <= 640)
  const [mode, setMode] = useState(
    (typeof window !== 'undefined' && localStorage.getItem('mode')) || 'auto'
  )
  const systemTheme = useSystemTheme()
  useTheme(mode, systemTheme)
  let navStyle = isCollapsed ? { height: '100%', overflow: 'visible' } : { height: '100%' }

  // 兼容 PC 切移动端
  useEffect(() => {
    if (width <= 640) {
      setIsCollapsed(true)
    }
  }, [width]);

  const items = useMemo(
    () =>
      [
        {
          itemKey: 'home',
          text: '主页',
          icon: (
            <div
              style={{
                backgroundColor: '#ffaa00ff',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                // justifyContent: 'center',
                padding: '4px',
              }}
            >
              <IconHome size="small" />
            </div>
          ),
        },
        {
          itemKey: 'manager',
          text: '录播管理',
          items: [
            { itemKey: 'streamers', text: '直播管理' },
            { itemKey: 'history', text: '历史记录' },
          ],
          icon: (
            <div
              style={{
                backgroundColor: '#5ac262ff',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                // justifyContent: 'center',
                padding: '4px',
              }}
            >
              <IconVideoListStroked size="small" />
            </div>
          ),
        },
        {
          itemKey: 'upload-manager',
          text: '投稿管理',
          icon: (
            <div
              style={{
                backgroundColor: '#885bd2ff',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                padding: '4px',
              }}
            >
              <IconCloudStroked size="small" />
            </div>
          ),
        },
        {
          itemKey: 'dashboard',
          text: '空间配置',
          icon: (
            <div
              style={{
                backgroundColor: '#6b6c75ff',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                padding: '4px',
              }}
            >
              <IconStar size="small" />
            </div>
          ),
        },
        {
          itemKey: 'job',
          text: '直播历史',
          icon: (
            <div
              style={{
                backgroundColor: 'rgb(250 102 76)',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                padding: '4px',
              }}
            >
              <IconHistory size="small" />
            </div>
          ),
        },
        {
          text: '实时日志',
          icon: (
            <div
              style={{
                backgroundColor: 'rgba(var(--semi-blue-4), 1)',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                padding: '4px',
              }}
            >
              <IconCustomerSupport size="small" />
            </div>
          ),
          itemKey: 'logViewer',
        },
        {
          text: '任务平台',
          icon: (
            <div
              style={{
                backgroundColor: 'rgba(var(--semi-lime-2), 1)',
                borderRadius: 'var(--semi-border-radius-medium)',
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
                padding: '4px',
              }}
            >
              <IconSetting size="small" />
            </div>
          ),
          itemKey: 'status',
          // items: [{itemKey: 'About', text: '任务管理'}, {itemKey: 'Dashboard', text: '用户任务查询'}],
        },
      ].map((value: any) => {
        value.text = (
          <div
            style={{
              color:
                selectedKeys.some((key: string) => value.itemKey === key) ||
                (selectedKeys.some((key: string) =>
                  openKeys.some((o: string | number) => isSub(key, o))
                ) &&
                  openKeys.some((key: any) => value.itemKey === key))
                  ? 'var(--semi-color-text-0)'
                  : 'var(--semi-color-text-2)',
              fontWeight: 600,
            }}
          >
            {value.text}
          </div>
        )
        return value
      }),
    [openKeys, selectedKeys]
  )
  
  const renderWrapper = useCallback(({ itemElement, isSubNav, isInSubNav, props }: any) => {
    const routerMap: Record<string, string> = {
      home: '/',
      history: '/history',
      dashboard: '/dashboard',
      streamers: '/streamers',
      'upload-manager': '/upload-manager',
      job: '/job',
      status: '/status',
      logViewer: '/logviewer',
    }
    if (!routerMap[props.itemKey]) {
      return itemElement
    }
    return (
      <Link
        style={{
          textDecoration: 'none',
          fontWeight: '600 !important',
        }}
        href={routerMap[props.itemKey]}
      >
        {itemElement}
      </Link>
    )
    // return itemElement;
  }, [])

  const onSelect = (data: OnSelectedData) => {
    setSelectedKeys([...data.selectedKeys])
  }
  const onOpenChange = (data: any) => {
    setOpenKeys([...data.openKeys])
  }
  const onCollapseChange = useCallback(() => {
    setIsCollapsed(!isCollapsed)
  }, [isCollapsed])
  
  return (
    <SeLayout className="components-layout-demo semi-light-scrollbar">
      <Sider>
        <Nav
          style={navStyle}
          openKeys={openKeys}
          selectedKeys={selectedKeys}
          isCollapsed={isCollapsed}
          renderWrapper={renderWrapper}
          items={items}
          onOpenChange={onOpenChange}
          onSelect={onSelect}
        >
          <Nav.Header
            logo={
              <Image src="/logo.png" alt="{}" height={10} width={20}></Image>
            }
            style={isCollapsed ? { flexDirection: 'column', paddingLeft: 0, paddingRight: 0, paddingBottom: 0, gap: '8px' } : { justifyContent: 'flex-start' }}
            text="BILIUP"
          >
            <div
              style={{
                flexGrow: 1,
                display: width <= 640 ? 'none' : 'flex',
                flexDirection: 'row-reverse',
                zIndex: 2,
              }}
            >
              <Button
                onClick={onCollapseChange}
                type="tertiary"
                className={styles.shadow}
                theme="borderless"
                icon={isCollapsed ? <IconDoubleChevronRight /> : <IconDoubleChevronLeft />}
              />
            </div>
          </Nav.Header>
          <Nav.Footer collapseButton={false}>
            <ThemeButton mode={mode} setMode={setMode} systemTheme={systemTheme} />
            {typeof window !== 'undefined' && localStorage.getItem('auth') && (
              <Button
                onClick={logout}
                type="danger"
                style={{ marginTop: '10px', width: '100%' }}
              >
                退出登录
              </Button>
            )}
          </Nav.Footer>
        </Nav>
      </Sider>
      <SeLayout style={{ height: '100vh', minWidth: 0 }}>{children}</SeLayout>
    </SeLayout>
  )
}

function isSub(key1: string, key2: string | number) {
  const routerMap: any = {
    manager: ['streamers', 'history'],
  }
  return routerMap[key2]?.includes(key1)
}