export function workflowQrToken(search: string, key: 'qr' | 'workflow_qr' = 'qr') {
  const value = new URLSearchParams(search).get(key)
  return value && /^[0-9a-f]{32}$/.test(value) ? value : null
}

export function workflowQrPath(token: string) {
  return `/workflow/scan?qr=${token}`
}

export function workflowQrLogin(token: string) {
  return `/login?workflow_qr=${token}`
}

export function compatibleWorkflowAnswers(previous: any[], current: any[], values: Record<string, unknown>) {
  const prior = new Map(previous.map(field => [field.key, field]))
  return Object.fromEntries(current.flatMap(field => {
    const value = values[field.key]
    if (prior.get(field.key)?.type !== field.type || value == null || ['static', 'group', 'attachment'].includes(field.type)) return []
    const optionValue = (option: any) => typeof option === 'object' ? option.value : option
    if (Array.isArray(field.options) && !field.options.some((option: any) => optionValue(option) === value)) return []
    if (typeof value === 'string' && ((field.max_length && value.length > field.max_length) || (field.digits_only && !/^\d+$/.test(value)))) return []
    return [[field.key, value]]
  }))
}
