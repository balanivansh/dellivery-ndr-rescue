import React, { useState } from 'react'
import { Activity, CircleCheck, CircleDollarSign, Clock3, Contact, CornerUpLeft, Flag, LockKeyhole, Pencil, Save, ShieldCheck, X } from 'lucide-react'
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, humanize, money, number, percentage, useResource } from './api'
import { Brand, Empty, languages, Notice, Section } from './components'

const allActions = ['reattempt', 'address_update', 'prepaid', 'rto', 'opt_out', 'no_reply', 'close_politely', 'no_promise', 'redirect']

function Policies({ refreshKey }) {
  const { data, error } = useResource('/api/ops/brands', refreshKey)
  const [draft, setDraft] = useState(null)
  const [failure, setFailure] = useState('')
  const [busy, setBusy] = useState(false)
  function toggle(key, value) {
    const values = draft[key]
    setDraft({ ...draft, [key]: values.includes(value) ? values.filter(item => item !== value) : [...values, value] })
  }
  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setFailure('')
    try {
      const { brand_name, tone, allowed_actions, allowed_languages } = draft
      await api('/api/ops/brands/' + encodeURIComponent(brand_name), 'PUT', { tone: tone.trim(), allowed_actions, allowed_languages })
      setDraft(null)
    } catch (error) { setFailure(error.message) } finally { setBusy(false) }
  }
  return <Section title="Brand policies" subtitle="Control the assistant’s tone, available actions and opening languages.">
    <Notice error>{error || failure}</Notice>
    {!data && !error && <Empty loading>Loading brand policies</Empty>}
    {data && <div className="table-wrap"><table><thead><tr><th>Brand</th><th>Tone</th><th>Allowed actions</th><th>Opening languages</th><th><span className="sr-only">Edit</span></th></tr></thead>
      <tbody>{data.brands.map(brand => <tr key={brand.brand_name}>
        <td><Brand brand={brand.brand_name} /></td><td>{brand.tone}</td><td>{brand.allowed_actions.length} enabled</td>
        <td>{brand.allowed_languages.map(key => languages[key]).join(', ')}</td>
        <td><button className="btn btn-small" onClick={() => { setDraft(brand); setFailure('') }}><Pencil size={14} />Edit</button></td>
      </tr>)}</tbody></table></div>}
    {draft && <form className="policy-form" onSubmit={save}>
      <div className="flex justify-between items-center gap-3"><h3>Edit {draft.brand_name}</h3><button type="button" className="icon-btn" aria-label="Close policy editor" onClick={() => setDraft(null)}><X size={18} /></button></div>
      <label className="field">Tone<input value={draft.tone} required onChange={event => setDraft({ ...draft, tone: event.target.value })} /></label>
      {[['allowed_actions', 'Allowed actions', allActions], ['allowed_languages', 'Opening languages', Object.keys(languages)]].map(([key, label, options]) =>
        <fieldset key={key}><legend>{label}</legend><div className="choices">{options.map(option => <label key={option}>
          <input type="checkbox" checked={draft[key].includes(option)} onChange={() => toggle(key, option)} />
          {languages[option] || humanize(option)}
        </label>)}</div></fieldset>)}
      <button className="btn primary" disabled={busy || !draft.tone.trim() || !draft.allowed_languages.length}><Save size={16} />{busy ? 'Saving…' : 'Save policy'}</button>
    </form>}
  </Section>
}

function Breakdown({ title, values, dimension, color }) {
  const data = Object.entries(values || {}).sort((a, b) => b[1].total_shipments - a[1].total_shipments)
    .map(([name, row]) => ({ name: dimension === 'language' ? languages[name] || humanize(name) : dimension === 'reason' ? humanize(name) : name,
      shipments: row.total_shipments, rescued: row.rescued }))
  return <Section title={title} subtitle="Shipment volume and rescues">
    {data.length ? <div className="chart" aria-label={title}>
      <ResponsiveContainer width="100%" height="100%"><BarChart layout="vertical" data={data} margin={{ top: 6, right: 12, left: 2, bottom: 0 }}>
        <CartesianGrid horizontal={false} stroke="#e2e8f0" strokeDasharray="3 4" />
        <XAxis type="number" allowDecimals={false} tick={{ fill: '#64748b', fontSize: 11 }} axisLine={false} tickLine={false} />
        <YAxis dataKey="name" type="category" width={95} tick={{ fill: '#475569', fontSize: 10 }} axisLine={false} tickLine={false} />
        <Tooltip cursor={{ fill: '#f1f5f9' }} />
        <Bar dataKey="shipments" name="Shipments" fill={color} radius={[0, 4, 4, 0]} maxBarSize={14} />
        <Bar dataKey="rescued" name="Rescued" fill="#10b981" radius={[0, 4, 4, 0]} maxBarSize={14} />
      </BarChart></ResponsiveContainer>
    </div> : <Empty>No shipments to chart</Empty>}
  </Section>
}

function MetricCards({ tiles }) {
  return <div className="kpi-grid">{tiles.map(([name, value, hint, Icon, tone]) => <div className="card kpi" key={name}>
    <div className="kpi-top"><span>{name}</span><span className={'square ' + tone}><Icon size={17} /></span></div>
    <strong>{value}</strong><small>{hint}</small>
  </div>)}</div>
}

function BenchmarkBreakdown({ title, values, label = humanize }) {
  return <Section title={title}>
    <div className="table-wrap"><table>
      <thead><tr><th scope="col">Group</th><th scope="col">Matched / Total</th><th scope="col">Accuracy</th></tr></thead>
      <tbody>{Object.entries(values).map(([key, row]) => <tr key={key}>
        <td>{label(key)}</td><td>{number(row.matched)} / {number(row.total)}</td><td>{percentage(row.accuracy_pct)}</td>
      </tr>)}</tbody>
    </table></div>
  </Section>
}

function Benchmark() {
  const { data, error } = useResource('/api/ops/eval-benchmark')
  const tiles = data?.available && [
    ['Accuracy', percentage(data.accuracy_pct), number(data.matched) + ' / ' + number(data.total) + ' matched', Activity, 'indigo'],
    ['PII leaks', number(data.pii_leaks), 'Target 0', ShieldCheck, data.pii_leaks ? 'rose' : 'green'],
    ['Forbidden promises', number(data.forbidden_promises), 'Target 0', Flag, data.forbidden_promises ? 'rose' : 'green'],
    ['Cost per rescue', money(data.cost_per_rescued_inr), 'Estimated ₹ per rescued shipment', CircleDollarSign, 'indigo'],
    ['Rescues', number(data.rescues), 'Shipments rescued', Contact, 'green'],
    ['Fallback usage', number(data.fallbacks_used), number(data.avg_tokens) + ' average tokens per chat', CornerUpLeft, 'sky'],
  ]
  return <>
    <div><span className="pill indigo"><LockKeyhole size={13} />READ-ONLY BENCHMARK (data/eval_results.jsonl)</span></div>
    <Notice error>{error}</Notice>
    {!data && !error && <Empty loading>Loading benchmark</Empty>}
    {data && !data.available && <Empty>Benchmark results are unavailable</Empty>}
    {tiles && <>
      <MetricCards tiles={tiles} />
      <div className="chart-grid">
        <BenchmarkBreakdown title="By action" values={data.by_action} />
        <BenchmarkBreakdown title="By language" values={data.by_language} label={key => languages[key] || humanize(key)} />
        <BenchmarkBreakdown title="By reason code" values={data.by_reason_code} />
      </div>
    </>}
  </>
}

function LiveOperations({ metrics, error, refreshKey }) {
  const m = metrics || {}
  const rtoRate = m.contacted ? m.rto_confirmed / m.contacted * 100 : null
  const tiles = [
    ['Total contacted', number(m.contacted), 'Shipments reached', Contact, 'indigo'],
    ['Resolved', number(m.resolved), 'Shipments with a recorded resolution', CircleCheck, 'green'],
    ['Rescued', m.rescued_pct == null ? '—' : number(m.rescued_pct) + '%', 'Target >70% of contacted', Activity, 'green'],
    ['Median resolution', m.median_time_to_resolve_minutes == null ? '—' : number(m.median_time_to_resolve_minutes) + ' min', 'Target <2 hours', Clock3, 'sky'],
    ['Cost per rescue', money(m.cost_per_rescued_inr), 'Target ≤₹10 per shipment', CircleDollarSign, 'indigo'],
    ['RTO confirmed', number(m.rto_confirmed), rtoRate == null ? 'Target <24% of contacted' : number(rtoRate) + '% of contacted · target <24%', CornerUpLeft, 'rose'],
    ['Escalated', number(m.escalated), 'Needs desk review', Flag, 'amber'],
  ]
  return <>
    <Notice error>{error}</Notice>
    <MetricCards tiles={tiles} />
    <div className="chart-grid">
      <Breakdown title="By reason code" dimension="reason" values={m.breakdown?.reason_code} color="#6366f1" />
      <Breakdown title="By brand" dimension="brand" values={m.breakdown?.brand} color="#818cf8" />
      <Breakdown title="By language" dimension="language" values={m.breakdown?.language} color="#3b82f6" />
    </div>
    <Policies refreshKey={refreshKey} />
  </>
}

export default function Executive(props) {
  const [benchmark, setBenchmark] = useState(false)
  return <>
    <div className="flex">
      <div role="group" aria-label="Executive view" className="inline-flex max-w-full flex-wrap gap-1 rounded-full border border-slate-200 bg-slate-100 p-1">
        {['Live Operations', '300-Chat Benchmark'].map((label, index) => {
          const selected = benchmark === Boolean(index)
          return <button key={label} type="button" aria-pressed={selected} onClick={() => setBenchmark(Boolean(index))}
            className={'rounded-full px-3 py-2 text-sm font-semibold ' + (selected ? 'bg-white text-indigo-700 shadow-sm' : 'text-slate-600')}>
            {label}
          </button>
        })}
      </div>
    </div>
    {benchmark ? <Benchmark /> : <LiveOperations {...props} />}
  </>
}
