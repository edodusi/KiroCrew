/**
 * Bot messaging in the UI: whether it is on, React Query reads over
 * `botMessagingApi`, the actions, and the view state (which channel is open).
 *
 * It is on with the `bot_messaging` Feature Preview (`PREVIEW_BOT_MESSAGING`, kept by the
 * gateway as `dashboard.feature_previews.bot_messaging`), or with the dev mock
 * (`BOT_MESSAGING_MOCK`). Off, nothing of it shows: no Channels section in the
 * Bot list and no request to its routes. Channels sit in the Bot list on
 * /members above the Bots, Slack style; a channel opens over the main chat column.
 */
import { createContext, useContext, useEffect, useSyncExternalStore } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { usePreviewFlag } from '../../../hooks/usePreviewFlag'
import { PREVIEW_BOT_MESSAGING, PREVIEW_MCP_EVENTS } from '../../../utils/previewFlags'
import { BOT_MESSAGING_MOCK, botMessagingApi, type Conversation, type ListenMode, type NewChannel } from './botMessagingApi'

/** Whether bot messaging shows: its Feature Preview with MCP events on, or the dev mock. */
export function useBotMessagingOn(): boolean {
  // It needs MCP events (`PREVIEW_REQUIRES`); a saved "on" without it stays hidden.
  const on = usePreviewFlag(PREVIEW_BOT_MESSAGING)
  const events = usePreviewFlag(PREVIEW_MCP_EVENTS)
  return (on && events) || BOT_MESSAGING_MOCK
}

// ── Reads ────────────────────────────────────────────────────────────────

const KEY = ['botMessaging'] as const
const keys = {
  users: [...KEY, 'users'] as const,
  conversations: [...KEY, 'conversations'] as const,
  messages: (id: string) => [...KEY, 'messages', id] as const,
  status: [...KEY, 'status'] as const,
}

/** Any change the API reports refetches what is on screen. */
function useLive() {
  const qc = useQueryClient()
  const on = useBotMessagingOn()
  useEffect(() => on ? botMessagingApi.subscribe(() => { void qc.invalidateQueries({ queryKey: KEY }) }) : undefined, [qc, on])
}

export function useBotMessagingUsers() {
  const on = useBotMessagingOn()
  const { data } = useQuery({ queryKey: keys.users, queryFn: () => botMessagingApi.listUsers(), enabled: on, staleTime: Infinity })
  const users = data?.users ?? {}
  return {
    me: data?.me ?? '',
    users,
    name: (id: string) => users[id]?.name ?? id,
    isBot: (id: string) => users[id]?.kind === 'bot',
  }
}

export function useConversations(): Conversation[] {
  useLive()
  const on = useBotMessagingOn()
  const { data } = useQuery({ queryKey: keys.conversations, queryFn: () => botMessagingApi.listConversations(), enabled: on })
  return data ?? []
}

export function useConversation(id: string | null): Conversation | undefined {
  return useConversations().find(c => c.id === id)
}

export function useMessages(id: string) {
  useLive()
  const on = useBotMessagingOn()
  return useQuery({ queryKey: keys.messages(id), queryFn: () => botMessagingApi.listMessages(id), enabled: on }).data ?? []
}

/** Whether the last read of the channel list, or of channel *id*'s messages, failed. */
export function useBotMessagingReadFailed(id: string | null): boolean {
  const on = useBotMessagingOn()
  const conversations = useQuery({ queryKey: keys.conversations, queryFn: () => botMessagingApi.listConversations(), enabled: on })
  const messages = useQuery({ queryKey: keys.messages(id ?? ''), queryFn: () => botMessagingApi.listMessages(id ?? ''), enabled: on && !!id })
  return conversations.isError || (!!id && messages.isError)
}

export function useBotMessagingStatus() {
  const on = useBotMessagingOn()
  return useQuery({ queryKey: keys.status, queryFn: () => botMessagingApi.getStatus(), enabled: on }).data
}

// ── Actions ──────────────────────────────────────────────────────────────

/** Each action calls the API, then refetches; a real route need not echo an event. */
export function useBotMessagingActions() {
  const qc = useQueryClient()
  const after = async <T>(p: Promise<T>): Promise<T> => {
    try { return await p } finally { void qc.invalidateQueries({ queryKey: KEY }) }
  }
  return {
    post: (id: string, text: string) => after(botMessagingApi.postMessage(id, text)),
    markRead: (id: string) => after(botMessagingApi.markRead(id)),
    toggleReaction: (id: string, messageId: number, name: string, mine: boolean) =>
      after(mine ? botMessagingApi.removeReaction(id, messageId, name) : botMessagingApi.addReaction(id, messageId, name)),
    createChannel: (channel: NewChannel) => after(botMessagingApi.createChannel(channel)),
    addMember: (id: string, who: string) => after(botMessagingApi.addMember(id, who)),
    removeMember: (id: string, who: string) => after(botMessagingApi.removeMember(id, who)),
    setListenMode: (id: string, bot: string, mode: ListenMode) => after(botMessagingApi.setListenMode(id, bot, mode)),
  }
}

// ── View state (not data: never goes through the API) ────────────────────

interface View {
  /** The channel open over the main chat column, or null. */
  open: string | null
  newOpen: boolean
}
let view: View = { open: null, newOpen: false }
const viewListeners = new Set<() => void>()
const setView = (next: Partial<View>) => { view = { ...view, ...next }; viewListeners.forEach(l => l()) }
const subscribeView = (l: () => void) => { viewListeners.add(l); return () => { viewListeners.delete(l) } }

export function useBotMessagingView(): View {
  return useSyncExternalStore(subscribeView, () => view)
}

export const botMessagingView = {
  openChannel(id: string) { setView({ open: id }) },
  close() { setView({ open: null }) },
  setNewOpen(newOpen: boolean) { setView({ newOpen }) },
}

/** The channel open over the main column, or null. Only the Channels rows open
 *  one, and they show only while bot messaging is on, so it is null while it is off. */
export function useOpenChannel(): string | null {
  return useBotMessagingView().open
}

/** A Bot was picked: the channel over its chat steps aside. */
export function closeOpenChannel() {
  botMessagingView.close()
}

/** While a channel covers the main column, the element in its header the
 *  folded Bot switcher moves into, so the switcher stays reachable; else null. */
export const BotMessagingSwitcherSlot = createContext<HTMLElement | null>(null)
export const useBotMessagingSwitcherSlot = () => useContext(BotMessagingSwitcherSlot)
