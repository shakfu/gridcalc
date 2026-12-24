import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { AgentModelDialog } from './AgentModelDialog'

const question = { id: 7, sheet: 'Plan', backend: 'builtin', text: 'prob.solve()' }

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
