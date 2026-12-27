<script lang="ts">
  import { onMount } from 'svelte'
  import { api } from '../../transport/api/index.ts'
  import { INSTANCE_SUFFIX } from '../../lib/cardInstances.ts'
  import type { WatchDraft } from '../../transport/api/tasks.ts'
  import { errText } from '../../lib/errors.ts'
  import { watchThreshold } from '../../lib/taskEdit.ts'
  import { PriceWatch } from '../../schemas/task.ts'
  import type { WatchSelection } from '../../store.ts'

  let { watchDraft = $bindable(), selection }: { watchDraft: WatchDraft | null; selection: WatchSelection | null } = $props()
  let revision = $state('')
  let files = $state<string[]>([])
  let sources = $state<{ id: string; symbols: string[] }[]>([])
  let path = $state('')
  let sourceId = $state('')
  let symbol = $state('')
  let currency = $state('')
  let comparison = $state<PriceWatch['comparison']>('<')
  let thresholdText = $state('')
  const threshold = $derived(watchThreshold(thresholdText))
  let message = $state('Loading saved Card instances…')
  const symbols = $derived(sources.find((source) => source.id === sourceId)?.symbols ?? [])

  onMount(async () => {
    if (selection) {
      path = selection.path
      files = [path]
      sourceId = selection.sourceId
      sources = [{ id: sourceId, symbols: selection.symbols }]
      revision = selection.revision
      message = ''
      return
    }
    try {
      const listing = await api.files()
      files = listing.files.map((file) => file.path).filter((name) => name.endsWith(INSTANCE_SUFFIX))
      message = files.length ? '' : 'Save a Card instance with a quotes source in Files first.'
    } catch (e) { message = errText(e, 'Could not load Files.') }
  })

  $effect(() => {
    const selected = path
    if (selection || !selected) return
    let stale = false
    sources = []
    sourceId = symbol = ''
    message = 'Loading sources…'
    api.priceWatchSources(selected).then((options) => {
      if (stale) return
      revision = options.revision
      sources = Object.entries(options.sources).map(([id, symbols]) => ({ id, symbols }))
      if (sources.length === 1) sourceId = sources[0].id
      message = sources.length ? '' : 'This Card instance has no configured quotes source.'
    }).catch((e) => { if (!stale) message = errText(e, 'Could not open the saved Card instance.') })
    return () => { stale = true }
  })

  $effect(() => {
    const result = PriceWatch.safeParse({ path, source_id: sourceId, symbol, currency, comparison, threshold })
    watchDraft = result.success && symbols.includes(symbol)
      ? { price_watch: result.data, watch_revision: revision } : null
  })
</script>

<div class="watchfields">
  <label>Saved Card instance in Files
    <select bind:value={path} disabled={!!selection || !files.length}>
      <option value="" disabled>Select a saved Card instance</option>
      {#each files as file}<option value={file}>{file}</option>{/each}
    </select>
  </label>
  {#if message}<span class="muted" role="status">{message}</span>{/if}
  <label>Quotes source
    <select bind:value={sourceId} disabled={!!selection || !sources.length} onchange={() => symbol = ''}>
      <option value="" disabled>Select a source</option>
      {#each sources as source}<option value={source.id}>{source.id}</option>{/each}
    </select>
  </label>
  <label>Ticker
    <select bind:value={symbol} disabled={!symbols.length}>
      <option value="" disabled>Select a ticker</option>
      {#each symbols as ticker}<option value={ticker}>{ticker}</option>{/each}
    </select>
  </label>
  <label>Quote currency
    <input placeholder="USD" maxlength="3" pattern="[A-Za-z]{3}" bind:value={currency} />
  </label>
  <label>Condition
    <select bind:value={comparison}>
      {#each PriceWatch.shape.comparison.options as op}<option value={op}>{op}</option>{/each}
    </select>
  </label>
  <label>Threshold
    <input type="number" step="any" oninput={(e) => thresholdText = e.currentTarget.value} />
  </label>
  {#if thresholdText && threshold == null}
    <span role="status">Enter a finite threshold that can be saved without rounding.</span>
  {/if}
</div>

<style>
  .watchfields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; font-size: 13px; }
  label:first-child, label:nth-of-type(2), [role=status] { grid-column: 1 / -1; }
  input, select { width: 100%; box-sizing: border-box; margin-top: 5px; font: inherit; color: var(--ink);
    border: 1px solid var(--line); border-radius: 8px; padding: 7px 9px; background: var(--bg); }
  input:focus, select:focus { outline: none; border-color: var(--accent); box-shadow: var(--focus-ring); }
</style>
