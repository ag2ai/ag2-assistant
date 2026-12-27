<script lang="ts">
  import { untrack, type Snippet } from 'svelte'
  import { CardSourceSocket } from '../../transport/cardSourceSocket.ts'
  import { api } from '../../transport/api/index.ts'
  import { asComponent, asComponents } from '../../lib/a2ui.ts'
  import { profileEpoch } from '../../store.ts'
  import { cardSources, projectSourceEvent, sameSourceCode } from '../../lib/cardSources.ts'
  import CardSourceControls from './CardSourceControls.svelte'
  import type { WireEvent } from '../../schemas/events.ts'
  import Icon from '../Icon.svelte'
  import BasicA2UIComponent from './BasicA2UIComponent.svelte'
  import A2UIComposing from './A2UIComposing.svelte'
  import CardDraftSave from './CardDraftSave.svelte'
  import CardInstanceSave from './CardInstanceSave.svelte'
  import CardImageCopy from './CardImageCopy.svelte'
  import { currentDraft } from '../../lib/cardDrafts.ts'
  import { a2uiComposingSurfaceId, str, withA2UIValue, SURFACE_TITLE } from '../../lib/a2ui.ts'
  import type { A2UIAction, A2UIData } from '../../lib/a2ui.ts'
  import { a2uiAction } from '../../controller.ts'
  import { thread } from '../../store.ts'
  import type { ThreadItem } from '../../schemas/events.ts'

  type Props = {
    item: Extract<ThreadItem, { kind: 'a2ui' }>
    passive?: boolean
    filePath?: string
    previewRevision?: string
    openedSources?: ReturnType<typeof cardSources>
    onFileSource?: (event: WireEvent) => void
    sourceAction?: Snippet<[string]>
  }
  let { item, passive = false, filePath = '', previewRevision, openedSources, onFileSource, sourceAction }: Props = $props()
  const linkedPath = $derived(item.filePath || '')
  const fileTarget = $derived(filePath || linkedPath)
  const readOnly = $derived(passive || !!linkedPath)
  const sources = $derived(cardSources(item.data))
  const sourceIds = $derived(Object.keys(sources))
  const data = $derived(item.data || {})
  const components = $derived(item.components || item.component._components || [item.component])
  const rootKind = $derived(str(item.component.component).toLowerCase())
  // A surface with no layout has nothing to draw — a record that carried data alone.
  const hasLayout = $derived(!!rootKind)
  const title = $derived(item.title || SURFACE_TITLE)
  const isComposingUpdate = $derived(!readOnly && $thread.items.some(
    (entry) => entry.kind === 'agent' && entry.streaming && a2uiComposingSurfaceId(entry.text) === item.surfaceId
  ))
  const actionPending = $derived(!readOnly && $thread.items.some(
    (entry) => entry.kind === 'note' && entry.a2uiActionPending && entry.surfaceId === item.surfaceId
  ))
  let edits: Record<string, unknown> = {}
  const seenSourceUpdates = new Map<string, number | undefined>()
  let inputData: A2UIData = $state({})
  let surface: HTMLDivElement | undefined = $state()

  $effect(() => {
    const latestData = data
    const states = item.sourceStates || {}
    for (const [id, state] of Object.entries(states)) {
      if (state.status === 'updated' && (!seenSourceUpdates.has(id) || seenSourceUpdates.get(id) !== state.created_at)) {
        seenSourceUpdates.set(id, state.created_at)
        const source = sources[id]
        if (source) for (const path of Object.keys(edits)) {
          const prefix = source.path || ''
          if (Object.keys(source.fields).some(name => path === prefix + '/' + name.replace(/~/g, '~0').replace(/\//g, '~1') || path.startsWith(prefix + '/' + name.replace(/~/g, '~0').replace(/\//g, '~1') + '/'))) delete edits[path]
        }
      }
    }
    inputData = untrack(() => Object.entries(edits).reduce((values, [path, value]) => withA2UIValue(values, path, value), latestData))
  })

  function setInputValue(path: string, value: unknown) {
    edits[path] = value
    inputData = withA2UIValue(inputData, path, value)
  }

  // The click carries the data model this instance holds alongside the envelope.
  function submitAction(action: A2UIAction) {
    if (readOnly) return
    a2uiAction(
      {
        version: item.version || '1.0',
        action: { ...action, surfaceId: item.surfaceId, timestamp: new Date().toISOString() },
      },
      { surfaceId: item.surfaceId, data: inputData },
    )
  }
  $effect(() => {
    const path = linkedPath
    const epoch = $profileEpoch
    if (!path) return
    let stale = false
    const stream = new CardSourceSocket({
      onEvent: event => { if (!stale && epoch === $profileEpoch) sourceEvent(event) },
      onReady: () => {
        void api.previewCardInstance(path).then(instance => {
          if (stale || epoch !== $profileEpoch || instance.revision !== item.fileRevision) return
          const message = instance.message
          item = { ...item, fileSurfaceId: message.surface_id, component: asComponent(message.component),
            components: asComponents(message.component._components), data: message.data }
        }).catch(() => {})
      },
    }).connect()
    return () => { stale = true; stream.close() }
  })

  function sourceEvent(event: WireEvent) {
    if (fileTarget) {
      if (projectSourceEvent(item, event, fileTarget)) item = { ...item }
    } else {
      thread.update(current => {
        const items = current.items.map(entry => {
          if (entry.kind !== 'a2ui') return entry
          const updated = { ...entry }
          return projectSourceEvent(updated, event) ? updated : entry
        })
        return { ...current, items }
      })
    }
  }
</script>

{#snippet sourceControls(id: string)}
  <CardSourceControls source={sources[id]} refreshState={item.sourceStates?.[id]} previewRevision={previewRevision ?? item.fileRevision}
    autoRefresh={!openedSources || !sources[id].code || sameSourceCode(openedSources[id], sources[id])}
    target={fileTarget ? { path: fileTarget, source_id: id } : { chat_id: $thread.chat, surface_id: item.surfaceId, source_id: id }}
    onEvent={onFileSource ?? sourceEvent}>
    {@render sourceAction?.(id)}
  </CardSourceControls>
{/snippet}

{#if isComposingUpdate}
  <A2UIComposing />
{:else if hasLayout}
  <div bind:this={surface} class="a2ui-surface a2ui-copyable" class:a2ui-saveable={!readOnly} class:a2ui-has-definition={!readOnly && currentDraft($thread.items, item)} style:width={item.component.width === 'content' ? 'fit-content' : undefined} role="group" aria-label={title}>
    <BasicA2UIComponent {sourceIds} {sourceControls} component={item.component} {components} data={inputData} passive={readOnly} onDataChange={setInputValue} onAction={submitAction} />
    <CardImageCopy target={() => surface} />
    {#if !readOnly}
      <CardInstanceSave {item} localData={() => inputData} />
      {#if currentDraft($thread.items, item)}<CardDraftSave {item} />{/if}
    {/if}
  </div>
{/if}
{#if actionPending}
  <div class="a2ui-action-pending" role="status" aria-label="Submitting action"><Icon name="rotate-cw" size={14} /></div>
{/if}
