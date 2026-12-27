<script lang="ts">
  import { SvelteMap } from 'svelte/reactivity'
  import { api } from '../transport/api/index.ts'
  import { go } from '../router.ts'
  import { pendingPriceWatch, previewExpanded, profileEpoch, type WatchSelection } from '../store.ts'
  import { CardSourceSocket } from '../transport/cardSourceSocket.ts'
  import { filePreview } from '../lib/cardPreview.ts'
  import { cardSources } from '../lib/cardSources.ts'
  import type { CardSourceEvent } from '../schemas/card_source.ts'
  import { asComponent, asComponents } from '../lib/a2ui.ts'
  import { errText } from '../lib/errors.ts'
  import A2UISurface from './items/A2UISurface.svelte'
  import type { CardInstancePreview } from '../schemas/card_instance.ts'
  import type { ThreadItem } from '../schemas/events.ts'

  let { path, revision }: { path: string; revision: string } = $props()
  let instance: CardInstancePreview | null = $state(null)
  let openedSources = $state.raw<ReturnType<typeof cardSources>>()
  let onFileSource = $state<ReturnType<typeof filePreview>['onEvent']>()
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

  function registerInlineSource(id: string) {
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
    previewExpanded.set(false)
    pendingPriceWatch.set(selected)
    go('/tasks/t/new')
  }

  $effect(() => {
    const p = path
    void $profileEpoch
    instance = null; openedSources = undefined; error = ''; sourceStates = {}
    const preview = filePreview(p, api.previewCardInstance, (result, states) => {
      openedSources ??= cardSources(result.message.data)
      instance = result; sourceStates = states; error = ''
    }, cause => { error = errText(cause) })
    onFileSource = preview.onEvent
    const stream = new CardSourceSocket({ onReady: preview.load, onEvent: preview.onEvent }).connect()
    // Reload the snapshot without remounting source controls when the editor text arrives.
    $effect(() => {
      void revision
      void preview.load()
    })
    return () => { preview.close(); stream.close() }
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
      <button class="open" {@attach inline ? registerInlineSource(id) : undefined} onclick={() => startWatch(selected)}>Watch price</button>
    {/if}
  {/snippet}
  <A2UISurface {item} passive filePath={path} previewRevision={instance?.revision} {openedSources} {onFileSource} {sourceAction} />
  {#each unplaced as id}
    <div class="source-controls quote-source"><span class="muted">Quotes · {id}</span> {@render sourceAction(id, false)}</div>
  {/each}
{:else}
  <p class="muted" role="status">Loading instance…</p>
{/if}

<style>
  .quote-source { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin: 8px 0; overflow-wrap: anywhere; }
</style>
