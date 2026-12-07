import { Fragment, useMemo } from 'react'
import { i18nT } from '../../i18n/t'
import { PierrePatch, type PierreDiffOptions } from '../../pierre'
import { Skeleton } from '../ui'
import type { FileDiffHunk, FileDiffSummary } from '../../api/fileDiffTypes'
import ContextGap from './ContextGap'
import HunkPages, { type FileDiffHunksQuery } from './HunkPages'
import LineCutNotice from './LineCutNotice'
import OpenInEditorLink from './OpenInEditorLink'
import { gapAfter, gapBefore, gapKey, hunkOpenLine, hunkPatch } from './hunkPatch'
import type { OpenInEditor } from './useOpenInEditor'
import { useNearViewport } from './useNearViewport'

/** Rendered height of one diff row, for the placeholder an off-screen hunk
 *  holds so the scroll box keeps its length. */
const ROW_PX = 20

/** Rows of a cut line a hunk shows before its own box scrolls. */
const CUT_LINE_ROWS = 12

/**
 * One hunk. It mounts the Pierre patch surface only while it is near the
 * viewport, and otherwise holds a placeholder of its estimated height: a diff
 * of thousands of hunks then costs the browser what is on screen.
 */
function HunkCard({ hunk, fileName, path, canDownload, options, editor }: {
  hunk: FileDiffHunk
  fileName: string
  path: string
  canDownload: boolean
  options: PierreDiffOptions
  editor: OpenInEditor | null
}) {
  const [ref, near] = useNearViewport<HTMLDivElement>()
  const patch = useMemo(() => hunkPatch(fileName, hunk), [fileName, hunk])
  const rows = hunk.old_lines + hunk.new_lines + 1
  return (
    <div ref={ref} data-testid="large-diff-hunk" data-hunk={hunk.index}>
      <div className="flex items-center gap-2 px-3 h-[26px] bg-bg-elevated border-y border-border">
        <code className="flex-1 min-w-0 truncate text-[11.5px] text-muted font-mono">{hunk.header}</code>
        {editor && <OpenInEditorLink editor={editor} line={hunkOpenLine(hunk)} compact />}
      </div>
      {/* The download is the current file: a segment that only removes a line
          holds nothing of it, so it offers none. */}
      {hunk.line_cut && <LineCutNotice lineBytes={hunk.line_bytes} path={path} canDownload={canDownload && hunk.new_lines > 0} />}
      {!near && <HunkPlaceholder height={Math.min(rows, 4000) * ROW_PX} />}
      {near && !hunk.line_cut && <PierrePatch patch={patch} options={options} />}
      {/* A cut segment is one line of megabytes. Wrapped at full height it would
          push the segment after it (the other side of the same change) thousands
          of rows away, so it scrolls inside a box of a few rows. */}
      {near && hunk.line_cut && (
        <div className="overflow-auto" style={{ maxHeight: CUT_LINE_ROWS * ROW_PX }} data-testid="large-diff-hunk-cut-body">
          <PierrePatch patch={patch} options={options} />
        </div>
      )}
    </div>
  )
}

/** The slot of a hunk whose patch is not mounted. It says the lines are
 *  loading and draws row bars, so a slot the reader reaches before the patch
 *  mounts never reads as an empty or failed diff. The bars are a fixed few:
 *  a slot costs the same whatever its height. */
function HunkPlaceholder({ height }: { height: number }) {
  const bars = Math.max(0, Math.min(3, Math.floor(height / ROW_PX) - 1))
  return (
    <div className="overflow-hidden px-3" style={{ height }} data-testid="large-diff-hunk-placeholder">
      <span className="block text-[12px] text-muted" style={{ height: ROW_PX, lineHeight: `${ROW_PX}px` }}>
        {i18nT('components.largeDiff.loading_changes')}
      </span>
      {Array.from({ length: bars }).map((_, i) => (
        <div key={i} aria-hidden className="flex items-center" style={{ height: ROW_PX }}>
          <Skeleton className="h-3 w-full" style={{ maxWidth: `${70 - i * 15}%` }} />
        </div>
      ))}
    </div>
  )
}

/** Whether a hunk's line numbers are the file's own: only the `text` view keeps
 *  them, while a formatted, cell or extracted view numbers the lines it wrote. */
export function keepsSourceLines(summary: FileDiffSummary): boolean {
  return summary.view === 'text'
}

/** The paged hunks of one diff, each gap of unchanged lines between them
 *  expandable through the lines API. A hunk links to its line in the editor
 *  only where that line is the file's own. */
export default function HunkList({ summary, hunks, fileName, path, options, editor }: {
  summary: FileDiffSummary
  hunks: FileDiffHunksQuery
  fileName: string
  /** Absolute path of the file, for the download a cut line offers. */
  path: string
  options: PierreDiffOptions
  editor: OpenInEditor | null
}) {
  const list = hunks.hunks
  // Each gap already has its own bar ("Unchanged lines hidden", with the
  // buttons that expand it): the patch's "N unmodified lines" row would say
  // the same thing twice, in other words.
  const hunkOptions = useMemo<PierreDiffOptions>(() => ({ ...options, hunkSeparators: 'simple' }), [options])
  // Context comes from the new side, so a deleted file (no new side) has none.
  const contextSide = summary.new.exists
  const tail = contextSide && !hunks.hasNextPage ? gapAfter(list, summary.new.lines ?? 0) : null
  const body = (
      <div data-testid="large-diff-hunks">
        {list.map((hunk, i) => {
          const gap = contextSide ? gapBefore(list, i) : null
          return (
            <Fragment key={hunk.index}>
              {gap && <ContextGap key={gapKey(summary.diff_id, gap)} diffId={summary.diff_id} fileName={fileName} gap={gap} options={options} path={path} canDownload={summary.new.exists} />}
              <HunkCard hunk={hunk} fileName={fileName} path={path} canDownload={summary.new.exists} options={hunkOptions} editor={keepsSourceLines(summary) ? editor : null} />
            </Fragment>
          )
        })}
        {tail && <ContextGap key={gapKey(summary.diff_id, tail)} diffId={summary.diff_id} fileName={fileName} gap={tail} options={options} path={path} canDownload={summary.new.exists} />}
      </div>
  )
  return <HunkPages hunks={hunks}>{body}</HunkPages>
}
