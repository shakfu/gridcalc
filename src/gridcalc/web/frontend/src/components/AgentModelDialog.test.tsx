import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AgentModelDialog } from './AgentModelDialog'

const question = {
  id: 7,
  title: 'Let the agent run this model?',
  note: 'It is code.',
  sheet: 'Plan',
  backend: 'builtin',
  text: 'prob.solve()',
}

test('shows the model text and answers with the button pressed', async () => {
  const onAnswer = vi.fn()
  render(<AgentModelDialog question={question} onAnswer={onAnswer} />)
  expect(screen.getByLabelText('Model')).toHaveTextContent('prob.solve()')
  const user = userEvent.setup()
  await user.click(screen.getByRole('button', { name: 'Run model' }))
  expect(onAnswer).toHaveBeenLastCalledWith(7, true)
  await user.click(screen.getByRole('button', { name: 'Do not run' }))
  expect(onAnswer).toHaveBeenLastCalledWith(7, false)
})

test('dismissing the question refuses the run', async () => {
  const onAnswer = vi.fn()
  render(<AgentModelDialog question={question} onAnswer={onAnswer} />)
  await userEvent.setup().keyboard('{Escape}')
  expect(onAnswer).toHaveBeenCalledWith(7, false)
})

test('a request of another kind is shown as it is worded', async () => {
  const onAnswer = vi.fn()
  const request = { id: 8, title: 'Let the agent do this?', note: 'Its own tool.', text: 'rm -r x' }
  render(<AgentModelDialog question={request} onAnswer={onAnswer} />)
  expect(screen.getByRole('dialog', { name: 'Let the agent do this?' })).toHaveTextContent(
    'Its own tool.',
  )
  expect(screen.getByLabelText('Request')).toHaveTextContent('rm -r x')
  await userEvent.setup().click(screen.getByRole('button', { name: 'Allow once' }))
  expect(onAnswer).toHaveBeenLastCalledWith(8, true)
})
