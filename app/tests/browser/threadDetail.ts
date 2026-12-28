export function pageOf<T>(items: T[], total = items.length, next_cursor = '') {
  return { items, total, has_more: Boolean(next_cursor), next_cursor }
}

export function threadDetail(thread: { id: string }, fields: {
  batches?: unknown[]
  conversations?: unknown[]
  projects?: unknown[]
  model?: ReturnType<typeof pageOf>
  unbound?: ReturnType<typeof pageOf> | null
} = {}) {
  return { thread, conversations: [], projects: [], batches: [], usage: {}, model: pageOf([]), unbound: pageOf([]), ...fields }
}
