import { useCallback, useEffect, useRef, useState } from 'react'

export async function api(path, method = 'GET', body, signal) {
  const response = await fetch(path, {
    method, signal,
    ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(typeof error.detail === 'string' ? error.detail : 'Request failed (' + response.status + ')')
  }
  return response.json()
}

export function useEventRefresh(eventName, refresh, awb) {
  useEffect(() => {
    if (typeof EventSource === 'undefined') return
    const query = awb ? '?' + new URLSearchParams({ awb }) : ''
    const stream = new EventSource('/api/events/stream' + query)
    stream.addEventListener(eventName, refresh)
    stream.addEventListener('open', refresh)
    return () => stream.close()
  }, [eventName, refresh, awb])
}

export function useResource(path, refreshKey = 0) {
  const [result, setResult] = useState({ path: null, data: null, error: '' })
  const [revision, setRevision] = useState(0)
  const version = useRef(0)
  const refresh = useCallback(() => setRevision(value => value + 1), [])
  const update = useCallback(data => {
    version.current += 1
    setResult({ path, data, error: '' })
  }, [path])
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    async function load() {
      const requestVersion = version.current
      try {
        const data = await api(path, 'GET', undefined, controller.signal)
        if (!controller.signal.aborted && requestVersion === version.current) setResult({ path, data, error: '' })
      } catch (error) {
        if (!controller.signal.aborted && requestVersion === version.current) {
          setResult(previous => ({ path, data: previous.path === path ? previous.data : null, error: error.message }))
        }
      }
    }
    load()
    return () => controller.abort()
  }, [path, refreshKey, revision])
  return { ...(result.path === path ? result : { data: null, error: '' }), refresh, update }
}

export const number = value => value == null ? '—' : Intl.NumberFormat('en-IN', { maximumFractionDigits: 1 }).format(value)
export const percentage = value => value == null ? '—' : number(value) + '%'
export const money = value => value == null ? '—' : Intl.NumberFormat('en-IN', {
  style: 'currency', currency: 'INR', maximumFractionDigits: 2,
}).format(value)
export const humanize = (value = '') => String(value).replaceAll('_', ' ').toLowerCase().replace(/^./, char => char.toUpperCase())
export function timestamp(value, timeOnly = false) {
  if (!value) return '—'
  const date = new Date(/^\d{4}-\d\d-\d\d \d/.test(value) ? value.replace(' ', 'T') + 'Z' : value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('en-IN', {
    timeZone: 'Asia/Kolkata', timeStyle: 'short', ...(timeOnly ? {} : { dateStyle: 'medium' }),
  }).format(date)
}
