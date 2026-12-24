import { act, renderHook, waitFor } from '@testing-library/react'
import { useAgent } from './useAgent'
import { installMockBridge } from '../bridge/mock'
import type { AgentStatus } from '../bridge/types'

const status = (over: Partial<AgentStatus>): AgentStatus => ({
  access: 'edit',
  edits: 0,
  message: '',
  sheet: 'Sheet1',
  cells: [],
  question: null,
  ...over,
})

let calls: ReturnType<typeof vi.fn>

beforeEach(() => {
  window.pywebview = undefined
  installMockBridge()
  calls = vi.fn(async () => status({}))
  window.pywebview!.api.agent_status = calls as never
})

function setup() {
  const onEdit = vi.fn(async () => {})
  const fail = vi.fn()
  const hook = renderHook(({ loads }) => useAgent({ loads, onEdit, fail }), {
    initialProps: { loads: 0 },
  })
  return { ...hook, onEdit, fail }
}

test('does not poll while access is off', async () => {
  setup()
  await new Promise((r) => setTimeout(r, 700))
  expect(calls).not.toHaveBeenCalled()
})

test('reports each agent edit once, and shows the cells it changed', async () => {
  const { result, onEdit } = setup()
  calls.mockResolvedValue(status({ edits: 1, message: 'Agent: 1 cell on Sheet1', cells: ['B2'] }))
  await act(() => result.current.setAccess('edit'))
  await waitFor(() => expect(result.current.cells).toEqual(['B2']), { timeout: 2000 })
  await waitFor(() => expect(calls.mock.calls.length).toBeGreaterThan(2), { timeout: 3000 })
  expect(onEdit).toHaveBeenCalledTimes(1)
  expect(onEdit).toHaveBeenCalledWith('Agent: 1 cell on Sheet1')
})

test('opening another workbook turns access off and stops polling', async () => {
  const { result, rerender } = setup()
  await act(() => result.current.setAccess('read'))
  expect(result.current.access).toBe('read')
  rerender({ loads: 1 })
  expect(result.current.access).toBe('off')
  const n = calls.mock.calls.length
  await new Promise((r) => setTimeout(r, 700))
  expect(calls.mock.calls.length).toBe(n)
})

test('a refused change leaves access as it was', async () => {
  const { result, fail } = setup()
  window.pywebview!.api.set_agent_access = async () => ({ ok: false, error: 'in use' })
  await act(() => result.current.setAccess('edit'))
  expect(result.current.access).toBe('off')
  expect(fail).toHaveBeenCalledWith('in use')
})
