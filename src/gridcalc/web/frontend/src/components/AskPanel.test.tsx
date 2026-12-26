import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { App } from '../App'
import { installMockBridge } from '../bridge/mock'
import type { AskEntry, AskStatus } from '../bridge/types'

const entry = (kind: AskEntry['kind'], text: string, detail = ''): AskEntry => ({
  kind,
  text,
  failed: detail !== '',
  detail,
})

beforeEach(() => {
  window.pywebview = undefined
  installMockBridge()
})

const api = () => window.pywebview!.api

async function openAsk() {
  render(<App />)
  await waitFor(() => screen.getByText('Widget'))
  const user = userEvent.setup()
  await user.click(screen.getByRole('menuitem', { name: 'Data' }))
  await user.click(await screen.findByRole('menuitem', { name: 'Ask an Agent' }))
  return user
}

test('says where the text goes, sends on Enter with the selection, and shows the reply', async () => {
  const send = vi.spyOn(api(), 'ask_send')
  const user = await openAsk()
  await screen.findByText(/go to example\.com/)
  await user.type(screen.getByLabelText('Message'), 'one{Shift>}{Enter}{/Shift}two{Enter}')
  await screen.findByText(/You said: one\s+two/)
  expect(send).toHaveBeenCalledWith('one\ntwo', 'Sheet1!A1')
  expect(screen.getByLabelText('Message')).toHaveValue('')
})

test('a refused message stays in the box', async () => {
  api().ask_send = async () => ({ ok: false, error: 'OPENROUTER_API_KEY is not set' })
  const user = await openAsk()
  await user.type(screen.getByLabelText('Message'), 'hello{Enter}')
  await screen.findByText('OPENROUTER_API_KEY is not set')
  expect(screen.getByLabelText('Message')).toHaveValue('hello')
})

test('a running turn grows, can be stopped, and its last edit is fetched', async () => {
  let all: AskEntry[] = []
  let running = false
  api().ask_status = async (id, have): Promise<AskStatus> => {
    const start = id === 'c' ? Math.max(0, have - 1) : 0
    const rest = { provider: 'p', providers: ['p'], model: 'm', chosen_model: '', notice: '', cost: null }
    return { id: 'c', running, start, entries: all.slice(start).map((e) => ({ ...e })), ...rest }
  }
  api().ask_send = async (text) => {
    all = [entry('user', text), entry('text', 'Wor')]
    running = true
    return { ok: true }
  }
  const stop = vi.fn(async () => {
    all = [...all, entry('note', 'Stopped.')]
    running = false
    return { ok: true }
  })
  api().ask_stop = stop
  const status = vi.spyOn(api(), 'agent_status')
  const user = await openAsk()
  await user.type(screen.getByLabelText('Message'), 'go{Enter}')
  await screen.findByText('Wor')
  all = [all[0]!, entry('text', 'Working on it'), entry('tool', 'edit cells A1', 'bad range')]
  await screen.findByText('Working on it')
  expect(screen.queryByText('Wor')).not.toBeInTheDocument()
  await screen.findByText('bad range')
  await user.click(screen.getByRole('button', { name: 'Stop' }))
  await screen.findByText('Stopped.')
  await screen.findByRole('button', { name: 'Send' })
  // The poll after the end, though agent access is off.
  await waitFor(() => expect(status).toHaveBeenCalled())
  const n = status.mock.calls.length
  await new Promise((r) => setTimeout(r, 700))
  expect(status.mock.calls.length).toBeLessThanOrEqual(n + 1)
})

test('the edits of a turn that ends before the first poll are fetched', async () => {
  const status = vi.spyOn(api(), 'agent_status')
  const user = await openAsk()
  await user.type(screen.getByLabelText('Message'), 'hi{Enter}')
  await screen.findByText('You said: hi')
  await waitFor(() => expect(status).toHaveBeenCalled())
})

test('New empties the conversation, and closing the panel keeps it', async () => {
  const user = await openAsk()
  await user.type(screen.getByLabelText('Message'), 'hi{Enter}')
  await screen.findByText('You said: hi')
  await user.click(screen.getByRole('button', { name: 'Close agent panel' }))
  expect(screen.queryByText('You said: hi')).not.toBeInTheDocument()
  await user.click(screen.getByRole('menuitem', { name: 'Data' }))
  await user.click(await screen.findByRole('menuitem', { name: 'Ask an Agent' }))
  await screen.findByText('You said: hi')
  await user.click(screen.getByRole('button', { name: 'New' }))
  await waitFor(() => expect(screen.queryByText('You said: hi')).not.toBeInTheDocument())
})

test('another provider can be chosen only while the conversation is empty', async () => {
  const restart = vi.spyOn(api(), 'ask_new')
  const user = await openAsk()
  const provider = await screen.findByLabelText('Provider')
  await waitFor(() => expect(provider).toHaveValue('openrouter'))
  await user.selectOptions(provider, 'anthropic')
  expect(restart).toHaveBeenCalledWith('anthropic', undefined)
  await waitFor(() => expect(provider).toHaveValue('anthropic'))
  await user.type(screen.getByLabelText('Message'), 'hi{Enter}')
  await screen.findByText('You said: hi')
  expect(provider).toBeDisabled()
  await user.click(screen.getByRole('button', { name: 'New' }))
  await waitFor(() => expect(provider).toBeEnabled())
  expect(provider).toHaveValue('anthropic')
})

test('the model can be changed, and each provider keeps its own', async () => {
  const restart = vi.spyOn(api(), 'ask_new')
  const user = await openAsk()
  const provider = await screen.findByLabelText('Provider')
  const model = await screen.findByLabelText('Model')
  await waitFor(() => expect(model).toHaveAttribute('placeholder', 'mock-model'))
  await user.type(model, 'big{Enter}')
  await waitFor(() => expect(restart).toHaveBeenCalledWith('openrouter', 'big'))
  expect(screen.getByLabelText('Message')).toHaveFocus()
  expect(screen.getByLabelText('Message')).toHaveValue('')
  await user.selectOptions(provider, 'openai')
  await waitFor(() => expect(model).toHaveValue(''))
  await user.selectOptions(provider, 'openrouter')
  await waitFor(() => expect(model).toHaveValue('big'))
  const n = restart.mock.calls.length
  await user.type(model, 'ger{Escape}')
  expect(model).toHaveValue('big')
  await user.click(screen.getByLabelText('Message'))
  expect(restart.mock.calls.length).toBe(n)
  await user.clear(model)
  await user.tab()
  await waitFor(() => expect(restart).toHaveBeenLastCalledWith('openrouter', ''))
})

test("suggests the provider's models once the model field is entered", async () => {
  const fetch = vi.spyOn(api(), 'ask_models')
  const user = await openAsk()
  const model = await screen.findByLabelText('Model')
  const provider = screen.getByLabelText('Provider')
  await waitFor(() => expect(provider).toHaveValue('openrouter'))
  expect(fetch).not.toHaveBeenCalled()
  const offered = () => [...(model as HTMLInputElement).list!.options].map((o) => o.value)
  await user.click(model)
  await waitFor(() => expect(offered()).toEqual(['openrouter-large', 'openrouter-small']))
  fetch.mockResolvedValue({ ok: false, models: [], error: 'OPENAI_API_KEY is not set' })
  await user.selectOptions(provider, 'openai')
  await waitFor(() => expect(offered()).toEqual([]))
  await user.click(model)
  await screen.findByText(/Cannot suggest models: OPENAI_API_KEY is not set/)
})
