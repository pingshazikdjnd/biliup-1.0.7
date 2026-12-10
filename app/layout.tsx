'use client'
import '@douyinfe/semi-ui/react19-adapter'
import './globals.css'
import { Layout as SeLayout } from '@douyinfe/semi-ui/lib/es/layout'
import { AuthProvider } from './lib/auth-context'

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-Hans">
      <body style={{ width: '100%' }}>
        <AuthProvider>
          <SeLayout className="components-layout-demo semi-light-scrollbar">
            <SeLayout style={{ height: '100vh' }}>
              {children}
            </SeLayout>
          </SeLayout>
        </AuthProvider>
      </body>
    </html>
  )
}
