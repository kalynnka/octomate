/**
 * Restore the session while the empty workbench is usable. When a session
 * ends — signed out, or lapsed under a refused request — the shell unmounts
 * and the next operator boots into their own threads, not the last one's.
 */
import { useEffect, useState, type ReactNode } from 'react'
import { IsRestoringProvider } from '@tanstack/react-query'
import { queryClient } from '@/lib/queryClient'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'
import { LoginPage } from './LoginPage'
import { LinkProfilePage } from './LinkProfilePage'
import { RegisterPage } from './RegisterPage'
import { OAuthConsentPage } from './OAuthConsentPage'
import { UsernameDialog } from './UsernameDialog'

declare global {
  interface Window {
    octomateSetup?: {
      username: string
      choose: (username: string | null) => Promise<void>
    }
  }
}

export function AuthGate({ children }: { children: ReactNode }) {
  const [setup, setSetup] = useState(window.octomateSetup)
  const status = useAuth((s) => s.status)
  const page = useAuth((s) => s.page)
  const linkProfile = useAuth((s) => s.linkProfile)
  const oauthConsent = useAuth((s) => s.oauthConsent)
  const { boot, takeEntryLink } = useAuth((s) => s.actions)
  const { signedOut } = useConsole((s) => s.actions)
  useEffect(() => {
    if (setup) return
    void boot()
    window.addEventListener('hashchange', takeEntryLink)
    return () => window.removeEventListener('hashchange', takeEntryLink)
  }, [boot, takeEntryLink, setup])
  // After the shell has unmounted, not before: a query still mounted would
  // refetch into a cache just cleared, and hand the next operator its rows.
  useEffect(() => {
    if (status !== 'signed-out') return
    queryClient.clear()
    signedOut()
  }, [status, signedOut])
  if (status === 'signed-out') return page === 'register' ? <RegisterPage /> : <LoginPage />
  if (status === 'signed-in' && (oauthConsent || window.location.pathname === '/auth/authorize')) {
    return <OAuthConsentPage key={oauthConsent} ticket={oauthConsent} />
  }
  if (status === 'signed-in' && linkProfile) return <LinkProfilePage key={linkProfile} token={linkProfile} />
  // Mount the shell immediately, but defer its query subscriptions until we know the account.
  return <IsRestoringProvider value={status === 'booting'}>
    {children}
    {setup && <UsernameDialog initialName={setup.username} choose={setup.choose} onReady={() => setSetup(undefined)} />}
  </IsRestoringProvider>
}
