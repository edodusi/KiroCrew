/** The transcript's older-messages spinner (OlderMessagesSpinner): its label, its size, and the tap that ends a walk. */
import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

import { initI18n } from '../i18n'
import { i18nT } from '../i18n/t'
import OlderMessagesSpinner from '../pages/chat/OlderMessagesSpinner'
import EarlierMessagesBar from '../pages/chat/EarlierMessagesBar'

initI18n('en')

describe('OlderMessagesSpinner', () => {
  it('is one labelled status, a line tall, that no layout can anchor on', () => {
    render(<OlderMessagesSpinner />)
    const el = screen.getByRole('status', { name: i18nT('pages.chatPage.loading_earlier_messages') })
    expect(el.dataset.testid).toBe('older-messages-loading')
    expect(el.className).toContain('h-5')
    expect(el.className).not.toContain('absolute')
    expect(el.style.overflowAnchor).toBe('none')
    expect(el.className).not.toContain('cursor-pointer')
  })

  it('ends the walk on a tap, and the tap goes no further', () => {
    const onCancel = vi.fn()
    const outer = vi.fn()
    render(<button type="button" onClick={outer}><OlderMessagesSpinner onCancel={onCancel} /></button>)
    fireEvent.click(screen.getByTestId('older-messages-loading'))
    expect(onCancel).toHaveBeenCalledTimes(1)
    expect(outer).not.toHaveBeenCalled()
  })

  it('sits in the earlier-messages bar row, beside the button', () => {
    render(<EarlierMessagesBar loading failed={false} onLoad={vi.fn()} spinner={<OlderMessagesSpinner />} />)
    const row = screen.getByTestId('load-earlier-messages').parentElement!
    expect(row.contains(screen.getByTestId('older-messages-loading'))).toBe(true)
  })
})
