import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { useConsole } from '@/state/console'
import { fetchRunBriefs } from '@/lib/api/client'
import { promptText } from '@/lib/api/fold'
import { useRunBriefs } from '@/lib/api/hooks'
import { markdownText } from '@/lib/markdown'
import { queryClient } from '@/lib/queryClient'
import type { ApiAgentRunBrief } from '@/lib/api/events'
import { Icon } from '@/components/Icon'
import { mono, serif } from '@/components/text'
import { groupDialRuns, type DialStation, type TimelineRun } from '@/features/timeline/model'

const BOOKMARK_STORAGE_PREFIX = 'trk-turn-bookmarks:'
/** Wait for the cursor to settle on a bar/group before fetching uncached briefs. */
const BRIEF_DWELL_MS = 220
const GROUP_SKELETON_WIDTHS = ['66%', '82%', '54%', '74%', '60%'] as const

function readBookmarks(threadId: string): string[] {
  if (!threadId) return []
  try {
    const raw = window.localStorage.getItem(`${BOOKMARK_STORAGE_PREFIX}${threadId}`)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    return Array.isArray(parsed) ? parsed.filter((id): id is string => typeof id === 'string') : []
  } catch {
    return []
  }
}

function writeBookmarks(threadId: string, ids: string[]): void {
  if (!threadId) return
  try {
    if (ids.length === 0) window.localStorage.removeItem(`${BOOKMARK_STORAGE_PREFIX}${threadId}`)
    else window.localStorage.setItem(`${BOOKMARK_STORAGE_PREFIX}${threadId}`, JSON.stringify(ids))
  } catch {
    // Storage may be unavailable in restricted browser contexts.
  }
}

/** Wave profile centered on the tuned/active station, with major 5-step dial graduations. */
function tickWave(index: number, focusIndex: number): { width: number; opacity: number } {
  const distance = Math.abs(index - focusIndex)
  if (distance === 0) return { width: 22, opacity: 1 }
  if (distance === 1) return { width: 16, opacity: 0.78 }
  if (distance === 2) return { width: 11, opacity: 0.58 }
  const major = (index + 1) % 5 === 0
  return { width: major ? 10 : 7, opacity: major ? 0.5 : 0.36 }
}

function stationContains(station: DialStation, runId: string): boolean {
  return station.kind === 'run'
    ? station.run.id === runId
    : station.runs.some((run) => run.id === runId)
}

function clockOf(iso: string | null): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

function resolveRun(run: TimelineRun, fetched: Map<string, ApiAgentRunBrief>): TimelineRun {
  const brief = run.runId ? fetched.get(run.runId) : undefined
  if (!brief) return run
  const prompt = markdownText(promptText(brief.prompt)).trim()
  const reply = markdownText(brief.reply).trim()
  return {
    ...run,
    uid: run.uid || brief.uid,
    tgt: run.tgt || `pm-${brief.uid}`,
    briefLoaded: true,
    prompt: run.prompt || prompt,
    reply: run.reply || reply,
    t: run.t || clockOf(brief.timestamp),
    timestamp: run.timestamp ?? brief.timestamp,
  }
}

/** Radio-channel wave agent-run dial along the left chat margin. Bar counts come
 *  straight from loaded conversations; briefs for unloaded runs load lazily after
 *  the cursor settles on a bar or group. */
export function TurnDial({
  threadId,
  runs,
}: {
  threadId: string
  runs: TimelineRun[]
}) {
  const revealLedgerUid = useConsole((s) => s.actions.revealLedgerUid)
  const [activeId, setActiveId] = useState<string>('')
  const [hoveredIndex, setHoveredIndex] = useState<number | null>(null)
  const [settledKey, setSettledKey] = useState<string | null>(null)
  const [bookmarks, setBookmarks] = useState<string[]>(() => readBookmarks(threadId))
  const [cardTop, setCardTop] = useState<number>(0)
  const dialRef = useRef<HTMLElement>(null)
  const railRef = useRef<HTMLDivElement>(null)
  const uidByRunId = useRef<Map<string, string>>(new Map())
  const leaveTimer = useRef<number | undefined>(undefined)

  const stations = useMemo(() => groupDialRuns(runs), [runs])
  const previewIndex = hoveredIndex !== null && hoveredIndex < stations.length ? hoveredIndex : null
  const previewStation = previewIndex !== null ? stations[previewIndex] : null

  const missingRunIds = useMemo(() => {
    if (!previewStation) return []
    const items = previewStation.kind === 'run' ? [previewStation.run] : previewStation.runs
    return items
      .filter((run) => !run.briefLoaded && run.runId !== null)
      .map((run) => run.runId!)
  }, [previewStation])

  const missingKey = missingRunIds.join(',')
  const targetKey = previewIndex !== null ? `${previewIndex}:${missingKey}` : null
  const cachedBriefs = missingKey
    ? queryClient.getQueryData<ApiAgentRunBrief[] | null>(['thread-run-briefs', threadId, missingKey])
    : undefined

  // Dwell before requesting uncached briefs so rapid sliding across the dial never fires a burst.
  useEffect(() => {
    if (targetKey === null) {
      setSettledKey(null)
      return
    }
    if (missingRunIds.length === 0 || cachedBriefs !== undefined) {
      setSettledKey(targetKey)
      return
    }
    const timer = window.setTimeout(() => setSettledKey(targetKey), BRIEF_DWELL_MS)
    return () => window.clearTimeout(timer)
  }, [targetKey, missingRunIds.length, cachedBriefs])

  const shouldFetch = targetKey !== null && settledKey === targetKey && missingRunIds.length > 0
  const { data: queryBriefs, isFetching: briefsLoading } = useRunBriefs(
    threadId,
    missingRunIds,
    shouldFetch,
  )
  const effectiveBriefs = queryBriefs ?? cachedBriefs ?? null
  const awaitingBrief = missingRunIds.length > 0 && effectiveBriefs === null
  const briefByRunId = useMemo(
    () => new Map((effectiveBriefs ?? []).map((brief) => [brief.run_id, brief] as const)),
    [effectiveBriefs],
  )

  useEffect(() => {
    for (const brief of effectiveBriefs ?? []) {
      uidByRunId.current.set(brief.run_id, brief.uid)
    }
  }, [effectiveBriefs])

  useEffect(() => {
    setBookmarks(readBookmarks(threadId))
    setHoveredIndex(null)
    setSettledKey(null)
    uidByRunId.current.clear()
  }, [threadId])

  useEffect(() => {
    const log = document.getElementById('trk-chatlog')
    if (!log || runs.length === 0) return
    let frame: number | undefined
    const measure = () => {
      frame = undefined
      if (!log.isConnected) return
      const viewport = log.getBoundingClientRect()
      if (!viewport.height) return
      const nearBottom = log.scrollHeight - log.clientHeight - log.scrollTop < 24
      if (nearBottom) {
        setActiveId(runs[runs.length - 1].id)
        return
      }
      const probe = viewport.top + viewport.height * 0.32
      let firstMounted: string | undefined
      let chosen: string | undefined
      for (const run of runs) {
        const uid = run.uid || uidByRunId.current.get(run.id)
        if (!uid) continue
        const el = document.getElementById(`pm-${uid}`)
        if (!el) continue
        firstMounted ??= run.id
        if (el.getBoundingClientRect().top <= probe) chosen = run.id
        else break
      }
      if (chosen ?? firstMounted) setActiveId((chosen ?? firstMounted)!)
    }
    const schedule = () => {
      if (frame !== undefined) return
      frame = requestAnimationFrame(measure)
    }
    measure()
    log.addEventListener('scroll', schedule, { passive: true })
    return () => {
      log.removeEventListener('scroll', schedule)
      if (frame !== undefined) cancelAnimationFrame(frame)
    }
  }, [threadId, runs])

  useEffect(() => () => window.clearTimeout(leaveTimer.current), [])

  const activeStationIndex = stations.findIndex((station) => stationContains(station, activeId))
  const resolvedActive = activeStationIndex >= 0 ? activeStationIndex : Math.max(0, stations.length - 1)

  useEffect(() => {
    if (hoveredIndex !== null || stations.length === 0) return
    const rail = railRef.current
    const activeTick = rail?.querySelector<HTMLButtonElement>('.trk-dial-tick[data-active="true"]')
    if (!rail || !activeTick) return
    const top = activeTick.offsetTop
    const bottom = top + activeTick.offsetHeight
    if (top < rail.scrollTop) rail.scrollTop = top
    else if (bottom > rail.scrollTop + rail.clientHeight) rail.scrollTop = bottom - rail.clientHeight
  }, [resolvedActive, hoveredIndex, stations.length])

  if (stations.length === 0) return null

  const focusIndex = previewIndex ?? resolvedActive
  const resolvedPreviewRun = previewStation?.kind === 'run'
    ? resolveRun(previewStation.run, briefByRunId)
    : null
  const resolvedGroupRuns = previewStation?.kind === 'group'
    ? previewStation.runs.map((run) => resolveRun(run, briefByRunId))
    : []
  const previewHeadline = previewStation
    ? (previewStation.kind === 'run' ? (resolvedPreviewRun?.prompt ?? '') : previewStation.rangeLabel)
    : ''
  const [headlineInitial = '', ...headlineRest] = previewHeadline ? Array.from(previewHeadline) : []
  const bookmarkSet = new Set(bookmarks)

  const openPreview = (index: number, tickEl: HTMLElement) => {
    window.clearTimeout(leaveTimer.current)
    setHoveredIndex(index)
    const dialRect = dialRef.current?.getBoundingClientRect()
    const hostRect = dialRef.current?.parentElement?.getBoundingClientRect()
    const tickRect = tickEl.getBoundingClientRect()
    if (!dialRect) return
    const rawCenter = tickRect.top - dialRect.top + tickRect.height / 2
    if (!hostRect) {
      setCardTop(rawCenter)
      return
    }
    const station = stations[index]
    const desiredMargin = station?.kind === 'group' ? 168 : 92
    const margin = Math.min(desiredMargin, Math.max(24, hostRect.height / 2 - 12))
    const minTop = hostRect.top - dialRect.top + margin
    const maxTop = hostRect.bottom - dialRect.top - margin
    setCardTop(minTop <= maxTop ? Math.max(minTop, Math.min(maxTop, rawCenter)) : rawCenter)
  }

  const scheduleClose = () => {
    window.clearTimeout(leaveTimer.current)
    leaveTimer.current = window.setTimeout(() => setHoveredIndex(null), 130)
  }

  const toggleBookmark = (id: string) => {
    setBookmarks((current) => {
      const next = current.includes(id) ? current.filter((item) => item !== id) : [...current, id]
      writeBookmarks(threadId, next)
      return next
    })
  }

  const jump = async (run: TimelineRun) => {
    const resolved = resolveRun(run, briefByRunId)
    setActiveId(resolved.id)
    let targetUid = resolved.uid || uidByRunId.current.get(resolved.id) || ''
    if (!targetUid && resolved.runId && threadId) {
      const briefs = await fetchRunBriefs(threadId, [resolved.runId]).catch(() => null)
      targetUid = briefs?.[0]?.uid ?? ''
    }
    if (targetUid) {
      uidByRunId.current.set(resolved.id, targetUid)
      void revealLedgerUid(targetUid)
    }
  }

  return (
    <nav
      ref={dialRef}
      className="trk-turn-dial"
      aria-label="Thread turn dial"
      data-open={previewStation ? 'true' : undefined}
      onMouseEnter={() => window.clearTimeout(leaveTimer.current)}
      onMouseLeave={scheduleClose}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setHoveredIndex(null)
      }}
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          setHoveredIndex(null)
          return
        }
        if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
        const buttons = railRef.current?.querySelectorAll<HTMLButtonElement>('.trk-dial-tick')
        if (!buttons?.length) return
        const current = [...buttons].findIndex((button) => button === document.activeElement)
        if (current < 0) return
        event.preventDefault()
        const next = event.key === 'ArrowDown'
          ? Math.min(buttons.length - 1, current + 1)
          : Math.max(0, current - 1)
        buttons[next].focus()
      }}
    >
      <div ref={railRef} className="trk-dial-rail trk-quiet-scroll">
        {stations.map((station, index) => {
          const { width, opacity } = tickWave(index, focusIndex)
          const isActive = index === resolvedActive
          const isFocus = index === focusIndex
          const isGroup = station.kind === 'group'
          const bookmarked = isGroup
            ? station.runs.some((run) => bookmarkSet.has(run.id))
            : bookmarkSet.has(station.run.id)
          const live = isGroup ? station.runs.some((run) => run.live) : station.run.live
          const attention = isGroup ? station.runs.some((run) => run.attention) : station.run.attention
          const label = isGroup
            ? `${station.rangeLabel} (${station.runs.length} runs)${bookmarked ? ' (bookmarked)' : ''}`
            : `CH ${String(station.run.index).padStart(2, '0')}${bookmarked ? ' (bookmarked)' : ''}${station.run.prompt ? `: ${station.run.prompt}` : ''}`
          return (
            <button
              key={station.key}
              type="button"
              className="trk-dial-tick"
              aria-label={label}
              aria-current={isActive ? 'location' : undefined}
              data-group={isGroup ? 'true' : undefined}
              data-active={isActive ? 'true' : undefined}
              data-focus={isFocus ? 'true' : undefined}
              data-bookmarked={bookmarked ? 'true' : undefined}
              data-live={live ? 'true' : undefined}
              style={{ '--dial-w': `${width}px`, '--dial-o': String(opacity) } as CSSProperties}
              onMouseEnter={(event) => openPreview(index, event.currentTarget)}
              onFocus={(event) => openPreview(index, event.currentTarget)}
              onClick={() => void jump(isGroup ? station.runs[0] : station.run)}
            >
              <span className="trk-dial-bar" aria-hidden="true" />
              {(bookmarked || attention) && (
                <i
                  className="trk-dial-pip"
                  aria-hidden="true"
                  data-attention={attention ? 'true' : undefined}
                />
              )}
            </button>
          )
        })}
      </div>
      {previewStation && (
        <>
          <span className="trk-dial-bridge" aria-hidden="true" />
          <div
            className={previewStation.kind === 'group' ? 'trk-dial-card trk-dial-card-group' : 'trk-dial-card'}
            role="region"
            aria-label={
              previewStation.kind === 'run' && resolvedPreviewRun
                ? `Channel ${String(resolvedPreviewRun.index).padStart(2, '0')} preview`
                : previewStation.kind === 'group'
                  ? `${previewStation.rangeLabel} (${previewStation.runs.length} runs)`
                  : 'Run preview'
            }
            aria-busy={awaitingBrief || briefsLoading ? 'true' : undefined}
            data-bookmarked={
              previewStation.kind === 'run' && resolvedPreviewRun && bookmarkSet.has(resolvedPreviewRun.id)
                ? 'true'
                : undefined
            }
            style={{ top: cardTop }}
          >
            {previewStation.kind === 'run' && resolvedPreviewRun ? (
              awaitingBrief && !previewHeadline ? (
                <div className="trk-dial-skeleton" aria-label="Loading run brief">
                  <div className="trk-dial-upper-row">
                    <div className="trk-dial-skeleton-prompt">
                      <div className="trk-dial-skeleton-line-row">
                        <span className="trk-dial-skeleton-initial" />
                        <span className="lt-skeleton trk-dial-skeleton-bar" style={{ width: '78%' }} />
                      </div>
                      <span className="lt-skeleton trk-dial-skeleton-bar" style={{ width: '54%' }} />
                    </div>
                    <button
                      type="button"
                      className="trk-dial-bookmark"
                      aria-label={bookmarkSet.has(resolvedPreviewRun.id) ? 'Remove bookmark' : 'Bookmark turn'}
                      aria-pressed={bookmarkSet.has(resolvedPreviewRun.id)}
                      title={bookmarkSet.has(resolvedPreviewRun.id) ? 'Remove bookmark' : 'Bookmark turn'}
                      onClick={(event) => {
                        event.stopPropagation()
                        toggleBookmark(resolvedPreviewRun.id)
                      }}
                    >
                      <Icon name={bookmarkSet.has(resolvedPreviewRun.id) ? 'bookmarkFilled' : 'bookmark'} size={13} strokeWidth={1.8} />
                    </button>
                  </div>
                  <div className="trk-dial-skeleton-reply">
                    <span className="lt-skeleton trk-dial-skeleton-sub" style={{ width: '92%' }} />
                    <span className="lt-skeleton trk-dial-skeleton-sub" style={{ width: '76%' }} />
                    <span className="lt-skeleton trk-dial-skeleton-sub" style={{ width: '48%' }} />
                  </div>
                </div>
              ) : (
                <div key={resolvedPreviewRun.id} className="trk-dial-card-body">
                  <div className="trk-dial-upper-row">
                    <button
                      type="button"
                      className="trk-dial-upper-hit"
                      onClick={() => {
                        void jump(resolvedPreviewRun)
                        setHoveredIndex(null)
                      }}
                    >
                      <span className="trk-dial-prompt">
                        {headlineInitial && (
                          <span className="trk-dial-prompt-initial">{headlineInitial.toUpperCase()}</span>
                        )}
                        {headlineRest.join('') || (previewHeadline ? '' : `Run ${resolvedPreviewRun.index}`)}
                      </span>
                    </button>
                    <button
                      type="button"
                      className="trk-dial-bookmark"
                      aria-label={bookmarkSet.has(resolvedPreviewRun.id) ? 'Remove bookmark' : 'Bookmark turn'}
                      aria-pressed={bookmarkSet.has(resolvedPreviewRun.id)}
                      title={bookmarkSet.has(resolvedPreviewRun.id) ? 'Remove bookmark' : 'Bookmark turn'}
                      onClick={(event) => {
                        event.stopPropagation()
                        toggleBookmark(resolvedPreviewRun.id)
                      }}
                    >
                      <Icon name={bookmarkSet.has(resolvedPreviewRun.id) ? 'bookmarkFilled' : 'bookmark'} size={13} strokeWidth={1.8} />
                    </button>
                  </div>
                  {resolvedPreviewRun.reply && (
                    <button
                      type="button"
                      className="trk-dial-reply-hit"
                      onClick={() => {
                        void jump(resolvedPreviewRun)
                        setHoveredIndex(null)
                      }}
                    >
                      <span className="trk-dial-reply" style={serif(12)}>{resolvedPreviewRun.reply}</span>
                    </button>
                  )}
                </div>
              )
            ) : previewStation.kind === 'group' ? (
              <div key={previewStation.key} className="trk-dial-card-body">
                <div className="trk-dial-group-head">
                  <span className="trk-dial-group-range">
                    {headlineInitial && (
                      <span className="trk-dial-prompt-initial">{headlineInitial.toUpperCase()}</span>
                    )}
                    {headlineRest.join('')}
                  </span>
                  <span className="trk-dial-group-count" style={mono(9)}>
                    {previewStation.runs.length} runs
                  </span>
                </div>
                <div className="trk-dial-group-list trk-quiet-scroll">
                  {resolvedGroupRuns.map((run, rowIdx) => {
                    const bookmarked = bookmarkSet.has(run.id)
                    const isCurrent = run.id === activeId
                    const showRowSkeleton = !run.prompt && awaitingBrief
                    return (
                      <div
                        key={run.id}
                        className="trk-dial-group-row"
                        data-active={isCurrent ? 'true' : undefined}
                        data-bookmarked={bookmarked ? 'true' : undefined}
                      >
                        <button
                          type="button"
                          className="trk-dial-group-hit"
                          onClick={() => {
                            void jump(run)
                            setHoveredIndex(null)
                          }}
                        >
                          {run.t && (
                            <span className="trk-dial-group-time" style={mono(10)}>{run.t}</span>
                          )}
                          {showRowSkeleton ? (
                            <span
                              className="lt-skeleton trk-dial-group-skeleton"
                              style={{ width: GROUP_SKELETON_WIDTHS[rowIdx % GROUP_SKELETON_WIDTHS.length] }}
                            />
                          ) : (
                            <span className="trk-dial-group-prompt">
                              {run.prompt || `Run ${run.index}`}
                            </span>
                          )}
                        </button>
                        <button
                          type="button"
                          className="trk-dial-bookmark trk-dial-group-bookmark"
                          aria-label={bookmarked ? 'Remove bookmark' : 'Bookmark turn'}
                          aria-pressed={bookmarked}
                          title={bookmarked ? 'Remove bookmark' : 'Bookmark turn'}
                          onClick={(event) => {
                            event.stopPropagation()
                            toggleBookmark(run.id)
                          }}
                        >
                          <Icon name={bookmarked ? 'bookmarkFilled' : 'bookmark'} size={12} strokeWidth={1.8} />
                        </button>
                      </div>
                    )
                  })}
                </div>
              </div>
            ) : null}
          </div>
        </>
      )}
    </nav>
  )
}
