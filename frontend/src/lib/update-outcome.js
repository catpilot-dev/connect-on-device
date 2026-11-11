/**
 * Interpret POST /v1/updates/apply for the update banner. A failed apply comes
 * back as a thrown error (non-2xx, body {error, cod_updated, plugins_updated});
 * a 2xx response that updated nothing is treated as a failure too.
 */
export function updateOutcome({ data, error }) {
  if (error) {
    const body = error.body ?? {}
    return {
      ok: false,
      codUpdated: !!body.cod_updated,
      rebootRequired: !!body.reboot_required,
      message: error.message || 'Update failed',
    }
  }
  const codUpdated = !!data?.cod_updated
  const rebootRequired = !!data?.reboot_required
  if (!codUpdated && !data?.plugins_updated) {
    return { ok: false, codUpdated, rebootRequired, message: data?.error || 'Nothing was updated. Try again later.' }
  }
  return { ok: true, codUpdated, rebootRequired, message: null }
}
