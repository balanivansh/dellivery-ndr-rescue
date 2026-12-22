import React, { useCallback, useState } from 'react'
import { BarChart3, Headphones, LogIn, RefreshCw, Server } from 'lucide-react'
import { createRoot } from 'react-dom/client'
import { api, useEventRefresh, useResource } from './api'
import { Mark, Notice } from './components'
import Executive from './executive'
import Desk from './desk'
import Admin from './admin'
import Chat from './chat'
import './style.css'

const roles = [
  { id: 'ritu', name: 'Ritu', role: 'Ops Head', icon: BarChart3, title: 'Operations overview',
    description: 'Track shipment recovery, resolution times and cost across brands.' },
  { id: 'fatima', name: 'Fatima', role: 'NDR Desk', icon: Headphones, title: 'NDR desk',
    description: 'Review delivery exceptions, respond to customers and manage escalations.' },
  { id: 'karan', name: 'Karan', role: 'TMS Admin', icon: Server, title: 'TMS administration',
    description: 'Monitor integration health, model usage and shipment audit records.' },
]

function Ops() {
  const [role, setRole] = useState(() => roles.find(item => item.id === sessionStorage.getItem('ndr-role')) || roles[0])
  const [refreshKey, setRefreshKey] = useState(0)
  const [polling, setPolling] = useState(false)
  const [notice, setNotice] = useState(null)
  const metrics = useResource('/api/ops/metrics', refreshKey)
  const config = useResource('/api/ops/config')
  const refresh = useCallback(() => setRefreshKey(value => value + 1), [])
  useEventRefresh('ops_updated', refresh)
  async function poll() {
    setPolling(true); setNotice(null)
    try {
      const result = await api('/api/ops/poll-tms?max_pages=2', 'POST')
      setNotice({ text: result.fetched + ' fetched · ' + result.newly_ingested + ' new · ' + result.skipped_duplicates + ' already known' })
      refresh()
    } catch (error) { setNotice({ text: error.message, error: true }) } finally { setPolling(false) }
  }
  return <>
    <header className="topbar"><div className="topbar-inner">
      <a className="brand-lockup" href="/ops"><Mark /><div>Dellivery<span>NDR Rescue</span></div></a>
      <nav aria-label="Demo role" className="roles">
        {roles.map(item => <button key={item.id} aria-pressed={role.id === item.id}
          onClick={() => { setRole(item); sessionStorage.setItem('ndr-role', item.id) }}>
          <item.icon size={16} /><span>{item.name} <small>· {item.role}</small></span>
        </button>)}
      </nav>
      <div className="top-actions">
        {config.data?.google_sign_in_enabled && <span className="pill neutral" title="Google OAuth client configured"><LogIn size={14} />Optional sign-in</span>}
        <button type="button" className="btn" onClick={refresh}><RefreshCw size={16} />Refresh</button>
        <button className="btn primary" onClick={poll} disabled={polling}><RefreshCw size={16} className={polling ? 'animate-spin' : ''} />
          {polling ? 'Polling…' : 'Poll TMS Now'}</button>
      </div>
    </div></header>
    <main className="workspace">
      <header className="page-head"><div><h1>{role.title}</h1><p>{role.description}</p></div></header>
      <Notice error={notice?.error}>{notice?.text}</Notice>
      {role.id === 'ritu' && <Executive metrics={metrics.data} error={metrics.error} refreshKey={refreshKey} />}
      {role.id === 'fatima' && <Desk refreshKey={refreshKey} />}
      {role.id === 'karan' && <Admin metrics={metrics.data} error={metrics.error} refreshKey={refreshKey} />}
    </main>
  </>
}

const chatPath = window.location.pathname.match(/^\/chat\/([^/]+)\/?$/)
let awb
if (chatPath) {
  try { awb = decodeURIComponent(chatPath[1]) } catch { awb = chatPath[1] }
}
createRoot(document.getElementById('root')).render(awb ? <Chat awb={awb} /> : <Ops />)
