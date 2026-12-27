// Pure logic for the inline Task editor (ADR 0014): the folder-grant reconciliation
// and the edit PATCH builder. Import-free so it unit-tests under node:test; TaskPage
// calls these and issues the resulting `api` calls, holding no diff logic of its own.
//
// Folder model (mirrors TaskFolders / TaskPage): for this task's profile a folder can
// carry a PROFILE-scope grant (reaches every run) and/or a TASK-scope grant that
// OVERRIDES the profile mode for this task — including a task `none` grant that blocks
// a profile folder. The task's *effective* mode is the task grant when present, else
// the profile grant. Editing buffers an intended effective mode per folder; on Save we
// diff it against the current grant reality and replay create/set-grant/revoke ops.

// Compare decimal spellings without rounding the input through Number first.
function decimalKey(text: string): string {
  const [mantissa, exponent = '0'] = text.toLowerCase().split('e')
  const [whole, fraction = ''] = mantissa.replace(/^[+-]/, '').split('.')
  const digits = (whole + fraction).replace(/^0+/, '')
  if (!digits) return '0'
  return `${digits.replace(/0+$/, '')}e${Number(exponent) - fraction.length + digits.length}`
}

export function watchThreshold(text: string): number | undefined {
  if (!/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(text)) return undefined
  const value = Number(text)
  if (!Number.isFinite(value) || decimalKey(text) !== decimalKey(String(value))) return undefined
  // JSON encodes some large integers with different final digits than their binary value.
  if (Number.isInteger(value) && !String(value).includes('e') && BigInt(value) !== BigInt(String(value))) return undefined
  return value
}

// A folder's grant mode at one scope; `none` is a block, null is no grant there.
export type TaskFolderMode = 'read' | 'read_write' | 'none'

// The actual grant reality for this task's profile, per folder.
export type FolderGrantState = {
  id: string
  path: string
  profileMode?: TaskFolderMode | null
  taskMode?: TaskFolderMode | null
}

// The buffered intent: `id` is null for a folder that must be created first.
export type FolderGrantIntent = {
  id?: string | null
  path: string
  profileMode?: TaskFolderMode | null
  mode?: TaskFolderMode | null
}

// One step the component replays through the folder APIs.
export type GrantOp =
  | { kind: 'create-folder'; path: string }
  | { kind: 'set-grant'; id: string | null; path: string; mode: TaskFolderMode }
  | { kind: 'revoke'; id: string | null; path: string }

const REAL = (m: TaskFolderMode | null | undefined): m is 'read' | 'read_write' =>
  m === 'read' || m === 'read_write'

// The TASK-scope grant a folder should end up with, given its profile-scope mode
// (null = no profile grant behind it) and the desired effective `mode`:
//   task-only folder  → the real mode itself, or null (revoke) when off/blocked.
//   profile folder    → no override when the desired mode equals the profile mode
//                       (or is unset); otherwise a task override at that mode,
//                       where `none` is the block.
function desiredTaskGrant(
  profileMode: TaskFolderMode | null,
  mode: TaskFolderMode | null | undefined,
): TaskFolderMode | null {
  if (!profileMode) return REAL(mode) ? mode : null
  if (!mode || mode === profileMode) return null
  return mode
}

// Reconcile the task's CURRENT grant state to the buffered INTENDED effective set.
//
// Entry shape (both lists), keyed by folder identity:
//   current  : { id, path, profileMode, taskMode }  — actual grant reality for this
//              task's profile. profileMode/taskMode are 'read'|'read_write'|'none'|null.
//   intended : { id, path, profileMode, mode }       — desired effective mode. `id` is
//              null when the folder must be created before it can be granted.
//
// Returns an ordered op list the component applies via the folder APIs:
//   { kind: 'create-folder', path }              → api.createFolder(path)
//   { kind: 'set-grant', id, path, mode }        → api.setGrant(id, pid, mode, '', taskId)
//   { kind: 'revoke', id, path }                 → api.revokeGrant(id, pid, '', taskId)
// A create-folder always precedes the set-grant for the same new path (id resolved
// from the create response by path). Folders present before but absent from `intended`
// revert to their profile baseline (their task grant, if any, is revoked).
export function folderGrantDiff(
  current: readonly FolderGrantState[] | null | undefined,
  intended: readonly FolderGrantIntent[] | null | undefined,
): GrantOp[] {
  const cur = current || []
  const want = intended || []
  const ops: GrantOp[] = []
  const curById = new Map<string, FolderGrantState>(cur.filter((e) => e.id != null).map((e) => [e.id, e]))
  const curByPath = new Map(cur.map((e) => [e.path, e]))
  const matched = new Set<FolderGrantState>()

  for (const w of want) {
    const c = w.id != null ? curById.get(w.id) : curByPath.get(w.path)
    if (c) matched.add(c)
    const profileMode = w.profileMode ?? c?.profileMode ?? null
    const curTask = c?.taskMode ?? null
    const dtg = desiredTaskGrant(profileMode, w.mode)
    if (dtg === curTask) continue
    if (dtg === null) {
      ops.push({ kind: 'revoke', id: w.id ?? c?.id ?? null, path: w.path })
      continue
    }
    if (w.id == null && !c) ops.push({ kind: 'create-folder', path: w.path })
    ops.push({ kind: 'set-grant', id: w.id ?? c?.id ?? null, path: w.path, mode: dtg })
  }

  // Folders that had a task grant but are no longer in the intended set: drop the
  // override / task grant, reverting to the profile baseline (removing a task folder).
  for (const c of cur) {
    if (matched.has(c)) continue
    if (c.taskMode != null) ops.push({ kind: 'revoke', id: c.id, path: c.path })
  }
  return ops
}

const scheduleEqual = (a: ScheduleRef, b: ScheduleRef): boolean => {
  const n = (s: ScheduleRef) => ({ kind: s?.kind ?? 'manual', at: s?.at ?? null, cron: s?.cron ?? null })
  const x = n(a)
  const y = n(b)
  return x.kind === y.kind && x.at === y.at && x.cron === y.cron
}

// The schedule rides through whole; only these three fields decide equality, so the
// type stays loose enough for the backend to grow the shape.
export type ScheduleRef = { kind?: unknown; at?: unknown; cron?: unknown } | null | undefined

// The normalised triple the ScheduleField edits and the editor sends back. The wire
// `Schedule` is a loose object (the backend may grow it); this is the writable subset.
export type ScheduleValue = { kind: 'manual' | 'once' | 'cron'; at: string | null; cron: string | null }

// The once input edits browser-local wall time and saves an absolute ISO instant.
export function localScheduleTime(at: string | null): string {
  if (!at) return ''
  const date = new Date(at)
  if (!Number.isFinite(date.getTime())) return ''
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

// Narrow a wire schedule down to the editable triple. Anything the field can't
// render — a missing schedule, a non-string at/cron — reads as an unset manual one.
export function scheduleValue(s: ScheduleRef): ScheduleValue {
  const kind = s?.kind
  return {
    kind: kind === 'once' || kind === 'cron' ? kind : 'manual',
    at: typeof s?.at === 'string' ? s.at : null,
    cron: typeof s?.cron === 'string' ? s.cron : null,
  }
}

// A "Last N runs" count the field can actually save: a whole number of runs, at least
// one. Anything else — a negative, a blank box, a fraction — lands on the nearest
// legal count, and the input is rewritten to it so the box never shows a value
// different from the one Save would send.
export function recallCount(raw: number | string | null | undefined): number {
  const n = Math.floor(Number(raw))
  return Number.isFinite(n) && n >= 1 ? n : 1
}

// The editable fields, on both the server copy and the buffer.
export type TaskEditFields = {
  name?: string | null
  description?: string | null
  prompt?: string | null
  model?: string | null
  schedule?: ScheduleRef
  recall_depth?: number | null
}

export type TaskEditPatch = {
  name?: string
  description?: string
  prompt?: string
  model?: string
  schedule?: ScheduleRef
  recall_depth?: number
}

// Minimal PATCH body for an edit Save: only fields that actually changed. A blank name
// is omitted (blank name leaves the existing name alone — auto-naming is create-only);
// description/prompt are trimmed; model normalises null → '' (profile default). An
// unchanged task yields an empty object.
export function taskEditPatch(initial: TaskEditFields | null | undefined, buffer: TaskEditFields): TaskEditPatch {
  const patch: TaskEditPatch = {}
  const name = (buffer.name || '').trim()
  if (name && name !== (initial?.name || '')) patch.name = name

  const description = (buffer.description || '').trim()
  if (description !== (initial?.description || '')) patch.description = description

  const prompt = (buffer.prompt || '').trim()
  if (prompt !== (initial?.prompt || '')) patch.prompt = prompt

  const model = buffer.model ?? ''
  if (model !== (initial?.model ?? '')) patch.model = model

  if (!scheduleEqual(initial?.schedule, buffer.schedule)) patch.schedule = buffer.schedule

  // 0 is a real value (look back at nothing), so compare against the default rather
  // than treating a falsy buffer as unset.
  const recall = buffer.recall_depth ?? 0
  if (recall !== (initial?.recall_depth ?? 0)) patch.recall_depth = recall

  return patch
}
