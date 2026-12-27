import type { CardInstancePreview } from '../schemas/card_instance.ts'
import { CardSourceEvent } from '../schemas/card_source.ts'
import type { WireEvent } from '../schemas/events.ts'

type PendingPreview = { update?: CardSourceEvent }

// One Files preview per Profile, path and editor revision.
export function filePreview(
  path: string,
  fetchPreview: (path: string) => Promise<CardInstancePreview>,
  show: (preview: CardInstancePreview, states: Record<string, CardSourceEvent>) => void,
  fail: (cause: unknown) => void,
) {
  let closed = false
  let lastUpdate = 0
  let current: CardInstancePreview | undefined
  let states: Record<string, CardSourceEvent> = {}
  let pending: PendingPreview | undefined

  function matches(preview: CardInstancePreview, event: CardSourceEvent) {
    return preview.message.surface_id === event.surface_id && preview.revision === event.revision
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
    const update = request.update
    if (update && (update.created_at === undefined || update.created_at > result.snapshot_at)) {
      if (!matches(result, update)) return load()
      result.message.data = update.data
    }
    states = Object.fromEntries(Object.entries(states).filter(([, event]) => matches(result, event)))
    current = result
    show(current, states)
  }

  function onEvent(wire: WireEvent) {
    if (closed || !wire.type.endsWith('.CardSourceUpdated')) return
    const event = CardSourceEvent.parse(wire.data)
    if (event.path !== path) return
    // Refresh acknowledgements and the socket carry the same timestamped events.
    if (event.created_at !== undefined) {
      if (event.created_at <= (states[event.source_id]?.created_at ?? 0)) return
      if (event.status === 'updated' || event.status === 'configured') {
        if (event.created_at < lastUpdate) return
        lastUpdate = event.created_at
      }
    }
    if (!pending && current && !matches(current, event) && event.status !== 'updated' && event.status !== 'configured') return
    states = { ...states, [event.source_id]: event }
    // Updates contain all sibling values. Only the latest one needs to survive a late snapshot.
    if (pending && event.status === 'updated') pending.update = event
    if (event.status === 'configured' || (event.status === 'updated' && (!current || !matches(current, event)))) {
      if (current?.watch) {
        current = { ...current, watch: null }
        show(current, states)
      }
      if (!pending || event.status === 'configured') return load()
      return
    }
    if (current && event.status === 'updated') {
      current = { ...current, message: { ...current.message, data: event.data } }
    }
    if (current && matches(current, event)) show(current, states)
  }

  function close() {
    closed = true
    pending = undefined
  }

  return { load, onEvent, close }
}
