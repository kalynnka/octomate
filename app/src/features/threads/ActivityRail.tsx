import { useRef, useState, type ReactNode } from 'react'
import { Disclose, Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { useAgents, useChannels } from '@/lib/api/hooks'
import { channelMeta } from '@/lib/api/live'
import { useConsole } from '@/state/console'

const modes = { All: 'message', Live: 'pulse', Recent: 'clock', Archived: 'archive' }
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
}

interface RailItem {
  agentId: string | null
  channelId: string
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
    <img src={src} alt="" crossOrigin="anonymous" referrerPolicy="no-referrer" onError={() => setFailed(src)} />
  </span>
}

function FilterGroup({ title, items, selected, select, preview, onPreview }: {
  title: 'Agents' | 'Channels'
  items: { id: string; label: string; icon: ReactNode; dot?: RailItem['dot'] }[]
  selected: string[]
  select: (ids: string[]) => void
  preview: boolean
  onPreview: (show: boolean) => void
}) {
  const [expanded, setExpanded] = useState<boolean>()
  const sweep = useRef<boolean | null>(null)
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
          <Icon name={title === 'Agents' ? 'sparkles' : 'radio'} size={14} strokeWidth={1.8} />
        </span>
        <span>{title}</span><Disclose open={open} />
      </button>
      <div inert={!open} aria-hidden={!open} data-filtered={selected.length ? '' : undefined}>
        <Fold open={open}>
          {items.map(({ id, label, icon, dot }) => (
            <button type="button" key={id} className="trk-nav-button trk-filter-item" aria-pressed={selected.includes(id)}
              onMouseDown={event => {
                if (event.button !== 0) return
                event.preventDefault()
                sweep.current = !selected.includes(id)
                toggle(id)
              }}
              onMouseEnter={event => {
                if (event.buttons === 1 && sweep.current !== null && sweep.current !== selected.includes(id)) toggle(id)
              }}
              onClick={event => { if (!event.detail) toggle(id) }}>
              <span className="trk-rail-icon" aria-hidden="true" data-filter={id} data-dot={dot}>{icon}</span>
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

export function ActivityRail({ signedIn, rows, live, filters, change }: {
  signedIn: boolean
  rows: RailItem[]
  live: boolean
  filters: ThreadFilters
  change: (filters: ThreadFilters) => void
}) {
  const agents = useAgents(signedIn, false).data ?? []
  const channels = useChannels().data ?? []
  const mgmtOpen = useConsole(s => s.mgmtOpen)
  const toggleSettings = useConsole(s => s.actions.toggleSettings)
  const [preview, setPreview] = useState({ agents: false, channels: false })
  const agentDots = new Map<string, RailItem['dot']>(agents.map(agent => [agent.id, undefined]))
  const channelDots = new Map<string, RailItem['dot']>(channels.map(channel => [channel.id, undefined]))
  for (const { agentId, channelId, native, dot } of rows) {
    if (agentId && (!agentDots.get(agentId) || dot === 'attention')) agentDots.set(agentId, dot)
    if (!native && (!channelDots.get(channelId) || dot === 'attention')) channelDots.set(channelId, dot)
  }
  return (
    <nav className="trk-activity-rail" aria-label="Thread filters"
      onMouseLeave={() => setPreview({ agents: false, channels: false })}>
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
      </div>
      <button type="button" className="trk-nav-button trk-rail-settings" aria-pressed={mgmtOpen}
        disabled={!signedIn} onClick={toggleSettings} aria-label="Settings" title="Settings">
        <span className="trk-rail-icon"><Icon name="gear" size={15} strokeWidth={1.8} /></span><span>Settings</span>
      </button>
    </nav>
  )
}
