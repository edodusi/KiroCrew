import { Loader } from 'lucide-react'

import { i18nT } from '../../i18n/t'

/**
 * The transcript's one "older messages are loading" sign. The chat page draws
 * it in chrome, never over rows: inside the pinned prompt card while one is
 * shown, otherwise in the earlier-messages bar at the top of the list. Both
 * homes give it a line of its own height, so it appears and leaves without
 * moving the transcript.
 *
 * `onCancel`, while a card or search jump waits on the pages, ends that jump
 * on a tap. A screen reader hears the label once, as the status appears.
 */
export default function OlderMessagesSpinner({ onCancel }: { onCancel?: () => void }) {
  return (
    // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-noninteractive-element-interactions -- the tap is a pointer shortcut; a keyboard reader ends the walk with a scroll key, which the page treats the same way
    <span
      role="status"
      aria-label={i18nT('pages.chatPage.loading_earlier_messages')}
      data-testid="older-messages-loading"
      className={`shrink-0 inline-flex items-center justify-center h-5 text-muted pointer-events-auto${onCancel ? ' cursor-pointer' : ''}`}
      style={{ overflowAnchor: 'none' }}
      onClick={onCancel ? (e) => { e.stopPropagation(); onCancel() } : undefined}
    >
      <Loader size={14} className="animate-spin" aria-hidden />
    </span>
  )
}
