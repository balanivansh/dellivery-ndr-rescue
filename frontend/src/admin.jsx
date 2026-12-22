import React, { useState } from 'react'
import { Activity, Clock3, ShieldCheck, WifiOff } from 'lucide-react'
import { humanize, money, number, timestamp, useResource } from './api'
import { Empty, Notice, Section } from './components'

export default function Admin({ metrics, error, refreshKey }) {
  const health = useResource('/api/tms/health', refreshKey)
  const shipments = useResource('/api/ops/shipments', refreshKey)
  const [awb, setAwb] = useState('')
  const [awbFilter, setAwbFilter] = useState('')
  const matches = shipments.data?.shipments.filter(row => row.awb === awb ||
    row.awb.toLowerCase().includes(awbFilter.trim().toLowerCase())) || []
  const detail = useResource(awb ? '/api/ops/shipments/' + encodeURIComponent(awb) : null, refreshKey)
  const keyRows = Object.entries(health.data?.rate_limiter || metrics?.tms_telemetry || {})
  const totals = ['requests_last_60s', 'http_429', 'server_retries', 'connection_retries'].map(key =>
    keyRows.reduce((sum, [, row]) => sum + (row[key] || 0), 0))
  const labels = [['Requests · last 60 s', Activity, 'indigo'], ['HTTP 429s', Clock3, 'amber'],
    ['Server retries', Activity, 'sky'], ['Connection retries', WifiOff, 'rose']]
  return <>
    <Notice error>{error || health.error || shipments.error || detail.error}</Notice>
    <div className="admin-kpis">{labels.map(([label, Icon, tone], index) => <div className="card kpi" key={label}>
      <div className="kpi-top"><span>{label}</span><span className={'square ' + tone}><Icon size={17} /></span></div>
      <strong>{health.data || metrics ? number(totals[index]) : '—'}</strong>
    </div>)}</div>
    <Section title="TMS API health" subtitle="Rate limit and retry activity by credential">
      {keyRows.length ? <div className="table-wrap"><table><thead><tr><th>Credential</th><th>Requests / min</th><th>Total requests</th><th>429s</th><th>5xx retries</th><th>Dropped connection retries</th></tr></thead>
        <tbody>{keyRows.map(([key, row]) => <tr key={key}><td className="mono">{key.slice(0, 12)}…</td><td>{row.requests_last_60s}</td>
          <td>{row.total_requests}</td><td>{row.http_429}</td><td>{row.server_retries}</td><td>{row.connection_retries}</td></tr>)}</tbody>
      </table></div> : <Empty>No TMS traffic recorded in this process</Empty>}
    </Section>
    <Section title="Model fallback chain" subtitle="Gemini → Groq · Attempts, successful turns and estimated cost">
      <div className="table-wrap"><table><thead><tr><th>Tier</th><th>Provider / model</th><th>Calls</th><th>Successes</th><th>Failures</th><th>Input tokens</th><th>Output tokens</th><th>Estimated cost</th></tr></thead>
        <tbody>{metrics?.llm_model_telemetry?.map(model => <tr key={[model.tier_index, model.tier, model.provider, model.model].join(':')}>
          <td><span className="pill indigo">{humanize(model.tier)}</span></td><td>{humanize(model.provider)} <span className="muted mono">{model.model}</span></td>
          <td>{number(model.calls ?? model.attempts)}</td><td>{number(model.successes)}</td><td>{number(model.failures)}</td>
          <td>{number(model.input_tokens)}</td><td>{number(model.output_tokens)}</td><td>{money(model.estimated_cost_inr)}</td>
        </tr>)}</tbody></table></div>
    </Section>
    <Section title="Shipment audit" subtitle="TMS write attempts and masked conversation records"
      action={<div className="flex flex-wrap items-end gap-2">
        <label className="field">AWB search<input type="search" value={awbFilter} onChange={event => setAwbFilter(event.target.value)} /></label>
        <label className="field">Shipment<select value={awb} onChange={event => setAwb(event.target.value)}>
          <option value="">{matches.length || !awbFilter ? 'Select an AWB' : 'No matching AWBs'}</option>
          {matches.map(row => <option key={row.awb} value={row.awb}>{row.awb} · {row.brand}</option>)}
        </select></label>
      </div>}>
      {!awb ? <Empty>Select a shipment to inspect</Empty> : !detail.data ? <Empty loading={!detail.error}>{detail.error || 'Loading audit'}</Empty> : <>
        <div className="table-wrap"><table><thead><tr><th>Action</th><th>Idempotency key</th><th>Attempts</th><th>HTTP status</th><th>Result</th></tr></thead>
          <tbody>{detail.data.tms_write_audit.map(row => <tr key={row.id}><td>{humanize(row.action)}</td><td className="mono">{row.idempotency_key}</td>
            <td>{row.attempts}</td><td>{row.response_status ?? '—'}</td><td><span className={'pill ' + (row.succeeded ? 'green' : 'rose')}>{row.succeeded ? 'Succeeded' : 'Failed'}</span></td></tr>)}</tbody>
        </table></div>
        {!detail.data.tms_write_audit.length && <Empty>No write attempts recorded</Empty>}
        <div className="privacy-head"><ShieldCheck size={19} /><h3>Legal / PII audit</h3></div>
        {detail.data.messages.length ? <div className="desk-transcript">{detail.data.messages.map(message => <article key={message.id}>
          <div><strong>{humanize(message.sender)}</strong><time>{timestamp(message.created_at)}</time></div><p dir="auto">{message.text_masked}</p>
        </article>)}</div> : <Empty>No masked messages recorded</Empty>}
      </>}
    </Section>
  </>
}
