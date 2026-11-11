import { describe, it, expect } from 'vitest'
import { updateOutcome } from '../update-outcome.js'

describe('updateOutcome', () => {
  it('COD updated is a success that reloads', () => {
    expect(updateOutcome({ data: { status: 'ok', cod_updated: true, plugins_updated: false, reboot_required: false } }))
      .toEqual({ ok: true, codUpdated: true, rebootRequired: false, message: null })
  })

  it('plugins updated with reboot required', () => {
    expect(updateOutcome({ data: { status: 'ok', cod_updated: false, plugins_updated: true, reboot_required: true } }))
      .toEqual({ ok: true, codUpdated: false, rebootRequired: true, message: null })
  })

  it('a 2xx response that updated nothing is a failure', () => {
    const o = updateOutcome({ data: { status: 'ok', cod_updated: false, plugins_updated: false } })
    expect(o.ok).toBe(false)
    expect(o.message).toMatch(/nothing was updated/i)
  })

  it('a thrown error carries the backend text', () => {
    const err = new Error('COD update to v1.2 failed; the installed version was kept (see COD log)')
    err.status = 500
    err.body = { status: 'error', error: err.message, cod_updated: false, plugins_updated: false }
    expect(updateOutcome({ error: err })).toEqual({
      ok: false, codUpdated: false, rebootRequired: false,
      message: 'COD update to v1.2 failed; the installed version was kept (see COD log)',
    })
  })

  it('a partial failure still reports what was updated', () => {
    const err = new Error('Plugin update failed: merge conflict')
    err.body = { cod_updated: true, plugins_updated: false, reboot_required: false }
    const o = updateOutcome({ error: err })
    expect(o.ok).toBe(false)
    expect(o.codUpdated).toBe(true)
  })

  it('a network error without a body', () => {
    expect(updateOutcome({ error: new TypeError('Failed to fetch') }).message).toBe('Failed to fetch')
  })
})
