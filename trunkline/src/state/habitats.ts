import { create } from 'zustand'
import { apiFetch, refuse } from '@/lib/api/auth'

interface HabitatObservation {
  user_id: string
  habitat: string
  name: string
  sequence: number
  updated_at: string
  invocation_id: string | null
  thread_id: string | null
}

export type HabitatEvent = HabitatObservation & (
  | { event_kind: 'habitat_progress'; phase: 'unknown' | 'preparing' | 'starting' | 'ready' | 'stopping' | 'stopped' }
  | { event_kind: 'habitat_failed'; phase: 'failed'; message: string }
)

export interface HabitatStatus {
  name: string
  type: 'native' | 'workspace' | 'hosted'
  provider: 'native' | 'srt' | 'sbx' | 'bubblewrap'
  project_scoped?: boolean
  device_access?: boolean
  project_name?: string | null
  event: HabitatEvent | null
}

interface HabitatState {
  habitats: HabitatStatus[]
  connection: 'connecting' | 'live' | 'disconnected'
  attempt: number
  reconnect(): void
}

export const useHabitats = create<HabitatState>()(set => ({
  habitats: [], connection: 'connecting', attempt: 0,
  reconnect: () => set(state => ({ attempt: state.attempt + 1 })),
}))

function applyObservation(event: HabitatEvent) {
  useHabitats.setState(state => {
    const previous = state.habitats.find(row => row.name === event.name)
    if (!previous || (previous.event?.sequence ?? -1) >= event.sequence) return state
    return { habitats: state.habitats.map(row => row.name === event.name ? { ...row, event } : row) }
  })
}

export async function releaseHabitat(name: string) {
  const response = await apiFetch(`/api/habitats/${encodeURIComponent(name)}/runtime`, { method: 'DELETE' })
  if (!response.ok) return refuse(response)
  const event = await response.json() as HabitatEvent
  applyObservation(event)
  return event
}

/** Show the inventory immediately; read again after subscribing to close the event gap. */
export function watchHabitats(): () => void {
  let stopped = false
  let socket: WebSocket | undefined
  let snapshot: AbortController | undefined
  let timeout: ReturnType<typeof setTimeout> | undefined

  const connect = () => {
    if (stopped || document.visibilityState !== 'visible' || socket) return
    useHabitats.setState({ connection: 'connecting' })
    const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
    const current = new WebSocket(`${scheme}://${location.host}/api/habitats/live`)
    socket = current
    let reading = new AbortController()
    snapshot = reading
    let opened = false
    let updates = Promise.resolve()
    const fail = () => {
      if (stopped || socket !== current) return
      socket = undefined
      clearTimeout(timeout)
      reading.abort()
      useHabitats.setState({ connection: 'disconnected' })
      current.close()
    }
    timeout = setTimeout(fail, 10_000)
    void apiFetch('/api/habitats', { signal: reading.signal }).then(async response => {
      if (!response.ok) throw new Error(`Habitat snapshot failed: ${response.status}`)
      const habitats = await response.json() as HabitatStatus[]
      if (stopped || socket !== current || opened) return
      useHabitats.setState({ habitats })
    }).catch(() => { if (!opened) fail() })
    current.onopen = () => {
      if (stopped || socket !== current) return
      opened = true
      reading.abort()
      reading = new AbortController()
      snapshot = reading
      updates = (async () => {
        const response = await apiFetch('/api/habitats', { signal: reading.signal })
        if (!response.ok) throw new Error(`Habitat snapshot failed: ${response.status}`)
        const habitats = await response.json() as HabitatStatus[]
        if (stopped || socket !== current) return
        clearTimeout(timeout)
        // A fresh snapshot replaces sequences from the previous manager lifetime.
        useHabitats.setState({ habitats, connection: 'live' })
      })().catch(fail)
    }
    current.onmessage = message => {
      const event = JSON.parse(String(message.data)) as HabitatEvent
      updates = updates.then(async () => {
        if (stopped || socket !== current) return
        if (event.name.includes('@') && !useHabitats.getState().habitats.some(row => row.name === event.name)) {
          const response = await apiFetch('/api/habitats', { signal: reading.signal })
          if (!response.ok) throw new Error(`Habitat snapshot failed: ${response.status}`)
          const habitats = await response.json() as HabitatStatus[]
          if (stopped || socket !== current) return
          useHabitats.setState({ habitats })
        }
        applyObservation(event)
      }).catch(fail)
    }
    current.onerror = fail
    current.onclose = fail
  }

  connect()
  const unwatch = useHabitats.subscribe((state, previous) => {
    if (state.attempt !== previous.attempt) connect()
  })
  document.addEventListener('visibilitychange', connect)
  window.addEventListener('focus', connect)
  return () => {
    stopped = true
    unwatch()
    clearTimeout(timeout)
    snapshot?.abort()
    socket?.close()
    document.removeEventListener('visibilitychange', connect)
    window.removeEventListener('focus', connect)
    useHabitats.setState({ habitats: [], connection: 'connecting' })
  }
}
