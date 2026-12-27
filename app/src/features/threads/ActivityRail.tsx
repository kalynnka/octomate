import { useRef, useState, type ReactNode } from 'react'
import { Disclose, Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import type { ApiProjectInfo } from '@/lib/api/events'
import { useAgents, useChannels } from '@/lib/api/hooks'
import { channelMeta } from '@/lib/api/live'
import { useAuth } from '@/state/auth'
import { useConsole, type SidebarFilter } from '@/state/console'

const modes = { All: 'message', Live: 'pulse', Recent: 'clock', Archived: 'archive' }
const filterIcons = { Agents: 'sparkles', Channels: 'radio', Projects: 'folder' }
const channelIcons: Record<string, string> = {
  trunkline: 'waypoints', slack: 'slack', lark: 'lark', discord: 'discord', napcat: 'napcat', vercel: 'vercel', acp: 'arrowRightLeft',
}
const agentLabels: Record<string, string> = { dsh: 'DeepSeek', agy: 'Antigrav', codex_acp: 'Codex ACP' }
const agentIcons: Record<string, string> = {
  codex: '/agent-icons/openai.svg', claude: '/agent-icons/claude.svg',
  deepseek: '/agent-icons/deepseek.svg', dsh: '/agent-icons/deepseek.svg',
}

export interface ThreadFilters {
  mode: keyof typeof modes
  agents: string[]
  channels: string[]
  projectIds: string[]
}

interface RailItem {
  agentId: string | null
  channelId: string
  projectId: string | null
  native: boolean
  dot?: 'live' | 'attention'
}

function AgentMark({ id, url }: { id: string; url?: string | null }) {
  const [failed, setFailed] = useState<string>()
  const src = url ?? agentIcons[id]
  if (!src || failed === src) {
    const icon = id === 'inkling' ? 'wandSparkles' : id === 'agy' || id === 'antigravity' ? 'antigravity' : 'terminal'
    return <Icon name={icon} size={15} strokeWidth={1.8} />
  }
  return <span className="trk-agent-icon" data-agent={id} style={{ maskImage: `url(${JSON.stringify(src)})` }}>
    <img src={src} alt="" draggable={false} crossOrigin="anonymous" referrerPolicy="no-referrer" onError={() => setFailed(src)} />
  </span>
}

function FilterGroup({ title, items, selected, select, preview, onPreview }: {
  title: SidebarFilter
  items: { id: string; label: string; icon: ReactNode; dot?: RailItem['dot'] }[]
  selected: string[]
  select: (ids: string[]) => void
  preview: boolean
  onPreview: (show: boolean) => void
}) {
  const [expanded, setExpanded] = useState<boolean>()
  const sweep = useRef<boolean | null>(null)
  const [drag, setDrag] = useState<string>()
  const [target, setTarget] = useState<string>()
  const userId = useAuth(s => s.user?.id)
  const saved = useConsole(s => userId ? s.sidebarPrefs.filterOrder?.[userId]?.[title] : undefined)
  const setFilterOrder = useConsole(s => s.actions.setFilterOrder)
  const byId = new Map(items.map(item => [item.id, item]))
  const order = [...new Set([...(saved ?? []), ...byId.keys()])]
  const visible = order.filter(id => byId.has(id)).map(id => byId.get(id)!)
  const movable = !!userId && visible.length > 1
  const move = (id: string, index: number) => {
    const ids = visible.map(item => item.id)
    const from = ids.indexOf(id)
    if (!userId || from < 0 || from === index || !visible[index]) return
    ids.splice(from, 1)
    ids.splice(index, 0, id)
    let slot = 0
    setFilterOrder(userId, title, order.map(key => byId.has(key) ? ids[slot++] : key))
  }
  const heldOpen = expanded ?? selected.length > 0
  const open = preview || heldOpen
  const dot = items.some(item => item.dot === 'attention') ? 'attention' : items.some(item => item.dot) ? 'live' : undefined
  const toggle = (id: string) => select(selected.includes(id) ? selected.filter(key => key !== id) : [...selected, id])
  return (
    <div className="trk-filter-group" onMouseLeave={() => { sweep.current = null }} onPointerEnter={event => {
      if (event.pointerType === 'mouse') onPreview(true)
    }}>
      <button type="button" className="trk-nav-button trk-filter-toggle" aria-expanded={open}
        onClick={() => { setExpanded(!heldOpen); onPreview(false) }}>
        <span className="trk-rail-icon" data-dot={!open ? dot : undefined}>
          <Icon name={filterIcons[title]} size={14} strokeWidth={1.8} />
        </span>
        <span>{title}</span><Disclose open={open} />
      </button>
      <div inert={!open} aria-hidden={!open} data-filtered={selected.length ? '' : undefined}>
        <Fold open={open}>
          {visible.map(({ id, label, icon, dot }, index) => (
            <button type="button" key={id} className="trk-nav-button trk-filter-item"
              title={title === 'Projects' ? label : undefined} aria-pressed={selected.includes(id)}
              aria-keyshortcuts={movable ? 'Alt+ArrowUp Alt+ArrowDown' : undefined}
              data-drop={target === id && drag ? (visible.findIndex(item => item.id === drag) < index ? 'after' : 'before') : undefined}
              onKeyDown={event => {
                if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return
                event.preventDefault()
                move(id, index + (event.key === 'ArrowUp' ? -1 : 1))
              }}
              onDragOver={event => {
                if (!drag || drag === id) return
                event.preventDefault()
                event.dataTransfer.dropEffect = 'move'
                setTarget(id)
              }}
              onDragLeave={() => setTarget(undefined)}
              onDrop={event => {
                if (!drag) return
                event.preventDefault()
                move(drag, index)
                setTarget(undefined)
              }}
              onMouseDown={event => {
                if (event.button !== 0) return
                event.preventDefault()
                sweep.current = !selected.includes(id)
                toggle(id)
              }}
              onMouseEnter={event => {
                if (event.buttons === 1 && sweep.current !== null && sweep.current !== selected.includes(id)) toggle(id)
              }}
              onClick={event => { if (!event.detail || sweep.current === null) toggle(id) }}>
              <span className="trk-rail-icon" aria-hidden="true" data-filter={id} data-dot={dot}
                draggable={movable} title={movable ? `${label} · Drag or press Alt + ↑ / ↓ to reorder` : undefined}
                onMouseDown={event => { sweep.current = null; event.stopPropagation() }}
                onDragStart={event => {
                  setDrag(id)
                  event.dataTransfer.effectAllowed = 'move'
                  event.dataTransfer.setData('application/x-octomate-filter', id)
                }}
                onDragEnd={() => { setDrag(undefined); setTarget(undefined) }}>
                {icon}
              </span>
              <span>{label}</span>
            </button>
          ))}
          {selected.length > 0 && <button type="button" className="trk-nav-button trk-filter-clear"
            aria-label={`Clear ${title.toLowerCase()}`} onClick={() => select([])}>
            <span className="trk-rail-icon"><Icon name="close" size={12} /></span><span>Clear</span>
          </button>}
        </Fold>
      </div>
    </div>
  )
}

export function ActivityRail({ signedIn, rows, projects, live, filters, change }: {
  signedIn: boolean
  rows: RailItem[]
  projects: ApiProjectInfo[]
  live: boolean
  filters: ThreadFilters
  change: (filters: ThreadFilters) => void
}) {
  const agents = useAgents(signedIn, false).data ?? []
  const channels = useChannels().data ?? []
  const mgmtOpen = useConsole(s => s.mgmtOpen)
  const toggleSettings = useConsole(s => s.actions.toggleSettings)
  const [preview, setPreview] = useState({ agents: false, channels: false, projects: false })
  const agentDots = new Map<string, RailItem['dot']>(agents.map(agent => [agent.id, undefined]))
  const channelDots = new Map<string, RailItem['dot']>(channels.map(channel => [channel.id, undefined]))
  const projectDots = new Map<string, RailItem['dot']>()
  for (const { agentId, channelId, projectId, native, dot } of rows) {
    if (projectId && (!projectDots.get(projectId) || dot === 'attention')) projectDots.set(projectId, dot)
    if (agentId && (!agentDots.get(agentId) || dot === 'attention')) agentDots.set(agentId, dot)
    if (!native && (!channelDots.get(channelId) || dot === 'attention')) channelDots.set(channelId, dot)
  }
  return (
    <nav className="trk-activity-rail" aria-label="Thread filters"
      onMouseLeave={() => setPreview({ agents: false, channels: false, projects: false })}>
      <div className="trk-quiet-scroll">
        {(Object.keys(modes) as (keyof typeof modes)[]).map(mode => (
          <button key={mode} type="button" className="trk-nav-button trk-rail-mode"
            aria-pressed={filters.mode === mode} onClick={() => change({ ...filters, mode })}>
            <span className="trk-rail-icon" aria-hidden="true" data-dot={mode === 'Live' && live ? 'live' : undefined}>
              <Icon name={modes[mode]} size={16} strokeWidth={1.8} />
            </span>
            <span>{mode}</span>
          </button>
        ))}
        <FilterGroup title="Agents" preview={preview.agents} onPreview={agents => setPreview({ ...preview, agents })}
          selected={filters.agents} select={agents => change({ ...filters, agents })}
          items={[...agentDots].sort(([a], [b]) => Number(a === 'inkling') - Number(b === 'inkling')).map(([id, dot]) => ({
            id, dot, label: agentLabels[id] ?? channelMeta(id).label,
            icon: <AgentMark id={id} url={agents.find(agent => agent.id === id)?.icon_url} />,
          }))} />
        <FilterGroup title="Channels" preview={preview.channels} onPreview={channels => setPreview({ ...preview, channels })}
          selected={filters.channels} select={channels => change({ ...filters, channels })}
          items={[...channelDots].map(([id, dot]) => {
            const kind = channels.find(channel => channel.id === id)?.kind?.replace(/Tentacle$/, '').toLowerCase()
            const icon = channelIcons[kind ?? id] ?? channelIcons[id] ?? 'message'
            return { id, dot, label: channelMeta(id).label, icon: <Icon name={icon} size={icon === 'slack' ? 14 : 16} strokeWidth={1.8} /> }
          })} />
        {projects.length > 0 && <FilterGroup title="Projects" preview={preview.projects}
          onPreview={projects => setPreview({ ...preview, projects })}
          selected={filters.projectIds} select={projectIds => change({ ...filters, projectIds })}
          items={projects.map(({ id, name }) => ({
            id, label: name, dot: projectDots.get(id),
            icon: <span className="trk-project-mark">{[...name].slice(0, 2).join('')}</span>,
          }))} />}
      </div>
      <button type="button" className="trk-nav-button trk-rail-settings" aria-pressed={mgmtOpen}
        disabled={!signedIn} onClick={toggleSettings} aria-label="Settings" title="Settings">
        <span className="trk-rail-icon"><Icon name="gear" size={15} strokeWidth={1.8} /></span><span>Settings</span>
      </button>
    </nav>
  )
}
