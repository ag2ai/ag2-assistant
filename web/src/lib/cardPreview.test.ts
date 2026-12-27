import { test } from 'node:test'
import assert from 'node:assert/strict'
import { filePreview } from './cardPreview.ts'
import { CardInstancePreview } from '../schemas/card_instance.ts'
import { PriceWatchSources } from '../schemas/task.ts'

const path = 'prices.card-instance.yaml'
function snapshot(revision: string, price: number): CardInstancePreview {
  return {
    revision, snapshot_at: 1, watch: { revision, sources: { right: ['NVDA'] } },
    message: { surface_id: 'pair', version: '1.0', catalog_id: 'cards', title: revision,
      intent: '', component: {}, data: { price } },
  }
}
function update(revision: string, price: number, status = 'updated') {
  return { type: 'assistant.events.CardSourceUpdated', data: {
    path, surface_id: 'pair', source_id: 'right', revision, data: { price },
    status, error: '', code_version: '', approval_required: false,
  } }
}

function files(...responses: CardInstancePreview[]) {
  const shown: CardInstancePreview[] = []
  const preview = filePreview(path, async () => {
    const next = responses.shift()
    assert.ok(next, 'Unexpected preview reload')
    return next
  }, value => shown.push(value), cause => { throw cause })
  return { preview, shown }
}

test('Files and the Tasks picker retain and validate every source ID as data', () => {
  const sources = { ['__proto__']: ['NVDA'], ':__proto__': ['AAPL'], constructor: ['MSFT'] }
  const watch = { revision: 'one', sources }
  assert.deepEqual(PriceWatchSources.parse(watch), watch)
  assert.deepEqual(CardInstancePreview.parse({ ...snapshot('one', 123), watch }).watch, watch)
  assert.throws(() => PriceWatchSources.parse({ ...watch, sources: { ['__proto__']: [42] } }))
})

test('Files keeps the latest streamed quote when the opening snapshot arrives late', async () => {
  const { preview, shown } = files(snapshot('one', 123))
  const loaded = preview.load()
  preview.onEvent(update('one', 149))
  preview.onEvent(update('one', 150))
  await loaded
  assert.deepEqual(shown, [snapshot('one', 150)])
})

test('Files never pairs a new quote with the previous layout or watch revision', async () => {
  const { preview, shown } = files(snapshot('one', 123), snapshot('two', 149))
  const loaded = preview.load()
  preview.onEvent(update('two', 149))
  await loaded
  assert.deepEqual(shown, [snapshot('two', 149)])
})

test('Configuring a sibling restores Watch price without rolling back a later quote', async () => {
  const { preview, shown } = files(snapshot('one', 123), snapshot('two', 123))
  await preview.load()
  const sibling = update('', 123, 'configured')
  sibling.data.source_id = 'custom'
  const loading = preview.onEvent(sibling)
  assert.equal(shown.at(-1)?.watch, null)
  preview.onEvent(update('two', 149))
  preview.onEvent(update('two', 123, 'error'))
  assert.equal(shown.at(-1)?.watch, null)
  await loading
  assert.deepEqual(shown.at(-1), snapshot('two', 149))
  await preview.onEvent(update('two', 151))
  assert.deepEqual(shown.at(-1), snapshot('two', 151))
})

test('A late Refresh response cannot undo a newer streamed update from another source', async () => {
  const { preview, shown } = files(snapshot('one', 123))
  await preview.load()
  const refresh = update('one', 149)
  const ack = { ...refresh, data: { ...refresh.data, created_at: 10 } }
  const next = update('one', 151)
  preview.onEvent(ack)
  preview.onEvent({ ...next, data: { ...next.data, source_id: 'left', created_at: 11 } })
  preview.onEvent(ack)
  assert.deepEqual(shown.at(-1), snapshot('one', 151))
})

test('A reconnect snapshot supersedes an older Refresh response missed by the socket', async () => {
  const { preview, shown } = files(snapshot('one', 123), { ...snapshot('one', 151), snapshot_at: 11 })
  await preview.load()
  const old = update('one', 149)
  await preview.load()
  preview.onEvent({ ...old, data: { ...old.data, created_at: 10 } })
  assert.equal(shown.at(-1)?.message.data.price, 151)
})

test('Files retains an early source error only for the affected revision', async () => {
  const errors: string[] = []
  let revision = 'one'
  const preview = filePreview(path, async () => snapshot(revision, 123),
    (_, states) => errors.push(states.right?.error ?? ''), cause => { throw cause })
  const opening = preview.load()
  const failed = update('one', 123, 'error')
  failed.data.error = 'Unavailable'
  preview.onEvent(failed)
  await opening
  assert.equal(errors.at(-1), 'Unavailable')
  revision = 'two'
  await preview.load()
  assert.equal(errors.at(-1), '')
})

test('A replacement error appears only with the replacement preview', async () => {
  const shown: [string, string][] = []
  let revision = 'one'
  const preview = filePreview(path, async () => snapshot(revision, 123),
    (value, states) => shown.push([value.revision, states.right?.error ?? '']),
    cause => { throw cause })
  await preview.load()
  const original = update('one', 123, 'approval_required')
  original.data.error = 'Review first'
  preview.onEvent(original)
  const failed = update('two', 123, 'error')
  failed.data.error = 'New source failed'
  revision = 'two'
  const loading = preview.onEvent(failed)
  assert.deepEqual(shown.at(-1), ['one', 'Review first'])
  await loading
  assert.deepEqual(shown.at(-1), ['two', 'New source failed'])
})

test('A late recovery clears its own error without replacing fresher sibling data', async () => {
  const shown: [unknown, string][] = []
  const preview = filePreview(path, async () => snapshot('one', 123),
    (value, states) => shown.push([value.message.data.price, states.right?.error ?? '']),
    cause => { throw cause })
  await preview.load()
  const emit = (source_id: string, created_at: number, price: number, error = '') => {
    const event = update('one', price, error ? 'error' : 'updated')
    preview.onEvent({ ...event, data: { ...event.data, source_id, created_at, error } })
  }
  emit('right', 2, 123, 'Unavailable')
  emit('left', 4, 151)
  assert.deepEqual(shown.at(-1), [151, 'Unavailable'])
  emit('right', 3, 149)
  assert.deepEqual(shown.at(-1), [151, ''])
})

for (const status of ['discarded', 'approval_required', 'error']) {
  test(`Files drops the stale watch and reloads the replacement on ${status}`, async () => {
    const replacement = { ...snapshot('two', 151), watch: null }
    const { preview, shown } = files(snapshot('one', 123), replacement)
    await preview.load()
    const event = update(status === 'discarded' ? 'one' : 'two', 999, status)
    const loading = preview.onEvent(event)
    assert.equal(shown.at(-1)?.watch, null)
    await loading
    assert.deepEqual(shown.at(-1), replacement)
  })
}

test('A replacement needing approval invalidates an opening snapshot before it is shown', async () => {
  const replacement = { ...snapshot('two', 151), watch: null }
  const { preview, shown } = files(snapshot('one', 123), replacement)
  const opening = preview.load()
  const event = update('two', 151, 'approval_required')
  preview.onEvent({ ...event, data: { ...event.data, created_at: 2, approval_required: true } })
  await opening
  assert.deepEqual(shown, [replacement])
})

test('Leaving a Profile discards its pending preview and subsequent events', async () => {
  const { preview, shown } = files(snapshot('one', 123))
  const loaded = preview.load()
  preview.close()
  await loaded
  await preview.onEvent(update('one', 149))
  assert.deepEqual(shown, [])
})
