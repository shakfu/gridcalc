import { useCallback, useEffect, useRef, useState } from 'react'
import { bridge } from '../bridge/api'
import type { AgentAccess, AgentStatus } from '../bridge/types'

const POLL_MS = 500
const OFF: AgentStatus = { access: 'off', edits: 0, message: '', sheet: '', cells: [], question: null }

// Agent access to the open workbook. Polled only while it is on: Python cannot
// call the page without going through the window's own thread.
export function useAgent({
  loads,
  asking = false,
  turns = 0,
  onEdit,
  fail,
}: {
  // Opening a workbook turns access off on the Python side.
  loads: number
  // The agent panel's agent is working. It edits whatever the access level.
  asking?: boolean
  // Turns the panel has started, as `asking` can miss a short one.
  turns?: number
  onEdit: (message: string) => Promise<void>
  fail: (message: string) => void
}) {
  const [status, setStatus] = useState<AgentStatus>(OFF)
  const seen = useRef(0)
  const onEditRef = useRef(onEdit)
  onEditRef.current = onEdit

  useEffect(() => {
    seen.current = 0
    setStatus(OFF)
  }, [loads])

  const on = status.access !== 'off' || asking
  const wasAsking = useRef(false)
  const seenTurns = useRef(turns)
  useEffect(() => {
    // One more poll after a turn ends, for its last edit.
    const last = !on && (wasAsking.current || turns !== seenTurns.current)
    wasAsking.current = asking
    seenTurns.current = turns
    if (!on && !last) return
    let alive = true
    let timer: ReturnType<typeof setTimeout>
    let failed = false
    const poll = async () => {
      try {
        const s = await bridge.agent_status()
        if (!alive) return
        failed = false
        if (s.edits !== seen.current) {
          seen.current = s.edits
          await onEditRef.current(s.message)
          if (!alive) return
        }
        setStatus(s)
      } catch {
        if (alive && !failed) fail('could not read the agent status')
        failed = true
      }
      if (alive && on) timer = setTimeout(() => void poll(), POLL_MS)
    }
    timer = setTimeout(() => void poll(), last ? 0 : POLL_MS)
    return () => {
      alive = false
      clearTimeout(timer)
    }
  }, [on, asking, turns, loads, fail])

  const setAccess = useCallback(
    async (access: AgentAccess) => {
      const r = await bridge.set_agent_access(access)
      if (!r.ok) {
        fail(r.error ?? 'could not change agent access')
        return
      }
      setStatus((s) => (access === 'off' ? OFF : { ...s, access }))
    },
    [fail],
  )

  const answer = useCallback(async (id: number, allow: boolean) => {
    setStatus((s) => ({ ...s, question: null }))
    await bridge.answer_agent(id, allow)
  }, [])

  return { ...status, setAccess, answer }
}

export type Agent = ReturnType<typeof useAgent>
