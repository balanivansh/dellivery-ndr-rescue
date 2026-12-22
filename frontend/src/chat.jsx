import React, { useEffect, useRef, useState } from 'react'
import { Check, LockKeyhole, RefreshCw, Send } from 'lucide-react'
import { api, money, timestamp, useEventRefresh, useResource } from './api'
import { Brand, Empty, Mark, Notice, Status } from './components'

function AgentText({ text }) {
  return text.split(/(https?:\/\/[^\s<>]+)/g).map((part, index) => index % 2
    ? <a key={index} className="chat-link" href={part} target="_blank" rel="noreferrer">{part}</a>
    : part)
}

export default function Chat({ awb }) {
  const path = '/api/chat/' + encodeURIComponent(awb)
  const { data, error, refresh, update } = useResource(path)
  useEventRefresh('chat_updated', refresh, awb)
  const [draft, setDraft] = useState('')
  const [outgoing, setOutgoing] = useState(null)
  const [reopening, setReopening] = useState(false)
  const [failure, setFailure] = useState('')
  const bottom = useRef(null)
  const sending = outgoing?.state === 'sending'
  const messages = outgoing?.messages || data?.messages || []
  useEffect(() => { bottom.current?.scrollIntoView({ block: 'end' }) }, [messages.length, outgoing?.state])
  const closed = data?.conversation?.state === 'closed' || Boolean(data?.conversation?.resolved_at)
  const blocked = !data?.conversation_id || data?.opted_out || closed
  function send(event) {
    event.preventDefault()
    if (blocked || !draft.trim() || outgoing) return
    const text = draft.trim()
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
    setDraft('')
    deliver({ text, messages, id, created_at: new Date().toISOString() })
  }
  async function deliver(message) {
    setOutgoing({ ...message, state: 'sending' })
    setFailure('')
    try {
      const result = await api('/api/chat/' + encodeURIComponent(data.conversation_id) + '/messages', 'POST', {
        text: message.text, client_message_id: message.id,
      })
      update(result.chat)
      setOutgoing(null)
    } catch (error) {
      setOutgoing({ ...message, state: 'failed' })
      setFailure(error.message)
      refresh()
    }
  }
  async function reopen() {
    setReopening(true)
    setFailure('')
    try {
      update(await api(path + '/reopen', 'POST'))
      setOutgoing(null)
    } catch (error) {
      setFailure(error.message)
      refresh()
    } finally {
      setReopening(false)
    }
  }
  return <main className="chat-page">
    <section className="chat-shell" aria-label="Delivery support chat">
      <header className="chat-header"><Mark /><div><h1>Dellivery support</h1><p>{data?.human_takeover ? 'Delivery desk' : 'Delivery assistant'}</p></div>
        <button type="button" className="icon-btn ml-auto text-white" aria-label="Refresh chat" title="Refresh chat" onClick={refresh}><RefreshCw size={17} /></button>
      </header>
      {data && <div className="order-banner">
        <div className="flex items-center gap-2 flex-wrap"><Brand brand={data.brand} /><Status row={data} /></div>
        <strong>{data.item || 'Your order'}</strong>
        <div className="flex flex-wrap justify-between gap-2 text-sm"><span className="mono">AWB {awb}</span><span>COD {money(data.cod_amount)}</span></div>
      </div>}
      <div className="chat-canvas" role="log" aria-label="Messages">
        <Notice error>{error || failure}</Notice>
        {!data && !error && <Empty loading>Opening your conversation</Empty>}
        {messages.map(message => <article key={message.id} className={'bubble ' + message.sender}>
          {message.sender === 'human_agent' && <strong>Delivery desk</strong>}
          <p dir="auto">{message.sender === 'agent' ? <AgentText text={message.text_display} /> : message.text_display}</p>
          <time>{timestamp(message.created_at, true)} {message.sender === 'customer' && <Check size={13} />}</time>
        </article>)}
        {outgoing && <article className="bubble customer">
          <p dir="auto">{outgoing.text}</p>
          {sending ?
            <time>{timestamp(outgoing.created_at, true)} <Check size={13} /></time> :
            <div className="bubble-status">Send failed
              <button type="button" disabled={blocked} onClick={() => deliver(outgoing)}>Retry</button>
              <button type="button" onClick={() => setOutgoing(null)}>Dismiss</button>
            </div>}
        </article>}
        {sending && !data?.human_takeover && <div className="bubble typing" role="status">
          <span className="typing-dots" aria-hidden="true"><i /><i /><i /></span>Typing…
        </div>}
        {data && !messages.length && !blocked && !outgoing && <Empty>No messages yet</Empty>}
        <div ref={bottom} />
      </div>
      {(data?.opted_out || closed || (data && !data.conversation_id)) && <div className="chat-status"><LockKeyhole size={14} />
        {data?.opted_out ? 'You’ve opted out of delivery messages.' : closed ? 'This conversation is closed.' : 'This conversation is unavailable.'}</div>}
      {closed && !data?.opted_out && data?.conversation_id ?
        <footer className="composer chat-reopen"><button type="button" className="btn" disabled={sending || reopening} onClick={reopen}>
          {reopening ? 'Reopening…' : 'Need to change something? Reopen chat'}
        </button></footer> :
        <form className="composer" onSubmit={send}>
          <input aria-label="Your message" placeholder={blocked ? 'Messaging unavailable' : 'Type a message'} value={draft} onChange={event => setDraft(event.target.value)} disabled={blocked} />
          <button className="chat-send" aria-label="Send message" disabled={blocked || Boolean(outgoing) || !draft.trim()}><Send size={19} /></button>
        </form>}
    </section>
  </main>
}
