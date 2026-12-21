import React, { useEffect, useRef, useState } from 'react'
import { Check, LockKeyhole, Send } from 'lucide-react'
import { api, money, timestamp, useResource } from './api'
import { Brand, Empty, Mark, Notice, Status } from './components'

export default function Chat({ awb }) {
  const { data, error, refresh } = useResource('/api/chat/' + encodeURIComponent(awb), 3000)
  const [draft, setDraft] = useState('')
  const [sending, setSending] = useState(false)
  const [failure, setFailure] = useState('')
  const [locallyClosed, setLocallyClosed] = useState(false)
  const bottom = useRef(null)
  const count = data?.messages.length
  useEffect(() => { bottom.current?.scrollIntoView({ block: 'end' }) }, [count])
  const closed = locallyClosed || data?.conversation?.state === 'closed' || Boolean(data?.conversation?.resolved_at)
    || ['rto_confirmed', 'rescued_reattempt', 'rescued_prepaid', 'rescued_address', 'opted_out'].includes(data?.status)
  const blocked = !data?.conversation_id || data?.opted_out || closed
  async function send(event) {
    event.preventDefault()
    if (blocked || !draft.trim() || sending) return
    setSending(true); setFailure('')
    try {
      const result = await api('/api/chat/' + encodeURIComponent(data.conversation_id) + '/messages', 'POST', { text: draft.trim() })
      setLocallyClosed(result.conversation?.state === 'closed')
      setDraft('')
      refresh()
    } catch (error) { setFailure(error.message) } finally { setSending(false) }
  }
  return <main className="chat-page">
    <section className="chat-shell" aria-label="Delivery support chat">
      <header className="chat-header"><Mark /><div><h1>Dellivery support</h1><p>{data?.human_takeover ? 'Delivery desk' : 'Delivery assistant'}</p></div></header>
      {data && <div className="order-banner">
        <div className="flex items-center gap-2 flex-wrap"><Brand brand={data.brand} /><Status row={data} /></div>
        <strong>{data.item || 'Your order'}</strong>
        <div className="flex flex-wrap justify-between gap-2 text-sm"><span className="mono">AWB {awb}</span><span>COD {money(data.cod_amount)}</span></div>
      </div>}
      <div className="chat-canvas" role="log" aria-label="Messages">
        <Notice error>{error || failure}</Notice>
        {!data && !error && <Empty loading>Opening your conversation</Empty>}
        {data?.messages.map((message, index) => <article key={index} className={'bubble ' + message.sender}>
          {message.sender === 'human_agent' && <strong>Delivery desk</strong>}
          <p dir="auto">{message.text_display}</p>
          <time>{timestamp(message.created_at, true)} {message.sender === 'customer' && <Check size={13} />}</time>
        </article>)}
        {data && !count && !blocked && <Empty>No messages yet</Empty>}
        <div ref={bottom} />
      </div>
      {(data?.opted_out || closed || (data && !data.conversation_id)) && <div className="chat-status"><LockKeyhole size={14} />
        {data?.opted_out ? 'You’ve opted out of delivery messages.' : closed ? 'This conversation is closed.' : 'This conversation is unavailable.'}</div>}
      <form className="composer" onSubmit={send}>
        <input aria-label="Your message" placeholder={blocked ? 'Messaging unavailable' : 'Type a message'} value={draft} onChange={event => setDraft(event.target.value)} disabled={blocked || sending} />
        <button className="chat-send" aria-label="Send message" disabled={blocked || sending || !draft.trim()}><Send size={19} /></button>
      </form>
    </section>
  </main>
}
