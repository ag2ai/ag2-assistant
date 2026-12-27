import { pointerParts } from './a2ui.ts'
import { CardSource, CardSourceEvent } from '../schemas/card_source.ts'
import type { ThreadItem, WireEvent } from '../schemas/events.ts'

type Surface = Extract<ThreadItem, { kind: 'a2ui' }>
export function cardSources(data: Record<string, unknown>): Record<string, CardSource> {
  const raw = data._sources
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  const controls = new Map<string, CardSource>()
  const owners = new Map<string, string>()
  for (const [name, value] of Object.entries(raw)) {
    const parsed = CardSource.safeParse(value)
    if (!parsed.success) continue
    const path = parsed.data.path
    if (!path && Object.keys(raw).length > 1) return {}
    const target = JSON.stringify(pointerParts(path))
    const owner = owners.get(target)
    if (owner !== undefined) controls.delete(owner)
    else {
      owners.set(target, name)
      controls.set(name, parsed.data)
    }
  }
  return Object.fromEntries(controls)
}

export function sameSourceCode(before: CardSource | undefined, after: CardSource | undefined): boolean {
  return !!before?.code && before.code === after?.code && JSON.stringify(before.files ?? {}) === JSON.stringify(after.files ?? {})
}

export function matchesFileRevision(revision: string | undefined, event: CardSourceEvent): boolean {
  return !!revision && !!event.revision && (event.revision === revision ||
    (event.status === 'configured' && event.previous_revision === revision))
}

export function projectSourceEvent(item: Surface, wire: WireEvent, path = ''): boolean {
  if (!wire.type.endsWith('.CardSourceUpdated')) return false
  const event = CardSourceEvent.parse(wire.data)
  if (event.path !== path || event.surface_id !== (item.fileSurfaceId || item.surfaceId)) return false
  if (path) {
    if (!matchesFileRevision(item.fileRevision, event)) return false
    item.fileRevision = event.revision
  }
  item.sourceStates = { ...item.sourceStates, [event.source_id]: event }
  if (event.status === 'updated' || event.status === 'configured') item.data = event.data
  return true
}
