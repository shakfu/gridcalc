import { useEffect, useRef, useState } from 'react'
import { bridge } from '../bridge/api'
import type { AskEntry } from '../bridge/types'
import type { AskState } from '../hooks/useAsk'

function EntryView({ entry }: { entry: AskEntry }) {
  const { kind, text, failed, detail } = entry
  return (
    <div className={`ask-entry ${kind}${failed ? ' failed' : ''}`} title={detail || undefined}>
      {text}
      {failed && detail && <div className="ask-detail">{detail}</div>}
    </div>
  )
}

// A conversation with an agent, beside the grid. The agent edits the
// open workbook; it cannot save it.
export function AskPanel({
  ask,
  selected,
  onClose,
}: {
  ask: AskState
  // What the grid has selected, sent along so "this column" has a meaning.
  selected: string
  onClose: () => void
}) {
  const [text, setText] = useState('')
  // The model's name while it is edited.
  const [model, setModel] = useState<string | null>(null)
  // The provider's models, to suggest. Fetched when the field is entered.
  const [offered, setOffered] = useState({ provider: '', models: [] as string[], error: '' })
  const { running, entries } = ask
  const log = useRef<HTMLDivElement>(null)
  const input = useRef<HTMLTextAreaElement>(null)
  // Follow new text only while the end is in view.
  const atEnd = useRef(true)

  useEffect(() => input.current?.focus(), [])
  useEffect(() => {
    if (log.current && atEnd.current) log.current.scrollTop = log.current.scrollHeight
  }, [entries])

  const send = async () => {
    if (!text.trim() || running) return
    atEnd.current = true
    if (await ask.send(text, selected)) setText('')
  }

  const suggest = async () => {
    const { provider } = ask
    if (offered.provider === provider && !offered.error) return
    const r = await bridge
      .ask_models(provider)
      .catch(() => ({ ok: false, models: [], error: 'no answer' }))
    setOffered({ provider, models: r.models, error: r.error ?? '' })
  }

  const chooseModel = async () => {
    if (model !== null && model.trim() !== ask.chosen_model) {
      await ask.restart(ask.provider, model.trim())
    }
    setModel(null)
  }

  return (
    <aside className="ask-panel" aria-label="Ask">
      <header className="model-head">
        <strong>Ask</strong>
        <select
          aria-label="Provider"
          value={ask.provider}
          disabled={running || entries.length > 0}
          title={entries.length ? 'Press New to change the provider or model' : undefined}
          onChange={(e) => void ask.restart(e.target.value)}
        >
          {ask.providers.map((p) => (
            <option key={p}>{p}</option>
          ))}
        </select>
        {entries.length ? (
          <span className="ask-model" title={ask.model}>
            {ask.model}
          </span>
        ) : (
          <input
            className="ask-model-input"
            aria-label="Model"
            title="The provider's name for a model. Empty uses the default."
            spellCheck={false}
            autoComplete="off"
            list="ask-models"
            onFocus={() => void suggest()}
            value={model ?? ask.chosen_model}
            placeholder={ask.model}
            onChange={(e) => setModel(e.target.value)}
            onBlur={() => void chooseModel()}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault() // or the message gets the line break
                input.current?.focus()
              }
              if (e.key === 'Escape') setModel(null)
            }}
          />
        )}
        <datalist id="ask-models">
          {offered.provider === ask.provider && offered.models.map((m) => <option key={m} value={m} />)}
        </datalist>
        {ask.cost !== null && (
          <span className="ask-model" title="Cost of this conversation, as the provider reports it">
            ${ask.cost.toFixed(3)}
          </span>
        )}
        <button
          type="button"
          className="model-close"
          disabled={!entries.length}
          onClick={() => void ask.restart()}
        >
          New
        </button>
        <button type="button" aria-label="Close agent panel" onClick={onClose}>
          x
        </button>
      </header>
      <div
        className="ask-log"
        role="log"
        aria-label="Conversation"
        ref={log}
        onScroll={(e) => {
          const el = e.currentTarget
          atEnd.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40
        }}
      >
        {entries.length === 0 && (
          <p className="ask-hint">Ask for a sheet, a change or a model. Undo takes back a whole turn.</p>
        )}
        {entries.map((e, i) => (
          <EntryView key={i} entry={e} />
        ))}
        {running && <div className="ask-hint">working...</div>}
      </div>
      <div className="ask-input">
        <textarea
          ref={input}
          aria-label="Message"
          rows={3}
          value={text}
          placeholder="Enter sends, Shift+Enter adds a line"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              void send()
            }
          }}
        />
        {running ? (
          <button type="button" onClick={() => void ask.stop()}>
            Stop
          </button>
        ) : (
          <button
            type="button"
            className="primary"
            disabled={!text.trim()}
            onClick={() => void send()}
          >
            Send
          </button>
        )}
      </div>
      {offered.error && offered.provider === ask.provider && !entries.length && (
        <p className="ask-notice">Cannot suggest models: {offered.error}</p>
      )}
      <p className="ask-notice">{ask.notice}</p>
    </aside>
  )
}
