import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const source = (await readFile(new URL('../src/api.js', import.meta.url), 'utf8')).replaceAll('import.meta.env', '({})')
const { api, detailText } = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))

async function failWith(status, body) {
  const saved = globalThis.fetch
  globalThis.fetch = async () => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  try {
    await api.revisar('CHM-1', 'x')
    assert.fail('should throw')
  } catch (e) {
    return e
  } finally {
    globalThis.fetch = saved
  }
}

test('409 with string detail shows the backend text', async () => {
  const e = await failWith(409, { detail: 'Chamado já foi revisado.' })
  assert.equal(e.message, 'Chamado já foi revisado.')
})

test('422 with a list of errors joins their msg, never an object', async () => {
  const e = await failWith(422, { detail: [{ msg: 'Input should be a valid string', loc: ['body'] }, { msg: 'Field required' }] })
  assert.equal(e.message, 'Input should be a valid string; Field required')
})

test('domain error body still wins', async () => {
  const e = await failWith(400, { error: { kind: 'entrada', message: 'SKU não pertence ao pedido.' } })
  assert.equal(e.kind, 'entrada')
  assert.equal(e.message, 'SKU não pertence ao pedido.')
})

test('odd detail shapes fall back to the status line', async () => {
  for (const detail of [null, 42, {}, [{}], [{ msg: { a: 1 } }]]) assert.equal(detailText(detail), null)
  const e = await failWith(418, { detail: { nested: true } })
  assert.equal(e.message, 'Erro HTTP 418')
})
