<script lang="ts">
  import { SvelteMap } from 'svelte/reactivity'
  import { api } from '../transport/api/index.ts'
  import { closeAside, go } from '../router.ts'
  import { pendingPriceWatch, profileEpoch, type WatchSelection } from '../store.ts'
  import { CardSourceSocket } from '../transport/cardSourceSocket.ts'
  import { projectSourceEvent } from '../lib/cardSources.ts'
  import type { CardSourceEvent } from '../schemas/card_source.ts'
  import { asComponent, asComponents } from '../lib/a2ui.ts'
  import { errText } from '../lib/errors.ts'
  import A2UISurface from './items/A2UISurface.svelte'
  import type { CardInstancePreview } from '../schemas/card_instance.ts'
  import type { ThreadItem } from '../schemas/events.ts'

  let { path, revision }: { path: string; revision: string } = $props()
  let instance: CardInstancePreview | null = $state(null)
  let error = $state('')
  let sourceStates: Record<string, CardSourceEvent> = $state({})
  const item = $derived.by((): Extract<ThreadItem, { kind: 'a2ui' }> | null => {
    if (!instance) return null
    const message = instance.message
    return { id: 0, kind: 'a2ui', surfaceId: message.surface_id, version: message.version,
      catalogId: message.catalog_id, title: message.title, intent: message.intent,
      component: asComponent(message.component), components: asComponents(message.component._components), data: message.data, sourceStates }
  })
  const watch = $derived.by(() => instance?.watch)
  const inlineSources = new SvelteMap<HTMLElement, string>()
  const unplaced = $derived.by(() => {
    const visible = new Set(inlineSources.values())
    return Object.keys(watch?.sources ?? {}).filter(id => !visible.has(id))
  })

  function place(id: string) {
    return (node: HTMLElement) => {
      inlineSources.set(node, id)
      return () => { inlineSources.delete(node) }
    }
  }

  function selection(sourceId: string): WatchSelection | null {
    if (!watch || !Object.hasOwn(watch.sources, sourceId)) return null
    return { path, sourceId, revision: watch.revision, symbols: watch.sources[sourceId] }
  }

  function startWatch(selected: WatchSelection) {
    pendingPriceWatch.set(selected)
    go('/tasks/t/new')
    closeAside()
  }

  $effect(() => {
    const p = path
    void $profileEpoch
    void revision
    let stale = false
    instance = null; error = ''; sourceStates = {}
    let request = 0
    const load = async () => {
      const current = ++request
      try {
        const result = await api.previewCardInstance(p)
        if (!stale && current === request) { instance = result; error = '' }
      } catch (cause) { if (!stale && current === request) error = errText(cause) }
    }
    const stream = new CardSourceSocket({
      onReady: () => { void load() },
      onEvent: event => {
        if (stale || !item || !instance) return
        const updated = { ...item }
        if (!projectSourceEvent(updated, event, p)) return
        sourceStates = updated.sourceStates || {}
        const metadataChanged = JSON.stringify(updated.data._sources) !== JSON.stringify(instance.message.data._sources)
        if (event.data.status === 'configured' || metadataChanged) {
          instance = { ...instance, watch: null }
          void load()
        } else instance = { ...instance, message: { ...instance.message, data: updated.data } }
      },
    }).connect()
    void load()
    return () => { stale = true; stream.close() }
  })
</script>

{#if error}
  <p role="alert">This Card instance could not be previewed: {error}</p>
  <p class="muted">Open Edit to repair the source, or download the file.</p>
{:else if item}
  <p class="muted">Saved instance · Actions and inputs are inactive.</p>
  {#snippet sourceAction(id: string, inline = true)}
    {@const selected = selection(id)}
    {#if selected}
      <button class="open" {@attach inline ? place(id) : undefined} onclick={() => startWatch(selected)}>Watch price</button>
    {/if}
  {/snippet}
  <A2UISurface {item} passive filePath={path} {sourceAction} />
  {#each unplaced as id}
    <div class="quote-source"><span class="muted">Quotes · {id}</span> {@render sourceAction(id, false)}</div>
  {/each}
{:else}
  <p class="muted" role="status">Loading instance…</p>
{/if}

<style>
  .quote-source { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin: 8px 0; overflow-wrap: anywhere; }
</style>
