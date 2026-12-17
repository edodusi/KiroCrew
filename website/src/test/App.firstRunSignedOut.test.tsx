/**
 * First run waits on the owner check, and a failed check says so with a
 * retry. When the check failed because this browser is not signed in, the
 * session-expired banner already names that cause and its fix, so the
 * on-hold notice would be a second message with the wrong cause and a Try
 * again that cannot answer: it stays away, and the check is asked again once
 * the sign-in works.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'

const themeState = {
  colorTheme: 'kiro',
  theme: 'dark' as const,
  mode: 'dark' as const,
  // The host answered that first run is still owed.
  onboarded: false,
  importOnboarded: false,
  themeBootReady: true,
  themeBootRead: true,
  themes: [],
  allThemes: [],
  markOnboarded: vi.fn(),
  markImportOnboarded: vi.fn(),

  setColorTheme: vi.fn(),
  setMode: vi.fn(),
}

vi.mock('../hooks/useTheme', () => ({
  useTheme: () => themeState,
  ThemeProvider: ({ children }: { children: ReactNode }) => children,
}))

vi.mock('../pages/ChatPage', () => ({ default: () => <div data-testid="chat-page">ChatPage</div> }))
vi.mock('../pages/SystemPage', () => ({ default: () => null }))
vi.mock('../pages/ProjectsPage', () => ({ default: () => null }))
vi.mock('../pages/LogsPage', () => ({ default: () => null }))
vi.mock('../pages/KiroCrewAgentsPage', () => ({ default: () => null }))

import { renderWithProviders } from './helpers'
import App from '../App'
import { api } from '../api/client'

const NOTICE = 'first-run-owner-check-error'
const importChapterOpen = () => screen.queryByText(/bring your crew with you/i) !== null
// The gateway's session-expiry refusal (403 + `X-Auth-Required`).
const signInRefusal = () => Object.assign(new Error('Session expired'), { status: 403, authRequired: true })
const ownerOk = () => vi.spyOn(api, 'viewerOwnerOk')

// Whether the notice was on screen at any moment, not only at the end: a
// notice that flashes until another reader's mount re-reads the check is the
// second message all the same.
let noticeSeen = false
let watcher: MutationObserver | null = null
beforeEach(() => {
  localStorage.clear()
  noticeSeen = false
  watcher = new MutationObserver(() => {
    if (document.querySelector(`[data-testid="${NOTICE}"]`)) noticeSeen = true
  })
  watcher.observe(document.body, { childList: true, subtree: true })
})
afterEach(() => {
  watcher?.disconnect()
  vi.restoreAllMocks()
})

describe('first run while the browser is not signed in', () => {
  it('says a check that failed for another cause holds first run', async () => {
    ownerOk().mockRejectedValue(new Error('502'))
    renderWithProviders(<App />, { route: '/chat' })
    expect(await screen.findByTestId(NOTICE)).toBeInTheDocument()
    // The watcher the other cases rely on sees it.
    await waitFor(() => expect(noticeSeen).toBe(true))
  })

  it('shows no on-hold notice, even once the banner is closed', async () => {
    const read = ownerOk().mockRejectedValue(signInRefusal())
    renderWithProviders(<App />, { route: '/chat' })
    await screen.findByTestId('chat-page')
    act(() => { window.dispatchEvent(new CustomEvent('mc-auth-required')) })
    // Asked once more, in case a silent cookie renewal was under way.
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2), { timeout: 4000 })
    await act(async () => {})
    expect(noticeSeen).toBe(false)
    // The banner's X leaves the session as broken as it was.
    act(() => { window.dispatchEvent(new CustomEvent('mc-auth-cleared')) })
    await act(async () => {})
    expect(noticeSeen).toBe(false)
    expect(importChapterOpen()).toBe(false)
  })

  it('asks the check again once the sign-in works, and first run goes on', async () => {
    const read = ownerOk()
      .mockRejectedValueOnce(signInRefusal())
      .mockRejectedValueOnce(signInRefusal())
      .mockResolvedValue(true)
    renderWithProviders(<App />, { route: '/chat' })
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2), { timeout: 4000 })
    await act(async () => {})
    expect(noticeSeen).toBe(false)
    expect(importChapterOpen()).toBe(false)
    expect(read).toHaveBeenCalledTimes(2)
    act(() => { window.dispatchEvent(new CustomEvent('mc-auth-recovered')) })
    await screen.findByText(/bring your crew with you/i)
    expect(read).toHaveBeenCalledTimes(3)
    expect(noticeSeen).toBe(false)
  })

  it('lets a silently renewed sign-in answer the retried check, with no notice', async () => {
    const read = ownerOk().mockRejectedValueOnce(signInRefusal()).mockResolvedValue(true)
    renderWithProviders(<App />, { route: '/chat' })
    await screen.findByText(/bring your crew with you/i, {}, { timeout: 4000 })
    expect(read).toHaveBeenCalledTimes(2)
    expect(noticeSeen).toBe(false)
  })
})
