import { test, expect } from '@playwright/test'

for (const zoom of [0.9, 1.3]) {
  for (const source of ['chat', 'timeline'] as const) {
    test(`scroll sync follows between rows from ${source} at ${zoom} zoom`, async ({ page }) => {
      await page.goto('/tests/browser/markdown.html')
      const offset = await page.evaluateHandle(async zoom => {
        const modulePath = '/src/state/console.ts'
        const { syncRails } = await import(modulePath)
        document.documentElement.style.zoom = String(zoom)
        const host = document.createElement('div')
        host.style.cssText = 'position:fixed;inset:0;display:flex;background:white'
        document.body.append(host)
        for (const source of ['chat', 'timeline'] as const) {
          const pane = document.createElement('div')
          pane.id = source === 'chat' ? 'trk-chatlog' : 'trk-timeline'
          pane.style.cssText = 'height:400px;width:300px;padding:0;overflow:auto;overflow-anchor:none;flex-shrink:0'
          const content = document.createElement('div')
          content.style.padding = '100px 0 500px'
          for (let index = 0; index < 20; index++) {
            const row = document.createElement('div')
            row.textContent = `Message ${index}`
            row.style.height = source === 'chat' ? '300px' : '80px'
            if (source === 'chat') row.id = `pm-row-${index}`
            else row.dataset.uid = `row-${index}`
            content.append(row)
          }
          pane.append(content)
          pane.addEventListener('scroll', () => syncRails(source))
          host.append(pane)
        }
        // WebKit rounds both the requested scroll and the scrollTop readback at fractional zoom.
        // Compare the rendered offsets so a short row's rounding error isn't amplified in the other pane.
        return (pane: Element) => (pane.getBoundingClientRect().top - pane.firstElementChild!.getBoundingClientRect().top) / zoom
      }, zoom)
      const motion = await offset.evaluate(async (top, source) => {
        const from = document.getElementById(source === 'chat' ? 'trk-chatlog' : 'trk-timeline')!
        const to = document.getElementById(source === 'chat' ? 'trk-timeline' : 'trk-chatlog')!
        const fromHeight = source === 'chat' ? 300 : 80
        const toHeight = source === 'chat' ? 80 : 300
        from.scrollTop = 54 + 8 * fromHeight
        const start = performance.now()
        const samples: { elapsed: number; top: number; source: number }[] = []
        let retargeted = false
        await new Promise<void>(resolve => {
          const sample = (now: number) => {
            samples.push({ elapsed: now - start, top: top(to), source: top(from) })
            if (!retargeted && now - start > 120) {
              retargeted = true
              from.scrollTop = 54 + 12 * fromHeight
            }
            if (now - start < 1000) requestAnimationFrame(sample)
            else resolve()
          }
          requestAnimationFrame(sample)
        })
        return { samples, first: 54 + 8 * toHeight, last: 54 + (top(from) - 54) * toHeight / fromHeight, source: 54 + 12 * fromHeight }
      }, source)
      expect(motion.samples.filter(sample => sample.top > 2 && sample.top < motion.first - 2).length).toBeGreaterThan(3)
      expect(motion.samples.filter((sample, i) => i && sample.top < motion.samples[i - 1]!.top - 1)).toHaveLength(0)
      expect(Math.abs(motion.samples.at(-1)!.top - motion.last)).toBeLessThan(2)
      expect(Math.abs(motion.samples.at(-1)!.source - motion.source)).toBeLessThan(2)

      // Interrupt an unfinished follow animation from the other pane. It must
      // yield to the reader instead of writing over their new position.
      const interrupted = await offset.evaluate(async (top, source) => {
        const from = document.getElementById(source === 'chat' ? 'trk-chatlog' : 'trk-timeline')!
        const to = document.getElementById(source === 'chat' ? 'trk-timeline' : 'trk-chatlog')!
        const fromHeight = source === 'chat' ? 300 : 80
        const toHeight = source === 'chat' ? 80 : 300
        from.scrollTop = 54 + 3 * fromHeight
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        to.scrollTop = 54 + 6 * toHeight
        await new Promise(resolve => setTimeout(resolve, 1000))
        return { source: top(from), target: top(to), expectedSource: 54 + (top(to) - 54) * fromHeight / toHeight, expectedTarget: 54 + 6 * toHeight }
      }, source)
      expect(Math.abs(interrupted.source - interrupted.expectedSource)).toBeLessThan(2)
      expect(Math.abs(interrupted.target - interrupted.expectedTarget)).toBeLessThan(2)

      if (source === 'chat') {
        const burst = await offset.evaluate(async top => {
          const log = document.getElementById('trk-chatlog')!
          const rail = document.getElementById('trk-timeline')!
          const start = top(rail)
          let travel = 0
          for (let i = 0; i < 16; i++) {
            log.scrollTop = 54 + (7 + i * 0.7) * 300
            await new Promise(requestAnimationFrame)
            travel = Math.max(travel, Math.abs(top(rail) - start))
          }
          await new Promise(resolve => setTimeout(resolve, 650))
          const aligned = top(rail) - (54 + (top(log) - 54) * 80 / 300)
          const before = top(log)
          // A fold clamps the timeline's offset. That scroll isn't reader input.
          const content = rail.firstElementChild as HTMLElement
          content.style.paddingBottom = '0'
          await new Promise(resolve => setTimeout(resolve, 650))
          content.style.paddingBottom = '500px'
          return { travel, aligned, drift: top(log) - before }
        })
        expect(Math.abs(burst.drift)).toBeLessThan(2)
        expect(burst.travel).toBeLessThan(2)
        expect(Math.abs(burst.aligned)).toBeLessThan(2)
      }

      await page.emulateMedia({ reducedMotion: 'reduce' })
      const positions = await offset.evaluate(async (top, source) => {
        const from = document.getElementById(source === 'chat' ? 'trk-chatlog' : 'trk-timeline')!
        const to = document.getElementById(source === 'chat' ? 'trk-timeline' : 'trk-chatlog')!
        const fromHeight = source === 'chat' ? 300 : 80
        const toHeight = source === 'chat' ? 80 : 300
        const samples: { actual: number; expected: number; source: number; requested: number }[] = []
        for (const progress of [0.2, 0.35, 0.5, 0.65, 0.8]) {
          const requested = 100 + (3 + progress) * fromHeight - 46
          from.scrollTop = requested
          await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
          samples.push({ actual: top(to), expected: 54 + (top(from) - 54) * toHeight / fromHeight, source: top(from), requested })
        }
        return samples
      }, source)
      for (const position of positions) {
        expect(Math.abs(position.actual - position.expected)).toBeLessThan(2)
        expect(Math.abs(position.source - position.requested)).toBeLessThan(2)
      }

      // A reader can immediately take over the other pane; our own scroll event
      // must not take control back or suppress that input for a timer interval.
      const handoff = await offset.evaluate(async (top, source) => {
        const from = document.getElementById(source === 'chat' ? 'trk-timeline' : 'trk-chatlog')!
        const to = document.getElementById(source === 'chat' ? 'trk-chatlog' : 'trk-timeline')!
        const fromHeight = source === 'chat' ? 80 : 300
        const toHeight = source === 'chat' ? 300 : 80
        const requested = 100 + 4.5 * fromHeight - 46
        from.scrollTop = requested
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        return { actual: top(to), expected: 54 + (top(from) - 54) * toHeight / fromHeight, source: top(from), requested }
      }, source)
      expect(Math.abs(handoff.actual - handoff.expected)).toBeLessThan(2)
      expect(Math.abs(handoff.source - handoff.requested)).toBeLessThan(2)

      const folded = await offset.evaluate(async top => {
        const log = document.getElementById('trk-chatlog')!
        const rail = document.getElementById('trk-timeline')!
        const group = document.createElement('details')
        group.className = 'trk-trace-group'
        group.style.cssText = 'display:block;padding:0;margin:0;border:0'
        const summary = document.createElement('summary')
        summary.style.height = '40px'
        summary.textContent = 'Five tools'
        group.append(summary)
        document.getElementById('pm-row-5')!.before(group)
        for (let index = 5; index < 10; index++) group.append(document.getElementById(`pm-row-${index}`)!)
        rail.scrollTop = 100 + 7 * 80 - 46
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        const groupTop = top(log)
        log.scrollTop = 100 + 5 * 300 + 20 - 46
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        const between = top(rail)
        const groupProgress = top(log) - 1554
        const hidden = document.createElement('div')
        hidden.dataset.folded = ''
        hidden.style.cssText = 'height:0;overflow:hidden'
        rail.querySelector('[data-uid="row-0"]')!.before(hidden)
        for (let index = 0; index < 5; index++) hidden.append(rail.querySelector(`[data-uid="row-${index}"]`)!)
        log.scrollTop = 100 + 2 * 300 - 46
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        return { groupTop, between, groupProgress, hidden: top(rail) }
      })
      expect(Math.abs(folded.groupTop - 1554)).toBeLessThan(2)
      expect(Math.abs(folded.between - (454 + folded.groupProgress * 10))).toBeLessThan(2)
      expect(Math.abs(folded.hidden - 54 * 654 / 1554)).toBeLessThan(2)

      const ends = await page.evaluate(async source => {
        const from = document.getElementById(source === 'chat' ? 'trk-chatlog' : 'trk-timeline')!
        const to = document.getElementById(source === 'chat' ? 'trk-timeline' : 'trk-chatlog')!
        from.scrollTop = 0
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        const start = to.scrollTop
        from.scrollTop = from.scrollHeight
        await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
        return { start, remaining: to.scrollHeight - to.clientHeight - to.scrollTop }
      }, source)
      expect(ends.start).toBeLessThan(2)
      expect(ends.remaining).toBeLessThan(2)
    })
  }
}
