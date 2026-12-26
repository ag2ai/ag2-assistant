// Tasks: config CRUD, manual checks and the inquiries a prompt run can block on.
import { api as P } from '../../lib/profile.ts'
import { del, get, patch, post } from '../http.ts'
import {
  HitlPending,
  InquiryList,
  NewTaskEnvelope,
  Ok,
  type PriceWatch,
  PriceWatchSources,
  RunDetailEnvelope,
  TaskEnvelope,
  TaskList,
  TaskRules,
} from '../../schemas/index.ts'

export type WatchDraft = { price_watch: PriceWatch; watch_revision: string }
export type TaskDraft = { name?: string; description?: string } & (
  | (WatchDraft & { prompt?: never; model?: never; schedule?: never; recall_depth?: never })
  | { price_watch?: never; prompt: string; model?: string | null; schedule?: Record<string, unknown> | null; recall_depth?: number }
)

// TaskPatch — absent means unchanged; model '' clears back to the profile default.
export type TaskPatchBody = {
  name?: string
  prompt?: string
  model?: string | null
  schedule?: Record<string, unknown> | null
  paused?: boolean
  starred?: boolean
  description?: string
  recall_depth?: number
}

export const tasksApi = {
  tasks: () => get(P('/tasks'), TaskList).then((d) => d.tasks),

  priceWatchSources: (path: string) =>
    get(P('/tasks/price-watch/sources?path=' + encodeURIComponent(path)), PriceWatchSources),

  // 422 with {error} on a bad schedule/model.
  createTask: (body: TaskDraft) => post(P('/tasks'), body, NewTaskEnvelope).then((d) => d.task),

  task: (id: string) => get(P('/tasks/' + encodeURIComponent(id)), TaskEnvelope).then((d) => d.task),

  updateTask: (id: string, patchBody: TaskPatchBody) =>
    patch(P('/tasks/' + encodeURIComponent(id)), patchBody, TaskEnvelope).then((d) => d.task),

  deleteTask: (id: string) => del(P('/tasks/' + encodeURIComponent(id)), Ok),

  runTask: (id: string) =>
    post(P('/tasks/' + encodeURIComponent(id) + '/run'), undefined, RunDetailEnvelope).then((d) => d.run),

  // Per-task command permission rules — the global commands store, scoped to one task.
  taskPermissions: (id: string) =>
    get(P('/tasks/' + encodeURIComponent(id) + '/permissions'), TaskRules).then((d) => d.rules),

  deleteTaskPermission: (id: string, rule: string) =>
    del(P('/tasks/' + encodeURIComponent(id) + '/permissions'), Ok, { rule }),

  run: (id: string) => get(P('/runs/' + encodeURIComponent(id)), RunDetailEnvelope).then((d) => d.run),

  stopRun: (id: string) => post(P('/runs/' + encodeURIComponent(id) + '/stop'), undefined, Ok),

  runSeen: (id: string) => post(P('/runs/' + encodeURIComponent(id) + '/seen'), undefined, Ok),

  taskRunsSeen: (id: string) =>
    post(P('/tasks/' + encodeURIComponent(id) + '/seen'), undefined, Ok),

  inquiries: () => get(P('/inquiries/pending'), InquiryList).then((d) => d.pending),

  answerInquiry: (id: string, answer: string) =>
    post(P(`/inquiries/${encodeURIComponent(id)}/answer`), { answer }, Ok),

  // Chat-turn permission prompts (run_code/shell/file) live in the HitlServer, a
  // separate store from durable task inquiries — surfaced in the same strip.
  hitlPending: () => get(P('/hitl/pending'), HitlPending).then((d) => d.pending),

  // The desktop HITL answer route stays GLOBAL + unprefixed (ids are globally
  // unique; URLs are baked into notifications) — hitl/desktop.py.
  answerHitl: (id: string, answer: string) =>
    post(`/hitl/${encodeURIComponent(id)}/answer`, { answer }, Ok),
}
