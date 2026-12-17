/**
 * Settings -> Security -> Denied commands: each rule's scope stop. A rule applies
 * in every mode from Normal up to its stop (its card shows there and that mode
 * does not answer it) and is skipped above it; Off turns it off. The row shows the
 * stop as a short chip and the slider when expanded; "Set all rules" moves every
 * rule that has a stop at once. Rules with no override card (`scope_fixed`) have
 * no stop and keep their switch. Server: `security.deny_scope`.
 */
import { useState } from 'react'
import { Lock, SlidersHorizontal } from 'lucide-react'
import { Btn, Checkbox, Slider } from '../../components/ui'
import Modal from '../../components/Modal'
import {
  DENY_SCOPE_STOPS, type DenyScopeStop, type DeniedCommandRule, type DeniedCommandsData, type DeniedUserRule,
} from '../../api/client/security'
import { i18nT } from '../../i18n/t'
import { fmtNumber } from '../../i18n/format'

/** The stop a rule turned on with no stop of its own has (`deny_scope.DEFAULT_STOP_*`). */
export const DEFAULT_DENY_STOP: DenyScopeStop = 'trust'

/** Literal call sites so the static key checker sees every key. */
export function stopLabel(stop: DenyScopeStop): string {
  switch (stop) {
    case 'off': return i18nT('pages.settings.securityPanel.denyScope.stop_off')
    case 'normal': return i18nT('pages.settings.securityPanel.denyScope.stop_normal')
    case 'approve_for_me': return i18nT('pages.settings.securityPanel.denyScope.stop_approve_for_me')
    case 'trust': return i18nT('pages.settings.securityPanel.denyScope.stop_trust')
    case 'yolo': return i18nT('pages.settings.securityPanel.denyScope.stop_yolo')
  }
}

/** Whether *rule* has a stop the owner can move (a gateway before scopes sends none). */
export function hasMovableStop(rule: DeniedCommandRule | DeniedUserRule): boolean {
  return rule.scope !== undefined && !rule.scope_fixed
}

/** The short chip a collapsed row shows: the rule's stop, YOLO in the danger color. */
export function ScopeChip({ stop }: { stop: DenyScopeStop }) {
  const tone = stop === 'yolo' ? 'text-danger border-danger/40' : stop === 'off' ? 'text-muted border-border' : 'text-text border-border'
  return (
    <span className={`shrink-0 rounded border px-1.5 py-0.5 text-[11px] ${tone}`} data-testid="deny-scope-chip">
      {stopLabel(stop)}
    </span>
  )
}

/** *stop* raised to *min* (the policy's lowest stop for a rule that is on); Off stays Off. */
export function atLeast(stop: DenyScopeStop, min: DenyScopeStop | undefined): DenyScopeStop {
  if (stop === 'off' || !min) return stop
  return DENY_SCOPE_STOPS.indexOf(stop) < DENY_SCOPE_STOPS.indexOf(min) ? min : stop
}

/** The keys that move or pick a stop on the slider. */
const stopKeys = /^(Arrow(Left|Right|Up|Down)|Home|End|Page(Up|Down))$/

/** The five-stop slider with its stop names under the track. A stop between Off
 *  and *minStop* (the policy's lowest stop) snaps up to *minStop*, and a lock line
 *  says why. */
export function ScopeSlider({ value: committed, onChange, onPick, label, disabled, markerDefault, minStop }: { value: DenyScopeStop; onChange: (next: DenyScopeStop) => void; onPick?: () => void; label: string; disabled?: boolean; markerDefault?: boolean; minStop?: DenyScopeStop }) {
  const locked = minStop !== undefined && minStop !== 'off' && minStop !== 'normal'
  // Dragging moves the knob only; the stop is sent once, when the reader lets
  // go (pointer up, key up or blur), so a drag across stops writes once.
  const [draft, setDraft] = useState<DenyScopeStop | null>(null)
  const value = draft ?? committed
  const commit = () => {
    if (draft !== null && draft !== committed) onChange(draft)
    setDraft(null)
  }
  return (
    // onPick: a press or a stop key on the slider, even on the stop it already shows.
    // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- the slider inside is the control; these only commit its release
    <div
      role="group"
      className="max-w-[520px]"
      onPointerUp={() => { commit(); onPick?.() }}
      onKeyUp={e => { commit(); if (stopKeys.test(e.key)) onPick?.() }}
      onBlur={commit}
    >
      <Slider
        value={DENY_SCOPE_STOPS.indexOf(value)}
        onChange={i => setDraft(atLeast(DENY_SCOPE_STOPS[i], minStop))}
        min={0}
        max={DENY_SCOPE_STOPS.length - 1}
        step={1}
        disabled={disabled}
        formatValue={i => stopLabel(DENY_SCOPE_STOPS[i])}
        aria-label={label}
        {...(markerDefault && { markerValue: DENY_SCOPE_STOPS.indexOf(DEFAULT_DENY_STOP), markerLabel: i18nT('pages.settings.securityPanel.denyScope.default_mark') })}
      />
      <div className="mt-1 flex justify-between text-[11px]" aria-hidden="true">
        {DENY_SCOPE_STOPS.map(stop => (
          <span key={stop} className={atLeast(stop, minStop) !== stop ? 'text-muted line-through' : stop === 'yolo' ? 'text-danger' : stop === value ? 'text-text font-semibold' : 'text-muted'}>
            {stopLabel(stop)}
          </span>
        ))}
      </div>
      {minStop && locked && (
        <p className="mt-1 flex items-center gap-1 text-[11px] text-muted" data-testid="deny-scope-min-lock">
          <Lock size={11} aria-hidden="true" />
          {i18nT('pages.settings.securityPanel.denyScope.min_lock', { stop: stopLabel(minStop) })}
        </p>
      )}
      {value === 'yolo' && (
        <p className="mt-1 text-[11px] text-danger">{i18nT('pages.settings.securityPanel.denyScope.yolo_true')}</p>
      )}
    </div>
  )
}

/** "Set all rules": a dialog with one slider that states how many rules change
 *  before Apply, which waits for a pick; rules that are off stay off unless the
 *  pick is Off, which also asks for the weakens-protection acknowledgment. */
export function SetAllRules({ dc, busy, onApply }: { dc: DeniedCommandsData | undefined; busy: boolean; onApply: (stop: DenyScopeStop) => void }) {
  const [open, setOpen] = useState(false)
  const [target, setTarget] = useState<DenyScopeStop>(DEFAULT_DENY_STOP)
  // Apply waits until the owner has picked a stop: opening the dialog moves nothing.
  const [picked, setPicked] = useState(false)
  const [ack, setAck] = useState(false)
  const rules: Array<DeniedCommandRule | DeniedUserRule> = [...(dc?.builtins ?? []), ...(dc?.user_added ?? [])]
  const movable = rules.filter(hasMovableStop)
  // The server moves only the rules that are on; a rule left off stays off. Off turns them all off.
  const targeted = target === 'off' ? movable : movable.filter(r => r.scope !== 'off')
  // The server raises each rule to the policy's lowest stop for it.
  const changed = targeted.filter(r => r.scope !== atLeast(target, r.scope_min)).length
  const close = () => { setOpen(false); setAck(false); setPicked(false); setTarget(DEFAULT_DENY_STOP) }
  const apply = () => { onApply(target); close() }
  return (
    <>
      <Btn onClick={() => setOpen(true)} disabled={!dc || movable.length === 0}>
        <SlidersHorizontal size={14} />
        {i18nT('pages.settings.securityPanel.denyScope.set_all')}
      </Btn>
      <Modal
        open={open}
        onClose={close}
        guideTrustRoot
        title={i18nT('pages.settings.securityPanel.denyScope.set_all')}
        maxWidth={560}
        footer={
          <>
            <Btn onClick={close}>{i18nT('pages.settings.securityPanel.cancel')}</Btn>
            <Btn danger={target === 'off'} primary={target !== 'off'} disabled={busy || !picked || changed === 0 || (target === 'off' && !ack)} onClick={apply}>
              {i18nT('pages.settings.securityPanel.denyScope.apply_all', { stop: stopLabel(target) })}
            </Btn>
          </>
        }
      >
        <ScopeSlider value={target} onChange={next => { setTarget(next); setAck(false) }} onPick={() => setPicked(true)} label={i18nT('pages.settings.securityPanel.denyScope.set_all')} markerDefault />
        <p className="mt-3 text-[13px] text-text" data-testid="deny-scope-set-all-count">
          {i18nT('pages.settings.securityPanel.denyScope.set_all_count', {
            changed: fmtNumber(changed),
            total: fmtNumber(targeted.length),
            kept: fmtNumber(rules.length - targeted.length),
          })}
        </p>
        {target === 'off' && (
          <label className="flex items-center gap-2.5 mt-3 cursor-pointer">
            <Checkbox checked={ack} onChange={e => setAck(e.target.checked)} />
            <span className="text-[13px] text-text">{i18nT('pages.settings.securityPanel.i_understand_this_weakens_kirocrew_s_protection')}</span>
          </label>
        )}
      </Modal>
    </>
  )
}
