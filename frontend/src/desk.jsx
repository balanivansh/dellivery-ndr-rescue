import React, { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Bell, ChevronRight, CirclePause, CloudUpload, Download, History, MessageSquare, PhoneCall, Search, Send, X } from 'lucide-react'
import { api, humanize, money, timestamp, useResource } from './api'
import { Brand, Empty, languages, Notice, reasons, Section, Status, statuses } from './components'

const activeCallStatuses = ['queued', 'ringing', 'in-progress']

function callLabel(call) {
  if (call.action_state === 'failed') return 'Action failed'
  if (call.action_state === 'applied') {
    return { reattempt: 'Rescheduled via Voice', rto: 'RTO via Voice', agent: 'Escalated via Voice' }[call.mapped_action]
  }
  return { 'in-progress': 'In Progress', 'no-answer': 'No Answer' }[call.status] || humanize(call.status)
}

function VoiceCalls({ awb, refreshKey }) {
  const path = '/api/ops/shipments/' + encodeURIComponent(awb)
  const { data, error, refresh } = useResource(path + '/voice-calls', refreshKey)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const calls = data?.voice_calls || []
  const latest = calls[0]
  const active = latest && (activeCallStatuses.includes(latest.status) || latest.action_state === 'processing')
  const canTrigger = data?.enabled && data.eligible
  const canSimulate = canTrigger && active && latest.provider === 'simulator'

  async function submit(url, body) {
    setBusy(true)
    setFailure('')
    try { await api(url, 'POST', body) }
    catch (error) { setFailure(error.message) }
    finally { refresh(); setBusy(false) }
  }

  if (!canTrigger && !calls.length && !error) return null
  return <Section title="Voice calls"
    action={canTrigger && <button className="btn" disabled={busy || active}
      onClick={() => submit(path + '/voice-call')}><PhoneCall size={15} />Trigger Voice Call</button>}>
    <Notice error>{error || failure}</Notice>
    {canSimulate && <div className="flex flex-wrap gap-2 px-4 pb-3">
      {[['1', 'Simulate: Press 1 Reschedule'], ['2', 'Press 2 RTO'], ['3', 'Press 3 Ops'], ['no-answer', 'No Answer']].map(([digits, label]) =>
        <button key={digits} className="btn btn-small" disabled={busy}
          onClick={() => submit('/api/ops/voice-calls/' + encodeURIComponent(latest.id) + '/simulate', { digits })}>{label}</button>
      )}
    </div>}
    {calls.length > 0 && <ol className="timeline">{calls.map(call => <li key={call.id}>
      <span className="square indigo"><PhoneCall size={14} /></span>
      <div><strong className={'pill ' + (call.action_state === 'applied' ? 'green' : 'neutral')}>{callLabel(call)}</strong>
        <time>{timestamp(call.created_at)} · {humanize(call.provider)} · {call.language}
          {call.duration_seconds ? ' · ' + call.duration_seconds + ' s · ' + money(call.estimated_cost_inr) : ''}</time></div>
    </li>)}</ol>}
  </Section>
}

function Drawer({ awb, close, refreshKey }) {
  const { data, error } = useResource('/api/ops/shipments/' + encodeURIComponent(awb), refreshKey)
  const dialog = useRef(null)
  const [draft, setDraft] = useState('')
  const [feedback, setFeedback] = useState('')
  const [failure, setFailure] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { const node = dialog.current; node.showModal(); return () => node.close() }, [])
  const shipment = data?.shipment
  const conversation = data?.conversation
  async function action(path, body, success) {
    setBusy(true); setFailure(''); setFeedback('')
    try {
      const result = await api('/api/ops/conversations/' + encodeURIComponent(conversation.id) + '/' + path, 'POST', body)
      setFeedback(typeof success === 'function' ? success(result) : success)
      return true
    } catch (error) { setFailure(error.message); return false } finally { setBusy(false) }
  }
  async function reply(event) {
    event.preventDefault()
    if (await action('agent-message', { text: draft.trim(), agent_name: 'Fatima' }, 'Reply sent.')) setDraft('')
  }
  const canReply = Boolean(conversation && shipment?.human_takeover && !shipment?.opted_out)
  return <dialog className="drawer" ref={dialog} aria-labelledby="drawer-title"
    onCancel={event => { event.preventDefault(); close() }}
    onClick={event => { if (event.target === event.currentTarget) close() }}>
    <div className="drawer-inner">
      <header className="drawer-head"><div><p className="muted text-xs">Shipment detail</p><h2 id="drawer-title">{awb}</h2></div>
        <button className="icon-btn" onClick={close} aria-label="Close shipment details"><X size={21} /></button></header>
      <Notice error>{error || failure}</Notice><Notice>{feedback}</Notice>
      {!data && !error && <Empty loading>Loading shipment</Empty>}
      {shipment && <>
        <div className="flex flex-wrap items-center gap-2"><Brand brand={shipment.brand} /><Status row={{ ...shipment, ...conversation }} /><span className="muted text-sm">COD {money(shipment.cod_amount)}</span></div>
        <a className="btn self-start" href={'/chat/' + encodeURIComponent(awb)} target="_blank" rel="noreferrer"><ArrowUpRight size={16} />Open customer chat</a>
        <VoiceCalls awb={awb} refreshKey={refreshKey} />
        <Section title="Conversation" subtitle={shipment.human_takeover ? 'AI paused · Desk in control' : 'Automated replies enabled'}>
          <div className="flex gap-2 flex-wrap px-4 pb-4">
            <button className={'btn ' + (shipment.human_takeover ? 'active-control' : '')} disabled={!conversation || busy || Boolean(shipment.opted_out)}
              role="switch" aria-checked={Boolean(shipment.human_takeover)}
              onClick={() => action('takeover', { enabled: !shipment.human_takeover, agent_name: 'Fatima' }, 'Takeover updated.')}>
              <CirclePause size={16} />Human takeover
            </button>
            <button className="btn" disabled={!conversation || busy || Boolean(shipment.opted_out || shipment.human_takeover ||
              conversation?.escalated_to_ops || conversation?.state === 'closed')}
              onClick={() => action('remind', undefined, result => result.action === 'no_reply' ? 'Escalated to Ops.' : result.messages?.length ? 'Reminder sent.' : 'No reminder sent.')}>
              <Bell size={16} />{conversation?.reminder_sent ? 'Escalate' : 'Send reminder'}
            </button>
          </div>
          {data.messages.length ? <div className="desk-transcript">{data.messages.map(message => <article key={message.id}>
            <div><strong>{humanize(message.sender)}</strong><time>{timestamp(message.created_at)}</time></div>
            <p dir="auto">{message.text_display}</p>
          </article>)}</div> : <Empty>No messages yet</Empty>}
          <form className="reply-form" onSubmit={reply}>
            {shipment.opted_out ? <span className="pill rose">Opted out · replies disabled</span>
              : !canReply && <span className="muted text-xs">Enable takeover to send a manual reply.</span>}
            <label className="field">Manual agent reply<textarea value={draft} onChange={event => setDraft(event.target.value)} disabled={!canReply || busy} rows={2} /></label>
            <button className="btn primary" disabled={!canReply || busy || !draft.trim()}><Send size={15} />Send reply</button>
          </form>
        </Section>
        <Section title="Shipment timeline" subtitle="All events in chronological order · IST">
          <ol className="timeline">{data.timeline_events.map(event => <li key={event.id}>
            <span className="square indigo">{event.event_type.includes('message') || event.event_type.includes('reply') ? <MessageSquare size={14} /> : <History size={14} />}</span>
            <div><strong>{event.summary}</strong><time>{timestamp(event.created_at)}</time></div>
          </li>)}</ol>
          {!data.timeline_events.length && <Empty>No events recorded</Empty>}
        </Section>
      </>}
    </div>
  </dialog>
}

export default function Desk({ refreshKey }) {
  const [filters, setFilters] = useState({})
  const [selected, setSelected] = useState('')
  const [syncing, setSyncing] = useState(false)
  const [notice, setNotice] = useState(null)
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value))
  const { data, error } = useResource('/api/ops/shipments?' + query, refreshKey)
  const brands = useResource('/api/ops/brands', refreshKey).data?.brands || []
  async function sync() {
    setSyncing(true); setNotice(null)
    try {
      const result = await api('/api/ops/sheets/sync', 'POST')
      setNotice({ text: result.message + ' (' + result.synced_rows + ' rows)' })
    } catch (error) { setNotice({ text: error.message, error: true }) } finally { setSyncing(false) }
  }
  const sets = [
    ['status', 'Status', statuses.map(value => [value, humanize(value)])],
    ['reason_code', 'Reason', reasons.map(value => [value, humanize(value)])],
    ['brand', 'Brand', brands.filter(row => row.brand_name !== 'default').map(row => [row.brand_name, row.brand_name])],
    ['language', 'Language', Object.entries(languages)],
    ['escalated', 'Escalated', [['true', 'Yes'], ['false', 'No']]],
    ['human_takeover', 'Takeover', [['true', 'On'], ['false', 'Off']]],
  ]
  return <>
    <Section title="Shipment queue" subtitle={data ? data.shipments.length + ' matching shipments' : 'Filter and review delivery exceptions'}
      action={<div className="flex flex-wrap gap-2"><button className="btn" disabled={syncing} onClick={sync}><CloudUpload size={16} />{syncing ? 'Syncing…' : 'Sync escalations'}</button>
        <a className="btn" href="/api/ops/escalations.csv" download><Download size={16} />Export CSV</a></div>}>
      <Notice error={notice?.error}>{notice?.text}</Notice><Notice error>{error}</Notice>
      <div className="filters">
        <label className="field search-field">Search<div className="search"><Search size={16} /><input placeholder="AWB or brand" value={filters.q || ''} onChange={event => setFilters({ ...filters, q: event.target.value })} /></div></label>
        {sets.map(([key, label, options]) => <label className="field" key={key}>{label}<select value={filters[key] || ''} onChange={event => setFilters({ ...filters, [key]: event.target.value })}>
          <option value="">All</option>{options.map(([value, name]) => <option value={value} key={value}>{name}</option>)}
        </select></label>)}
      </div>
      {data?.shipments.length ? <div className="table-wrap"><table><thead><tr><th>AWB</th><th>Brand</th><th>Reason</th><th>Language</th><th>Status</th><th>Updated · IST</th><th><span className="sr-only">Details</span></th></tr></thead>
        <tbody>{data.shipments.map(row => <tr key={row.awb}>
          <td className="mono"><button className="text-btn" onClick={() => setSelected(row.awb)}>{row.awb}</button></td>
          <td><Brand brand={row.brand} /></td><td>{humanize(row.reason_code)}</td>
          <td>{languages[row.language || row.preferred_language] || '—'}</td><td><Status row={row} /></td>
          <td>{timestamp(row.updated_at)}</td><td><button className="icon-btn" aria-label={'View shipment ' + row.awb} onClick={() => setSelected(row.awb)}><ChevronRight size={18} /></button></td>
        </tr>)}</tbody></table></div> : !error && <Empty loading={!data}>{data ? 'No shipments match these filters' : 'Loading shipments'}</Empty>}
    </Section>
    {selected && <Drawer key={selected} awb={selected} close={() => setSelected('')} refreshKey={refreshKey} />}
  </>
}
