/** The pinned card's jump to a prompt above the loaded rows: the spinner's walk state while it waits (transcriptPins.ts) and the card's prompt while the rows trail (useDrawnPageStart). */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
vi.mock('../hooks/useChatPins', () => ({
  useChatPins: () => ({ pins: [], loading: false, error: null, clearError: vi.fn(), isPinned: () => false, pinMessage: vi.fn(), unpinMessage: vi.fn(), unpinById: vi.fn(), refresh: vi.fn() }),
}))
vi.mock('../hooks/usePanelTabs', async (orig) => ({ ...(await orig<typeof import('../hooks/usePanelTabs')>()), openPanelView: vi.fn() }))

import { i18nT } from '../i18n/t'
import type { ChatMessage } from '../types'
import type { DisplayItem } from '../pages/chat/types'
import { useTranscriptPins } from '../pages/chat/page/transcriptPins'
import { useDrawnPageStart } from '../hooks/useDrawnPageStart'
import { notePromptAbove, nextPromptAboveRead, resetPromptAboveForTests, usePromptAbove } from '../api/promptAbove'

const msg = (role: string, ts: string, mid: string) =>
  ({ role, content: `${role} ${ts}`, ts, cls: '', meta: { mid } }) as unknown as ChatMessage

type Props = Parameters<typeof useTranscriptPins>[0]

function withQueryClient() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
}
const rows = (messages: ChatMessage[]): DisplayItem[] => messages.map((m, idx) => ({ kind: 'single', msg: m, idx }))
const pagingDispatch = (page: () => Promise<unknown>) => vi.fn((action: unknown) => (typeof action === 'function' ? { unwrap: page } : action))
const LOADED = [msg('assistant', 't2', 'm2'), msg('assistant', 't3', 'm3')]

function props(over: Partial<Props> = {}): Props {
  const messages = over.messages ?? LOADED
  return {
    embedded: false, dispatch: pagingDispatch(async () => ({})) as never, isMobile: false, activeSlot: 'slot-a', messages,
    messagesRef: { current: messages }, slotRunning: false, splitMode: false, crewWindow: null, slotHasMore: true, slotOldestIndex: 40,
    cursorIsForActiveSlot: true, loadingOlder: false, activeViewIsBoundedPage: false, isWelcomeState: false, activeSlotRemoteBound: false,
    scrollerRef: { current: null }, search: { isOpen: false } as never, navToDisplayIndex: vi.fn(), navToMessage: vi.fn(() => true), pinnedJumpChrome: () => 0,
    scrollToPinnedPrompt: vi.fn(), markStep: vi.fn(), markJump: vi.fn(), splitFeatureEnabled: false, regenerating: false, setEditLast: vi.fn(),
    editSeqRef: { current: 0 }, renderedDisplayItems: rows(messages), renderedTranscript: { messages, displayItems: rows(messages) },
    rowsTrailList: false, insertIntoComposer: vi.fn(),
    rowOfMessage: vi.fn((m: ChatMessage) => messages.indexOf(m)),
    ...over,
  } as Props
}

function landedWith(prompt: ChatMessage, rest: Partial<Props> = {}): Partial<Props> {
  const landed = [prompt, ...LOADED]
  return {
    messages: landed, messagesRef: { current: landed }, slotHasMore: false, slotOldestIndex: 0,
    renderedDisplayItems: rows(landed), renderedTranscript: { messages: landed, displayItems: rows(landed) },
    rowOfMessage: vi.fn((m: ChatMessage) => landed.indexOf(m)),
    ...rest,
  }
}

function mount(base: Props) {
  return renderHook((over: Partial<Props>) => useTranscriptPins({ ...base, ...over }), {
    initialProps: {} as Partial<Props>, wrapper: withQueryClient(),
  })
}
const jumpFromCard = (r: ReturnType<typeof mount>['result']) =>
  act(() => { r.current.handleJumpToPinnedMessage('t1', 'm1', { origin: 'earlier', landUnderCard: true }) })

beforeEach(() => { vi.clearAllMocks(); resetPromptAboveForTests() })

describe("the pinned card's jump shows the older-messages spinner for its whole wait, and no text line", () => {
  it('walks while the pages come in and while their rows trail the list, and stops when the jump lands', async () => {
    const dispatch = pagingDispatch(async () => ({}))
    const base = props({ dispatch: dispatch as never })
    const { result, rerender } = mount(base)
    expect(result.current.pageWalkShown).toBe(false)
    jumpFromCard(result)
    expect(result.current.pageWalkShown).toBe(true)
    expect(result.current.pinStatus).toBeNull()
    await waitFor(() => expect(dispatch).toHaveBeenCalledTimes(1))
    const prompt = msg('user', 't1', 'm1')
    rerender(landedWith(prompt, { rowsTrailList: true, rowOfMessage: vi.fn(() => -1) }))
    expect(result.current.pageWalkShown).toBe(true)
    expect(base.scrollToPinnedPrompt).not.toHaveBeenCalled()
    rerender(landedWith(prompt))
    expect(base.scrollToPinnedPrompt).toHaveBeenCalledWith(0)
    expect(result.current.pageWalkShown).toBe(false)
  })

  it('stops when the page load fails, leaving the failure to the error notice', async () => {
    const base = props({ dispatch: pagingDispatch(async () => { throw new Error('boom') }) as never })
    const { result } = mount(base)
    jumpFromCard(result)
    expect(result.current.pageWalkShown).toBe(true)
    await waitFor(() => expect(result.current.pinError).toBe(i18nT('components.chatPane.earlier_messages_load_failed')))
    expect(result.current.pageWalkShown).toBe(false)
  })

  it('hands over to the not-found answer, as text, when the history ends without the prompt', async () => {
    const base = props({ dispatch: pagingDispatch(async () => null) as never })
    const { result } = mount(base)
    jumpFromCard(result)
    await waitFor(() => expect(result.current.pinStatus).toBe(i18nT('components.chatPane.earlier_messages_unavailable')))
    expect(result.current.pageWalkShown).toBe(false)
  })

  it('drops the pending jump when the reader cancels the walk, so it lands nothing later', () => {
    const base = props()
    const { result, rerender } = mount(base)
    jumpFromCard(result)
    act(() => { result.current.cancelPageWalk() })
    expect(result.current.pageWalkShown).toBe(false)
    rerender(landedWith(msg('user', 't1', 'm1')))
    expect(base.scrollToPinnedPrompt).not.toHaveBeenCalled()
    expect(base.markJump).not.toHaveBeenCalled()
  })

  it('walks for a search hit too, and stays out of a pin, a quote and a link, which a cancel leaves pending', () => {
    const base = props()
    const { result, rerender } = mount(base)
    act(() => { result.current.handleJumpToSearchHit('t1', 'm1') })
    expect(result.current.pageWalkShown).toBe(true)
    act(() => { result.current.cancelPageWalk() })
    expect(result.current.pageWalkShown).toBe(false)
    act(() => { result.current.handleJumpToPin('t1', 'm1') })
    act(() => { result.current.handleJumpToQuote({ role: 'user', content: 'x', ts: 't1', mid: 'm1' } as never) })
    act(() => { result.current.handleJumpToPinnedMessage('t1', 'm1', { origin: 'link' }) })
    expect(result.current.pageWalkShown).toBe(false)
    act(() => { result.current.cancelPageWalk() })
    rerender(landedWith(msg('user', 't1', 'm1')))
    expect(base.navToMessage).toHaveBeenCalledTimes(1)
  })
})

describe('the pinned card keeps its prompt while the drawn rows trail the list', () => {
  const PROMPT = { index: 3, message: msg('user', 'p26', 'mp26') }

  it('answers with the prompt above the drawn rows until they catch up with the page that landed', () => {
    notePromptAbove('slot-a', { next_before: 300, prompt_above: PROMPT }, nextPromptAboveRead())
    const { result, rerender } = renderHook(
      ({ start, trail }: { start: number | null; trail: boolean }) => usePromptAbove('slot-a', useDrawnPageStart('slot-a', start, trail)),
      { initialProps: { start: 300 as number | null, trail: false } },
    )
    expect(result.current?.message.ts).toBe('p26')
    rerender({ start: null, trail: true })
    expect(result.current?.message.ts).toBe('p26')
    rerender({ start: null, trail: false })
    expect(result.current).toBeNull()
  })

  it('follows a page start change that arrives with no rows trailing, and forgets another chat\'s start', () => {
    const { result, rerender } = renderHook(
      ({ slot, start, trail }: { slot: string; start: number | null; trail: boolean }) => useDrawnPageStart(slot, start, trail),
      { initialProps: { slot: 'slot-a', start: 300 as number | null, trail: false } },
    )
    rerender({ slot: 'slot-a', start: 200, trail: false })
    expect(result.current).toBe(200)
    rerender({ slot: 'slot-b', start: 50, trail: true })
    expect(result.current).toBe(50)
  })
})
