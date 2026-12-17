/** The pinned card's jump to a prompt above the loaded rows: the card's prompt while the rows trail (useDrawnPageStart). */
import { describe, it, expect, beforeEach } from 'vitest'
import { renderHook } from '@testing-library/react'

import type { ChatMessage } from '../types'
import { useDrawnPageStart } from '../hooks/useDrawnPageStart'
import { notePromptAbove, nextPromptAboveRead, resetPromptAboveForTests, usePromptAbove } from '../api/promptAbove'

const msg = (role: string, ts: string, mid: string) =>
  ({ role, content: `${role} ${ts}`, ts, cls: '', meta: { mid } }) as unknown as ChatMessage

beforeEach(() => { resetPromptAboveForTests() })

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
