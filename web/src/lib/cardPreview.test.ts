import { test } from 'node:test'
import assert from 'node:assert/strict'
import { filePreview } from './cardPreview.ts'
import type { CardInstancePreview } from '../schemas/card_instance.ts'

const path = 'prices.card-instance.yaml'
function snapshot(revision: string, price: number): CardInstancePreview {
  return {
    revision, watch: { revision, sources: { right: ['NVDA'] } },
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

test('Leaving a Profile discards its pending preview and subsequent events', async () => {
  const { preview, shown } = files(snapshot('one', 123))
  const loaded = preview.load()
  preview.close()
  await loaded
  await preview.onEvent(update('one', 149))
  assert.deepEqual(shown, [])
})
