import type { Metadata } from 'next'
import './globals.css'
import ClientLayout from './client-layout'

export const metadata: Metadata = {
  title: 'biliup',
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-Hans">
      <body style={{ width: '100%' }}>
        <ClientLayout>{children}</ClientLayout>
      </body>
    </html>
  )
}
