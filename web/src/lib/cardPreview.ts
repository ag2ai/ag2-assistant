import type { CardInstancePreview } from '../schemas/card_instance.ts'
import { CardSourceEvent } from '../schemas/card_source.ts'
import type { WireEvent } from '../schemas/events.ts'
import { parse } from '../transport/validate.ts'

type PendingPreview = { update?: CardSourceEvent; changed?: CardSourceEvent }

// One Files preview per Profile and path, shared across editor revisions.
export function filePreview(
  path: string,
  fetchPreview: (path: string) => Promise<CardInstancePreview>,
  show: (preview: CardInstancePreview, states: Record<string, CardSourceEvent>) => void,
  fail: (cause: unknown) => void,
) {
  let closed = false
  let lastUpdate = 0
  let current: CardInstancePreview | undefined
  const states = new Map<string, Record<string, CardSourceEvent>>()
  let pending: PendingPreview | undefined

  function matches(preview: CardInstancePreview, event: CardSourceEvent) {
    return preview.message.surface_id === event.surface_id && preview.revision === event.revision
  }

  function display(preview: CardInstancePreview) {
    show(preview, states.get(preview.revision) ?? {})
  }

  async function load(): Promise<void> {
    if (closed) return
    const request: PendingPreview = {}
    pending = request
    let result: CardInstancePreview
    try {
      result = await fetchPreview(path)
    } catch (cause) {
      if (pending === request) {
        pending = undefined
        fail(cause)
      }
      return
    }
    if (pending !== request) return
    pending = undefined
    lastUpdate = Math.max(lastUpdate, result.snapshot_at)
    const changed = request.changed
    if (changed && !matches(result, changed) && (changed.created_at ?? Infinity) > result.snapshot_at) return load()
    const update = request.update
    if (update && (update.created_at === undefined || update.created_at > result.snapshot_at)) {
      if (!matches(result, update)) return load()
      result.message.data = update.data
    }
    for (const revision of states.keys()) if (revision !== result.revision) states.delete(revision)
    current = result
    display(current)
  }

  function onEvent(wire: WireEvent) {
    if (closed || !wire.type.endsWith('.CardSourceUpdated')) return
    const event = parse(CardSourceEvent, wire.data, 'CardSourceUpdated')
    if (event.path !== path) return
    const { created_at, source_id, status, revision } = event
    const applies = current && matches(current, event)
    // Status belongs to one source; each data snapshot covers the whole message.
    const prior = revision ? states.get(revision) : undefined
    if (created_at !== undefined && created_at <= (prior?.[source_id]?.created_at ?? 0)) return
    const stale = created_at !== undefined && created_at < lastUpdate
    const replaced = status === 'discarded' || (!applies && !!event.revision)
    if (revision && (applies || pending || (replaced && !stale))) {
      states.set(revision, { ...prior, [source_id]: event })
    }
    if (stale || (!replaced && status !== 'updated' && status !== 'configured')) {
      if (current && applies) display(current)
      return
    }
    lastUpdate = created_at ?? lastUpdate
    if (status === 'updated') {
      if (pending) pending.update = event
      if (current && applies) {
        current = { ...current, message: { ...current.message, data: event.data } }
        display(current)
        return
      }
    }
    if (current?.watch) {
      current = { ...current, watch: null }
      display(current)
    }
    if (!pending || status === 'configured' || status === 'discarded') return load()
    if (replaced) pending.changed = event
  }

  function close() {
    closed = true
    pending = undefined
  }

  return { load, onEvent, close }
}
