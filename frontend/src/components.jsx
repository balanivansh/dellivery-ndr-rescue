import React from 'react'
import { AlertCircle, Circle, Inbox, LoaderCircle, PackageCheck } from 'lucide-react'
import { humanize } from './api'

export const languages = { en: 'English', hinglish: 'Hinglish', hi: 'Hindi', ta: 'Tamil' }
export const reasons = ['ADDRESS_ISSUE', 'COD_NOT_READY', 'CUSTOMER_NOT_REACHABLE', 'CUSTOMER_REFUSED', 'FUTURE_DELIVERY_REQUESTED']
export const statuses = ['open', 'escalated', 'rescued_reattempt', 'rescued_address', 'rescued_prepaid', 'rto_confirmed', 'opted_out']

export function Mark() {
  return <span className="mark"><PackageCheck size={21} /></span>
}
export function Brand({ brand }) {
  const palette = { Wakefit: 'indigo', Plum: 'rose', boAt: 'sky', Bewakoof: 'amber' }
  return <span className={'pill ' + (palette[brand] || 'neutral')}>{brand || 'Unknown brand'}</span>
}
export function Status({ row }) {
  const state = row.opted_out ? 'opted_out' : row.status
  const closed = row.state === 'closed' || row.conversation?.state === 'closed'
  const attention = row.human_takeover || state === 'escalated' || row.escalated_to_ops || row.outcome_action === 'no_reply'
  const label = state === 'rto_confirmed' ? 'RTO confirmed'
    : state === 'opted_out' || state?.startsWith('rescued_') ? humanize(state)
    : row.human_takeover ? 'Human takeover' : row.escalated_to_ops ? 'Escalated'
    : row.outcome_action === 'no_reply' ? 'No reply' : closed ? 'Closed'
    : state === 'open' ? 'Active AI' : humanize(state || 'Unknown')
  const tone = ['rto_confirmed', 'opted_out'].includes(state) ? 'rose'
    : state?.startsWith('rescued_') ? 'green' : attention ? 'amber' : closed ? 'neutral' : 'sky'
  return <span className={'pill ' + tone}><Circle size={7} fill="currentColor" />{label}</span>
}
export function Notice({ children, error = false }) {
  if (!children) return null
  return <div className={'notice ' + (error ? 'notice-error' : '')} role={error ? 'alert' : 'status'}>
    {error && <AlertCircle size={17} />}{children}
  </div>
}
export function Empty({ children, loading = false }) {
  const Icon = loading ? LoaderCircle : Inbox
  return <div className="empty"><Icon size={24} className={loading ? 'animate-spin' : ''} /><span>{children}</span></div>
}
export function Section({ title, subtitle, action, children, className = '' }) {
  return <section className={'card ' + className}>
    <div className="section-head"><div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div>{action}</div>
    {children}
  </section>
}
