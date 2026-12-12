import { Icon } from '@/components/Icon'
import { useConsole } from '@/state/console'
import { sidebarTitles, useWorkbench } from '@/state/workbench'

export function SidebarToggle({ expanded }: { expanded: boolean }) {
  const title = useWorkbench(s => sidebarTitles[s.sidebar]) + ' panel'
  const toggleTrace = useConsole(s => s.actions.toggleTrace)
  return <button type="button" className="hov-ink-wash trk-head-icon" title={title} aria-label={title}
    aria-controls="trk-trace-panel" aria-expanded={expanded} onClick={() => {
      toggleTrace()
      requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('[aria-controls="trk-trace-panel"]')?.focus())
    }}>
    <Icon name="panelRight" size={13} />
  </button>
}
