'use client'
import '@douyinfe/semi-ui/react19-adapter'
import { Layout as SeLayout } from '@douyinfe/semi-ui/lib/es/layout'
import { AuthProvider } from './lib/auth-context'

export default function ClientLayout({ children }: { children: React.ReactNode }) {
  return (
    <AuthProvider>
      <SeLayout className="components-layout-demo semi-light-scrollbar">
        <SeLayout style={{ height: '100vh', minWidth: 0 }}>{children}</SeLayout>
      </SeLayout>
    </AuthProvider>
  )
}
