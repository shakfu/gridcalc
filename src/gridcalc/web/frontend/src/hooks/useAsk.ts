import { useCallback, useEffect, useRef, useState } from 'react'
import { bridge } from '../bridge/api'
import type { AskStatus } from '../bridge/types'

const POLL_MS = 250
const EMPTY: AskStatus = {
  id: '',
  running: false,
  provider: '',
  providers: [],
  model: '',
  chosen_model: '',
  notice: '',
  cost: null,
  start: 0,
  entries: [],
}

// The conversation with the built-in agent. It lives in Python; this holds a
// copy, refreshed by polling while a turn runs, so closing the panel loses nothing.
export function useAsk({
  open,
  loads,
  fail,
}: {
  open: boolean
  // Opening a workbook ends the conversation on the Python side.
  loads: number
  fail: (message: string) => void
}) {
  const [ask, setAsk] = useState<AskStatus>(EMPTY)
  // Turns started, counted once their first status is in: a short one may have ended by then.
  const [sent, setSent] = useState(0)
  const held = useRef(EMPTY)

  const refresh = useCallback(async () => {
    const { id, entries } = held.current
    const s = await bridge.ask_status(id, entries.length)
    // A reply to an older request than the copy held would leave a gap.
    if (s.start > held.current.entries.length) return
    held.current = { ...s, entries: [...held.current.entries.slice(0, s.start), ...s.entries] }
    setAsk(held.current)
  }, [])

  useEffect(() => {
    held.current = EMPTY
    setAsk(EMPTY)
  }, [loads])

  const { running } = ask
  useEffect(() => {
    if (!open && !running) return
    let alive = true
    let timer: ReturnType<typeof setTimeout>
    let failed = false
    const poll = async () => {
      try {
        await refresh()
        failed = false
      } catch {
        if (alive && !failed) fail('could not read the conversation')
        failed = true
      }
      if (alive && running) timer = setTimeout(() => void poll(), POLL_MS)
    }
    void poll()
    return () => {
      alive = false
      clearTimeout(timer)
    }
  }, [open, running, loads, refresh, fail])

  // Resolves to whether the message was taken.
  const send = useCallback(
    async (text: string, selected: string) => {
      const r = await bridge.ask_send(text, selected)
      if (!r.ok) {
        fail(r.error ?? 'could not send the message')
        return false
      }
      try {
        await refresh()
      } finally {
        setSent((n) => n + 1)
      }
      return true
    },
    [refresh, fail],
  )

  const stop = useCallback(async () => {
    await bridge.ask_stop()
  }, [])

  const restart = useCallback(
    async (provider?: string, model?: string) => {
      const r = await bridge.ask_new(provider, model)
      if (!r.ok) return fail(r.error ?? 'could not start a conversation')
      held.current = EMPTY
      await refresh()
    },
    [refresh, fail],
  )

  return { ...ask, sent, send, stop, restart }
}

export type AskState = ReturnType<typeof useAsk>
