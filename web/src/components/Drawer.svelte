<script lang="ts">
  import { onMount } from 'svelte'
  import { get } from 'svelte/store'
  import { chats, tasks, listsLoaded, profiles, profileEpoch, pendingTaskEdit } from '../store.ts'
  import { route, go, goTab, newChatId } from '../router.ts'
  import { api } from '../transport/api/index.ts'
  import { switchProfile, chatHistory } from '../controller.ts'
  import Icon from './Icon.svelte'
  import ChatStatusLabel from './ChatStatusLabel.svelte'
  import { mergeChatRows, mergeChatStatus } from '../lib/chatActivity.ts'
  import RailResizer from './RailResizer.svelte'
  import { drawerWidth } from '../store.ts'
  import { clampDrawerWidth } from '../lib/railWidth.ts'
  import ProfileForm, { type ProfileDraft } from './ProfileForm.svelte'
  import ChatFolders from './ChatFolders.svelte'
  import FilesTree from './FilesTree.svelte'
  import ScreensNav from './ScreensNav.svelte'
  import { fmtNextIn, fmtAgoShort, dayRows, fmtDayShort, taskRecencyAt } from '../lib/time.ts'
  import { inkOn } from '../design/palette.ts'
  import type { ChatRow, Profile, RunStatus, StatusRow, Task, UsageRollup, UsageTotals } from '../schemas/index.ts'

  // Compact form of a cron description for the narrow schedule tag: abbreviate
  // day names and collapse "Every hour, between X and Y" → "Hourly X–Y"
  // ("Every hour, between 04:00 and 14:59, Monday through Friday" →
  // "Hourly 04:00–14:59, Mon–Fri"). Full text stays in the tooltip alongside
  // the raw cron.
  const DAY_ABBR: Record<string, string | undefined> = { Monday: 'Mon', Tuesday: 'Tue', Wednesday: 'Wed', Thursday: 'Thu', Friday: 'Fri', Saturday: 'Sat', Sunday: 'Sun' }
  const shortSched = (desc: string | null | undefined) => (desc || '')
    .replace(/\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b/g, (d) => DAY_ABBR[d] || d)
    .replace(/\bEvery hour, between (\S+) and (\S+)/, 'Hourly $1–$2')
    .replace(/\b[Bb]etween (\S+) and (\S+)/, '$1–$2')
    .replace(/ through /g, '–')

  // The current profile opens a picker of all profiles and their shortcut hints.
  const list = $derived($profiles.list)
  // ⌘1..9 shortcut hint for a chip's tooltip (§5.4): the profile's 1-based index in
  // registry order, shown only for the first 9 (the shortcut range). ⌘ on mac, Ctrl
  // elsewhere. The keydown handler itself lives once in App.svelte.
  const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform || '')
  const shortcutHint = (pid: string) => {
    const i = list.findIndex((p) => p.id === pid)
    return i >= 0 && i < 9 ? ` — ${isMac ? '⌘' : 'Ctrl+'}${i + 1}` : ''
  }
  const profileTitle = (p: Profile) => p.name + shortcutHint(p.id)
  const active = $derived(list.find((p) => p.id === $profiles.activeId))
  const initial = (p: Profile | undefined) => (p?.name || '?').trim().charAt(0).toUpperCase() || '?'

  // In-place switch (no reload → no blink). switchProfile no-ops on the active one.
  const switchTo = (pid: string) => { pickerOpen = false; switchProfile(pid) }

  let taskActionError = $state('')
  let pickerOpen = $state(false)
  let profileTrigger = $state<HTMLButtonElement | null>(null)
  function focusProfileMenu(node: HTMLDivElement) {
    node.querySelector<HTMLButtonElement>('[aria-current="true"]')?.focus()
  }
  function profileMenuKey(event: KeyboardEvent & { currentTarget: HTMLDivElement }) {
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button'))
    const current = buttons.indexOf(document.activeElement as HTMLButtonElement)
    let next: number
    if (event.key === 'ArrowDown') next = (current + 1) % buttons.length
    else if (event.key === 'ArrowUp') next = (current - 1 + buttons.length) % buttons.length
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = buttons.length - 1
    else return
    event.preventDefault()
    buttons[next]?.focus()
  }
  // Close the picker on click-outside / Escape.
  function onDocPointer(e: PointerEvent) {
    const t = e.target instanceof Element ? e.target : null
    if (pickerOpen && !t?.closest('.profile-header')) pickerOpen = false
    if (menuChat && !t?.closest('.chatmenu') && !t?.closest('.rowkebab')) menuChat = ''
    if (menuTask && !t?.closest('.taskmenu') && !t?.closest('.rowkebab')) menuTask = ''
  }
  function onDocKey(e: KeyboardEvent) {
    if (createOpen && e.key === 'Escape') { createOpen = false; return }
    if (pickerOpen && e.key === 'Escape') { pickerOpen = false; profileTrigger?.focus() }
    if (menuChat && e.key === 'Escape') menuChat = ''
    if (menuTask && e.key === 'Escape') menuTask = ''
  }

  // Profile creation reuses ProfileForm and switches to the new profile in place.
  let createOpen = $state(false)
  const claimedAccents = $derived(list.map((p) => p.accent))
  async function createProfile({ name, accent }: ProfileDraft) {
    const res = await api.createProfile(name, accent) // throws → inline
    // Add to the live list before switching so switchProfile finds its accent.
    profiles.update((r) => ({ ...r, list: [...r.list, res.profile] }))
    // switchProfile lands in place (no reload), so nothing unmounts this modal for
    // us — close it here, or the form sits on its "Creating…" busy state forever.
    createOpen = false
    switchProfile(res.profile.id)
  }

  let usageAll = $state<UsageRollup | null>(null) // install-wide roll-up
  // The active profile's own totals, derived from the roll-up (one request, not two).
  const usage = $derived((usageAll?.profiles || []).find((p) => p.pid === $profiles.activeId) || null)
  let statusById = $state<Record<string, StatusRow | undefined>>({}) // pid -> row from GET /api/status
  let viewVisible = $state(document.visibilityState === 'visible' && document.hasFocus())
  const readVersions = new Map<string, string>()
  let now = $state(Date.now() / 1000)
  const liveStatuses = $derived($chats.some((chat) => chat.status === 'running' || chat.status === 'waiting'))
  const updateVisibility = () => { viewVisible = document.visibilityState === 'visible' && document.hasFocus() }

  $effect(() => {
    if (!liveStatuses) return
    now = Date.now() / 1000
    const clock = setInterval(() => { now = Date.now() / 1000 }, 1000)
    return () => clearInterval(clock)
  })

  async function markChatSeen(chat: ChatRow) {
    const epoch = get(profileEpoch)
    const version = chat.status_version
    readVersions.set(chat.chat_id, version)
    $chats = $chats.map((row) => row.chat_id === chat.chat_id && row.status_version === version
      ? { ...row, status: null, unread: false } : row)
    try {
      const snapshot = await api.chatSeen(chat.chat_id, version)
      if (get(profileEpoch) !== epoch) return
      $chats = $chats.map((row) => row.chat_id === chat.chat_id ? mergeChatStatus(row, snapshot) : row)
    } catch {
      if (get(profileEpoch) !== epoch) return
      readVersions.delete(chat.chat_id)
    }
  }

  $effect(() => {
    if (!viewVisible || $route.name !== 'chat' || $chatHistory.loading || $chatHistory.chat !== $route.id) return
    const chat = $chats.find((row) => row.chat_id === $route.id)
    if (chat?.unread && chat.status_version && readVersions.get(chat.chat_id) !== chat.status_version) markChatSeen(chat)
  })
  // A chip's dot: true when that profile has finished tasks the user hasn't opened
  // yet (rolls up the nav's per-row unread marker to the profile). Clears on the
  // next 5s poll once the run is opened (api.runSeen).
  const hasUnseen = (pid: string) => (statusById[pid]?.unseen_done || 0) > 0

  async function refresh() {
    // Drop chats/tasks writes if a profile switch lands mid-poll (epoch moved).
    // usage/status are global (all profiles), so they're never guarded.
    const epoch = get(profileEpoch)
    try {
      const server = await api.chats()
      if (get(profileEpoch) === epoch) {
        $chats = mergeChatRows($chats, server, readVersions)
      }
    } catch {}
    try { const all = await api.tasks(); if (get(profileEpoch) === epoch) $tasks = all } catch {}
    // First fetch for this profile has settled — clears the drawer's loading state.
    if (get(profileEpoch) === epoch) $listsLoaded = true
    // One global roll-up serves both the active profile's line and the install-wide
    // "all" total; the per-profile /usage route stays for API users.
    try { usageAll = await api.usageAll() } catch {}
    // Piggyback per-profile activity on the same 5s cycle (§5.4 activity badges).
    // /api/status is global (all profiles) — index it by pid for the chips.
    try {
      const rows = await api.status()
      statusById = Object.fromEntries(rows.map((r) => [r.pid, r]))
    } catch {}
  }

  const fmtTok = (n: number) =>
    !n ? '0' : n < 1000 ? String(Math.round(n)) : `${(n / 1000).toFixed(n < 10000 ? 1 : 0)}k`
  // "12.3k tok · ~$0.0456" for a usage-shaped {total, cost, priced}. Cost is an
  // estimate (~) and only shown when the contributing model(s) had known pricing.
  const fmtUsage = (u: UsageTotals) => {
    const tok = `${fmtTok(u.total)} tok`
    return u.priced ? `${tok} · ~$${u.cost.toFixed(u.cost < 1 ? 3 : 2)}` : tok
  }
  // >1 profile → the install-wide roll-up is meaningful; a single profile's "all"
  // would just repeat its own line, so it's suppressed.
  const multiProfile = $derived((usageAll?.profiles || []).length > 1)
  const usageLabel = $derived.by(() => {
    if (!usage || !usage.total) return ''
    let label = fmtUsage(usage)
    // Append the install-wide total only when more than one profile exists.
    if (multiProfile && usageAll?.total?.total) label += ` · all: ${fmtUsage(usageAll.total)}`
    return label
  })
  const usageTitle = $derived.by(() => {
    if (!usage) return ''
    const models = Object.keys(usage.by_model || {}).join(', ')
    let title = `Today (${usage.date}): ${fmtTok(usage.prompt)} in / ${fmtTok(usage.completion)} out`
      + (usage.priced ? ` · ~$${(usage.cost || 0).toFixed(4)} (estimate)` : ' · cost: no price set')
      + (models ? `\nmodels: ${models}` : '')
    // Per-profile breakdown line ("Work: … · Personal: …") when more than one exists.
    if (multiProfile && usageAll) {
      const breakdown = usageAll.profiles
        .filter((p) => p.total)
        .map((p) => `${p.name}: ${fmtUsage(p)}`)
        .join(' · ')
      if (breakdown) title += `\nall profiles — ${breakdown}`
    }
    return title
  })
  onMount(() => {
    refresh()
    const t = setInterval(refresh, 5000)
    document.addEventListener('pointerdown', onDocPointer, true)
    document.addEventListener('keydown', onDocKey)
    document.addEventListener('visibilitychange', updateVisibility)
    window.addEventListener('focus', updateVisibility)
    window.addEventListener('blur', updateVisibility)
    return () => {
      clearInterval(t)
      document.removeEventListener('pointerdown', onDocPointer, true)
      document.removeEventListener('keydown', onDocKey)
      document.removeEventListener('visibilitychange', updateVisibility)
      window.removeEventListener('focus', updateVisibility)
      window.removeEventListener('blur', updateVisibility)
    }
  })

  // An in-place profile switch bumps profileEpoch without remounting the drawer, so
  // refetch now (not on the next 5s tick) and show the loader until it lands.
  let lastEpoch = -1
  $effect(() => {
    const e = $profileEpoch
    if (lastEpoch === -1) { lastEpoch = e; return }  // initial load is onMount's job
    if (e === lastEpoch) return
    lastEpoch = e
    readVersions.clear()
    taskActionError = ''
    $listsLoaded = false
    refresh()
  })

  // Chats grouped under date section headers by last-message time. `updated` is
  // the chat's last-update ISO stamp (rewritten on every message → respects
  // the latest message, not the first); dayRows tags the first row of each
  // calendar day with `sep`, the fmtDayShort header ("Recent"/"Yesterday"/date).
  // The list already arrives newest-first, so the walk just detects day changes.
  // Starred chats pin to a "Starred" section above the date groups (they appear
  // ONLY there); the rest group under date headers by last-message time.
  const starredChats = $derived($chats.filter((c) => c.starred))
  const chatRows = $derived(
    dayRows($chats.filter((c) => !c.starred).map((s) => ({ ...s, at: s.updated })), fmtDayShort)
  )

  // Tasks mirror the chats list: a "Starred" section pinned on top, then the rest
  // under date-group headers ("Recent"/"Yesterday"/date). Both are keyed by
  // taskRecencyAt (last run's time, else creation) — the task analogue of a chat's
  // last-message `updated` — newest-first; a starred task shows ONLY in Starred.
  const byRecent = (a: Task, b: Task) => +new Date(taskRecencyAt(b)) - +new Date(taskRecencyAt(a))
  const starredTasks = $derived($tasks.filter((t) => t.starred).sort(byRecent))
  const taskRows = $derived(
    dayRows(
      $tasks.filter((t) => !t.starred).sort(byRecent).map((t) => ({ ...t, at: taskRecencyAt(t) })),
      fmtDayShort,
    )
  )

  const openChat = (id: string) => go('/c/' + id)
  const openTask = (id: string) => go('/t/' + id)
  const newChat = () => go('/c/' + newChatId())

  // Keyboard twin of a row's click. Only the row itself acts: Enter/Space landing
  // on a nested button or rename input belongs to that control, not the row.
  function rowKey(e: KeyboardEvent, run: () => void) {
    if (e.target !== e.currentTarget) return
    if (e.key !== 'Enter' && e.key !== ' ') return
    e.preventDefault()
    run()
  }

  // Chat delete: a hover-revealed trash on the row swaps to an inline "Delete? yes/no"
  // confirm (mirrors the Files modal). Permanent — the backend drops the transcript
  // AND the full event log. If the open chat is the one deleted, hop to a fresh chat.
  let confirmChat = $state('') // chat_id awaiting delete confirmation
  let busyChat = $state('') // chat_id currently being deleted
  async function delChat(id: string) {
    busyChat = id
    try {
      await api.deleteChat(id)
      $chats = $chats.filter((s) => s.chat_id !== id)
      if ($route.name === 'chat' && $route.id === id) go('/c/' + newChatId())
    } catch {}
    busyChat = ''
    confirmChat = ''
  }

  // Row kebab menu (Star / Rename / Delete). One menu at a time, anchored to the
  // kebab with position:fixed so the scrolling list can't clip it; closes on
  // outside pointer, Escape, scroll, or action.
  let menuChat = $state('') // chat_id whose menu is open
  let foldersChat = $state('') // chat_id whose Folder-access modal is open
  let menuPos = $state({ x: 0, y: 0 })
  function toggleMenu(e: MouseEvent & { currentTarget: HTMLElement }, s: ChatRow) {
    e.stopPropagation()
    if (menuChat === s.chat_id) { menuChat = ''; return }
    const r = e.currentTarget.getBoundingClientRect()
    menuPos = { x: r.right, y: r.bottom + 4 }
    menuChat = s.chat_id
  }

  async function toggleStar(s: ChatRow) {
    menuChat = ''
    const next = !s.starred
    $chats = $chats.map((c) => (c.chat_id === s.chat_id ? { ...c, starred: next } : c))
    try { await api.updateChat(s.chat_id, { starred: next }) } catch {
      $chats = $chats.map((c) => (c.chat_id === s.chat_id ? { ...c, starred: !next } : c))
    }
  }

  // Inline rename: the row's label becomes an input; Enter/blur commit, Escape
  // cancels, empty commit = cancel. A user title is authoritative server-side.
  let renameChat = $state('') // chat_id being renamed
  let renameText = $state('')
  function startRename(s: ChatRow) {
    menuChat = ''
    renameChat = s.chat_id
    renameText = s.title || s.preview || ''
  }
  async function commitRename(s: ChatRow) {
    if (renameChat !== s.chat_id) return // Escape already cancelled; ignore the blur
    renameChat = ''
    const t = renameText.trim()
    if (!t || t === (s.title || '')) return
    const prev = s.title
    $chats = $chats.map((c) => (c.chat_id === s.chat_id ? { ...c, title: t } : c))
    try { await api.updateChat(s.chat_id, { title: t }) } catch {
      $chats = $chats.map((c) => (c.chat_id === s.chat_id ? { ...c, title: prev } : c))
    }
  }
  function focusSelect(node: HTMLInputElement) { node.focus(); node.select() }

  // ── Task row actions (Rename / Enable-Disable / Edit / Delete) ──────────────
  // Same idioms as the chat row above, one level over: a hover-revealed kebab opens
  // a fixed-position menu; Rename is inline; Delete swaps to a "Delete? yes/no"
  // confirm. All mutations patch $tasks optimistically (with rollback) so the row —
  // and every other $tasks reader — updates without waiting for the 5s poll.
  let menuTask = $state('')       // task id whose menu is open
  let renameTask = $state('')     // task id being renamed
  let renameTaskText = $state('')
  let confirmTask = $state('')    // task id awaiting delete confirmation
  let busyTask = $state('')       // task id currently being deleted

  function toggleTaskMenu(e: MouseEvent & { currentTarget: HTMLElement }, t: Task) {
    e.stopPropagation()
    menuChat = ''
    if (menuTask === t.id) { menuTask = ''; return }
    const r = e.currentTarget.getBoundingClientRect()
    menuPos = { x: r.right, y: r.bottom + 4 }
    menuTask = t.id
  }

  // Enable/Disable = flip the task's paused flag (the same toggle as TaskPage).
  async function toggleTaskPause(t: Task) {
    const epoch = get(profileEpoch)
    taskActionError = ''
    menuTask = ''
    const next = !t.paused
    $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, paused: next } : x))
    try {
      const updated = await api.updateTask(t.id, { paused: next })
      if (get(profileEpoch) === epoch) $tasks = $tasks.map(x => x.id === t.id ? updated : x)
    } catch (error) {
      if (get(profileEpoch) !== epoch) return
      $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, paused: !next } : x))
      taskActionError = error instanceof Error ? error.message : String(error)
    }
  }

  // Star/Unstar = flip the task's starred flag (mirrors chats' toggleStar).
  async function toggleTaskStar(t: Task) {
    menuTask = ''
    const next = !t.starred
    $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, starred: next } : x))
    try { await api.updateTask(t.id, { starred: next }) } catch {
      $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, starred: !next } : x))
    }
  }

  // Full edit: hand off to TaskPage's inline edit state via the one-shot pendingTaskEdit signal.
  function editTask(t: Task) {
    menuTask = ''
    pendingTaskEdit.set(t.id)
    openTask(t.id)
  }

  function startTaskRename(t: Task) {
    menuTask = ''
    renameTask = t.id
    renameTaskText = t.name || ''
  }
  async function commitTaskRename(t: Task) {
    if (renameTask !== t.id) return // Escape already cancelled; ignore the blur
    renameTask = ''
    const name = renameTaskText.trim()
    if (!name || name === t.name) return
    const prev = t.name
    $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, name } : x))
    try { await api.updateTask(t.id, { name }) } catch {
      $tasks = $tasks.map((x) => (x.id === t.id ? { ...x, name: prev } : x))
    }
  }

  async function delTask(id: string) {
    busyTask = id
    try {
      await api.deleteTask(id)
      $tasks = $tasks.filter((x) => x.id !== id)
      if ($route.name === 'task' && $route.id === id) goTab('tasks')
    } catch {}
    busyTask = ''
    confirmTask = ''
  }

  // status → Lucide icon name + tooltip label. Colored per-status via the
  // .statusicon CSS classes; replaces the old emoji/unicode glyphs. Keys are
  // Run statuses (RunStatus.ALL: running/needs_input/completed/failed/cancelled) —
  // a task row's `last_run.status` is looked up here for its status icon.
  const STATUS: Record<RunStatus, { icon: string; label: string }> = {
    running: { icon: 'spinner', label: 'running' },
    needs_input: { icon: 'help-circle', label: 'needs input' },
    completed: { icon: 'check', label: 'completed' },
    failed: { icon: 'x', label: 'failed' },
    cancelled: { icon: 'slash', label: 'cancelled' },
  }
  const stat = (s: RunStatus | undefined) => (s && STATUS[s]) || { icon: 'clock', label: s || '' }

</script>

<div class="drawer">
  <RailResizer side="left" width={drawerWidth} clamp={clampDrawerWidth} />
  {#if active}
    <div class="profile-header">
      <button class="profile-trigger" bind:this={profileTrigger}
        style="--p:{active.accent}; --p-ink:{inkOn(active.accent)}"
        title={active.name} aria-label={`Switch profile: ${active.name}`}
        aria-haspopup="menu" aria-expanded={pickerOpen} aria-controls="profile-menu"
        onclick={() => pickerOpen = !pickerOpen}>
        <span class="profile-mark" aria-hidden="true">
          {initial(active)}
          {#if hasUnseen(active.id)}<span class="actdot" title="unread results"></span>{/if}
        </span>
        <span class="activename">{active.name}</span>
      </button>

      {#if pickerOpen}
        <div class="profmenu" id="profile-menu" role="menu" aria-label="Profiles" tabindex="-1"
          use:focusProfileMenu onkeydown={profileMenuKey}>
          {#each list as p (p.id)}
            {@const isActive = p.id === active.id}
            <button
              class="profitem"
              class:active={isActive}
              role="menuitem"
              title={profileTitle(p)}
              aria-current={isActive ? 'true' : undefined}
              onclick={() => switchTo(p.id)}
            >
              <span class="profdot" style="--dot:{p.accent}"></span>
              <span class="profname">{p.name}</span>
              {#if hasUnseen(p.id)}<span class="actdot inmenu" title="unread results"></span>{/if}
              {#if isActive}<Icon name="check" size={13} />{/if}
            </button>
          {/each}
          <div class="profdivider"></div>
          <button class="profitem" role="menuitem" onclick={() => { pickerOpen = false; createOpen = true }}>
            <Icon name="plus" size={14} /> New profile
          </button>
        </div>
      {/if}
    </div>
  {/if}

  {#if createOpen}
    <!-- Backdrop: click-to-dismiss duplicates the Cancel button, so it stays out
         of the a11y tree rather than becoming a second focusable control. -->
    <div class="modal-backdrop" role="presentation" onclick={() => (createOpen = false)}></div>
    <div class="modal profcreate">
      <h2>New profile</h2>
      <p class="pc-lead">A colour-coded, isolated workspace — its own chats, tasks, memory, and files.</p>
      <ProfileForm
        claimed={claimedAccents}
        submitLabel="Create profile"
        busyLabel="Creating…"
        onSubmit={createProfile}
        onCancel={() => (createOpen = false)}
      />
    </div>
  {/if}

  {#if foldersChat}
    <ChatFolders chatId={foldersChat} onClose={() => (foldersChat = '')} />
  {/if}

  {#snippet chatRow(s: ChatRow)}
    <div class="drow chatrow" class:on={$route.name === 'chat' && $route.id === s.chat_id} class:chatunread={s.unread}
         role="button" tabindex="0"
         onclick={() => openChat(s.chat_id)} onkeydown={(e) => rowKey(e, () => openChat(s.chat_id))}>
      {#if s.origin_platform === 'acp'}
        <!-- The listener Connection's name is the truth; a live dot
             marks a remote client driving it right now. -->
        <span class="tag originbadge" class:live={s.origin_live}
          title={s.origin_live ? `Live — driven by the “${s.origin_name}” ACP listener` : `Started by the “${s.origin_name}” ACP listener`}>
          ACP
        </span>
      {/if}
      {#if renameChat === s.chat_id}
        <input class="renamein" value={renameText} use:focusSelect
          oninput={(e) => (renameText = e.currentTarget.value)}
          onclick={(e) => e.stopPropagation()}
          onkeydown={(e) => { if (e.key === 'Enter') commitRename(s); else if (e.key === 'Escape') renameChat = '' }}
          onblur={() => commitRename(s)} />
      {:else}
        <div class="clabel" title={s.preview || ''}>{s.title || s.preview || s.chat_id}</div>
      {/if}
      {#if confirmChat === s.chat_id}
        <!-- Layout wrapper only: the click handler shields the row underneath. -->
        <span class="rowconfirm" role="presentation" onclick={(e) => e.stopPropagation()}>
          <span class="confirm">Delete?</span>
          <button class="linkbtn danger" disabled={busyChat === s.chat_id}
            onclick={(e) => { e.stopPropagation(); delChat(s.chat_id) }}>{busyChat === s.chat_id ? '…' : 'yes'}</button>
          <button class="linkbtn" onclick={(e) => { e.stopPropagation(); confirmChat = '' }}>no</button>
        </span>
      {:else if renameChat !== s.chat_id}
        {#if s.status}
          <ChatStatusLabel chat={s} {now} />
        {:else if s.updated}
          <span class="rowtime">{fmtAgoShort(s.updated)}</span>
        {/if}
        <button class="rowkebab" title="Chat actions" aria-haspopup="menu" aria-expanded={menuChat === s.chat_id}
          onclick={(e) => toggleMenu(e, s)}><Icon name="ellipsis-vertical" size={14} /></button>
        {#if menuChat === s.chat_id}
          <!-- svelte-ignore a11y_click_events_have_key_events -->
          <!-- The handler only shields the row underneath; it is not an action, so
               there is nothing for a keyboard twin to do. -->
          <div class="chatmenu" role="menu" tabindex="-1" style="left:{menuPos.x}px; top:{menuPos.y}px"
            onclick={(e) => e.stopPropagation()}>
            <button class="cmitem" role="menuitem" onclick={() => toggleStar(s)}>
              <Icon name="star" size={14} /> {s.starred ? 'Unstar' : 'Star'}
            </button>
            <button class="cmitem" role="menuitem" onclick={() => startRename(s)}>
              <Icon name="pencil" size={14} /> Rename
            </button>
            <button class="cmitem" role="menuitem" onclick={() => { const id = menuChat; menuChat = ''; foldersChat = id }}>
              <Icon name="folder" size={13} /> Folder access
            </button>
            <div class="cmdiv"></div>
            <button class="cmitem danger" role="menuitem"
              onclick={() => { menuChat = ''; confirmChat = s.chat_id }}>
              <Icon name="trash" size={14} /> Delete
            </button>
          </div>
        {/if}
      {/if}
    </div>
  {/snippet}

  {#snippet taskRow(t: Task)}
    {@const nextIn = !t.paused && t.next_run_at ? fmtNextIn(t.next_run_at) : ''}
    <div class="drow ttask" class:on={$route.name === 'task' && $route.id === t.id}
         class:unseen={t.unread > 0} role="button" tabindex="0"
         onclick={() => openTask(t.id)} onkeydown={(e) => rowKey(e, () => openTask(t.id))}>
      <div class="tline1">
        {#if t.paused}<span class="statusicon" title="Paused"><Icon name="pause" size={14} /></span>
        {:else if t.needs_input}<span class="statusicon needs_input" title="Needs your input"><Icon name="help-circle" size={14} /></span>
        {:else if t.last_run}<span class="statusicon {t.last_run.status}" title={t.last_run.status}><Icon name={stat(t.last_run.status).icon} size={14} /></span>
        {:else}<span class="statusicon" title="No runs yet"><Icon name="clock" size={14} /></span>{/if}
        {#if renameTask === t.id}
          <input class="renamein" value={renameTaskText} use:focusSelect
            oninput={(e) => (renameTaskText = e.currentTarget.value)}
            onclick={(e) => e.stopPropagation()}
            onkeydown={(e) => { if (e.key === 'Enter') commitTaskRename(t); else if (e.key === 'Escape') renameTask = '' }}
            onblur={() => commitTaskRename(t)} />
        {:else}
          <span class="ttitle">{t.name}</span>
          <!-- Right slot mirrors a chat row's last-activity stamp: the unread-results
               count when there are unseen runs, else the previous run's time. The
               status itself is the line's left icon; here we add the "when". -->
          {#if t.unread}
            <span class="unreadcount" title="{t.unread} unread">{t.unread}</span>
          {:else if t.last_run}
            <span class="rowtime lastrun {t.last_run.status}" title="Last run: {stat(t.last_run.status).label}">{fmtAgoShort(t.last_run.ended_at || t.last_run.started_at)}</span>
          {/if}
        {/if}
        {#if confirmTask === t.id}
          <!-- Layout wrapper only: the click handler shields the row underneath. -->
        <span class="rowconfirm" role="presentation" onclick={(e) => e.stopPropagation()}>
            <span class="confirm">Delete?</span>
            <button class="linkbtn danger" disabled={busyTask === t.id}
              onclick={(e) => { e.stopPropagation(); delTask(t.id) }}>{busyTask === t.id ? '…' : 'yes'}</button>
            <button class="linkbtn" onclick={(e) => { e.stopPropagation(); confirmTask = '' }}>no</button>
          </span>
        {:else if renameTask !== t.id}
          <button class="rowkebab" title="Task actions" aria-haspopup="menu" aria-expanded={menuTask === t.id}
            onclick={(e) => toggleTaskMenu(e, t)}><Icon name="ellipsis-vertical" size={14} /></button>
          {#if menuTask === t.id}
            <!-- svelte-ignore a11y_click_events_have_key_events -->
            <!-- The handler only shields the row underneath; it is not an action, so
                 there is nothing for a keyboard twin to do. -->
            <div class="chatmenu taskmenu" role="menu" tabindex="-1" style="left:{menuPos.x}px; top:{menuPos.y}px"
              onclick={(e) => e.stopPropagation()}>
              <button class="cmitem" role="menuitem" onclick={() => toggleTaskStar(t)}>
                <Icon name="star" size={14} /> {t.starred ? 'Unstar' : 'Star'}
              </button>
              <button class="cmitem" role="menuitem" onclick={() => startTaskRename(t)}>
                <Icon name="pencil" size={14} /> Rename
              </button>
              <button class="cmitem" role="menuitem" onclick={() => toggleTaskPause(t)}>
                <Icon name={t.paused ? 'play' : 'pause'} size={14} /> {t.paused ? 'Enable' : 'Disable'}
              </button>
              <button class="cmitem" role="menuitem" onclick={() => editTask(t)}>
                <Icon name="pencil" size={14} /> Edit…
              </button>
              <div class="cmdiv"></div>
              <button class="cmitem danger" role="menuitem"
                onclick={() => { menuTask = ''; confirmTask = t.id }}>
                <Icon name="trash" size={14} /> Delete
              </button>
            </div>
          {/if}
        {/if}
      </div>
      {#if (t.schedule.kind !== 'manual' || nextIn) && renameTask !== t.id}
        <div class="tmeta">
          {#if t.schedule.kind !== 'manual'}<span class="tag sched" title={t.schedule_desc}>{shortSched(t.schedule_desc) || t.schedule_desc}</span>{/if}
          {#if nextIn}<span class="nextin" title="Next run">{nextIn}</span>{/if}
        </div>
      {/if}
    </div>
  {/snippet}

  {#if $route.tab === 'screens'}
    <ScreensNav />
  {:else if $route.tab === 'files'}
    <FilesTree />
  {:else}
  <div class="dlist" onscroll={() => { menuChat = ''; menuTask = '' }}>
    {#if $route.tab === 'chats'}
      <button class="newrow" onclick={newChat}><Icon name="plus" size={15} /> New chat</button>
      {#if !$chats.length}<div class="none">{$listsLoaded ? 'No conversations yet.' : 'Loading…'}</div>{/if}
      {#if starredChats.length}
        <div class="datesep">Starred</div>
        {#each starredChats as s (s.chat_id)}{@render chatRow(s)}{/each}
      {/if}
      {#each chatRows as { item: s, sep } (s.chat_id)}
        {#if sep}<div class="datesep">{sep}</div>{/if}
        {@render chatRow(s)}
      {/each}
    {:else}
      <button class="newrow" onclick={() => openTask('new')}><Icon name="plus" size={15} /> New task</button>
      {#if taskActionError}
        <div class="task-action-error" role="alert">
          <span>{taskActionError}</span>
          <button class="open" onclick={() => taskActionError = ''}>Dismiss</button>
        </div>
      {/if}
      {#if !$tasks.length}<div class="none">{$listsLoaded ? 'No tasks yet.' : 'Loading…'}</div>{/if}
      {#if starredTasks.length}
        <div class="datesep">Starred</div>
        {#each starredTasks as t (t.id)}{@render taskRow(t)}{/each}
      {/if}
      {#each taskRows as { item: t, sep } (t.id)}
        {#if sep}<div class="datesep">{sep}</div>{/if}
        {@render taskRow(t)}
      {/each}
    {/if}
  </div>
  {/if}

  {#if usageLabel}
    <div class="usagehud" title={usageTitle}>
      <span class="uhicon"><Icon name="cpu" size={13} /></span><span class="uhlabel">Today · {usageLabel}</span>
    </div>
  {/if}
</div>

<style>
  .task-action-error { display: flex; align-items: center; gap: 8px; padding: 12px; color: var(--danger); font-size: var(--text-sm); }
  .task-action-error span { min-width: 0; overflow-wrap: anywhere; }
  .task-action-error .open { flex: none; padding: 4px 8px; border: 1px solid var(--line); border-radius: var(--radius-pill); background: var(--surface); color: var(--text); font: inherit; cursor: pointer; }
  .profile-header { position: relative; padding: 10px 12px; min-width: 0; }
  .profile-trigger {
    display: flex; align-items: center; gap: 10px; width: 100%; padding: 8px;
    border: 1px solid transparent; border-radius: var(--radius-sm); background: none;
    color: var(--text); font: inherit; text-align: left; cursor: pointer;
  }
  .profile-trigger:hover .activename { color: var(--p); }
  .profile-trigger:focus-visible { outline: 2px solid var(--p); outline-offset: 2px; }
  .profile-mark {
    position: relative; display: grid; place-items: center; flex: none; width: 28px; height: 28px;
    border: 1.5px solid var(--p); border-radius: var(--radius-pill);
    background: var(--p); color: var(--p-ink); font-size: var(--text-xs); font-weight: var(--fw-bold);
  }
  .actdot {
    position: absolute; top: -1px; right: -1px;
    width: 8px; height: 8px; border-radius: var(--radius-pill);
    background: var(--warning);
    border: 1.5px solid var(--surface);
  }
  .actdot.inmenu { position: static; margin-left: auto; border-color: var(--surface); }

  .activename {
    flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    font-size: var(--text-sm); font-weight: var(--fw-semibold); color: var(--text);
  }

  .profdot {
    width: 8px; height: 8px; flex: none; border-radius: var(--radius-pill);
    background: var(--dot, var(--accent));
  }
  .profname {
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    font-weight: var(--fw-medium);
  }

  /* The profile picker opens below the current-profile button. */
  .profmenu {
    position: absolute; top: calc(100% - 4px); left: 12px; right: 12px; z-index: var(--z-modal);
    max-height: calc(100vh - 90px); overflow-y: auto; display: flex; flex-direction: column;
    padding: 4px; background: var(--surface-elevated); border: 1px solid var(--line);
    border-radius: var(--radius-sm); box-shadow: var(--shadow-lg);
  }
  .profitem {
    display: flex; align-items: center; gap: 8px; width: 100%;
    padding: 6px 8px; cursor: pointer; text-align: left;
    border: none; background: none; font: inherit; font-size: var(--text-xs);
    color: var(--text); border-radius: var(--radius-xs, 6px);
    transition: background var(--dur-fast) var(--ease-out);
  }
  .profitem:hover { background: var(--surface-hover); }
  .profitem .profname { flex: 1; font-weight: var(--fw-medium); }
  .profitem.active { color: var(--muted); cursor: default; }
  .profitem.active:hover { background: none; }
  .profitem :global(svg) { flex: none; opacity: .7; }
  .profdivider { height: 1px; flex: none; margin: 4px 0; background: var(--line); }

  /* Create-profile modal: uses the global .modal shell; just a lead line here. */
  .profcreate { width: min(460px, 92vw); }
  .pc-lead { font-size: var(--text-sm); color: var(--text-muted); line-height: var(--leading-normal); margin: -2px 0 6px; }

  /* Chat row: title + a hover-revealed kebab (⋮) that opens a Star/Rename/Delete
     menu. Delete reuses the inline "Delete?" confirm (same idiom as the Files
     modal) and is permanent. */
  /* Date section header between chat rows: last-message day, left-aligned and
     muted so it frames the group without competing with the chat titles. The
     first-child rule drops the top margin so "Recent" hugs the list top. */
  .datesep { font-size: 11px; font-weight: 600; letter-spacing: .3px; color: var(--muted); text-transform: uppercase; padding: 2px 8px; margin: 10px 0 2px; }
  .datesep:first-child { margin-top: 2px; }
  .chatrow { display: flex; align-items: center; gap: 8px; }
  .clabel { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chatunread .clabel { font-weight: 600; }
  /* ACP origin badge: the listener Connection's name, never the
     client's own self-reported clientInfo. The live dot marks a remote client
     driving the chat right now. */
  .originbadge { flex: none; display: inline-flex; align-items: center; white-space: nowrap; color: var(--text-muted); }
  .originbadge.live { color: color-mix(in srgb, var(--success) 78%, var(--text)); border-color: color-mix(in srgb, var(--success) 40%, var(--line)); }
  .originbadge.live::before { content: ''; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: var(--success); margin-right: 4px; }
  /* Last-activity stamp, right-aligned; the hover swaps it for the delete
     affordance so the row's right slot never doubles up. */
  .rowtime { flex: none; font-size: 11px; color: var(--text-faint); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .chatrow:hover .rowtime, .chatrow:focus-within .rowtime,
  .ttask:hover .rowtime, .ttask:focus-within .rowtime { display: none; }
  /* Task last-run stamp: faint by default, but a failed/waiting last run tints
     the time so a bad outcome reads at a glance even with the row unopened. */
  .lastrun.failed { color: var(--danger); }
  .lastrun.needs_input { color: var(--accent); }
  .rowconfirm { flex: none; display: inline-flex; align-items: center; gap: 7px; }
  .rowconfirm .confirm { color: var(--danger); font-size: 12px; }
  .rowconfirm .linkbtn { border: none; background: none; font: inherit; font-size: 12px; cursor: pointer; padding: 0; color: var(--accent); }
  .rowconfirm .linkbtn:hover { text-decoration: underline; }
  .rowconfirm .linkbtn.danger { color: var(--muted); }
  .rowconfirm .linkbtn.danger:hover { color: var(--danger); }
  .rowconfirm .linkbtn.danger:disabled { cursor: default; opacity: .6; }

</style>
