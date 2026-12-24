import * as Dialog from '@radix-ui/react-dialog'
import type { AgentQuestion } from '../bridge/types'
import { CodeEditor, languageOf } from './CodeEditor'

// Asked before the first run of each model text an agent wants to run. A model
// is code, so the whole text is shown.
export function AgentModelDialog({
  question,
  onAnswer,
}: {
  question: AgentQuestion | null
  onAnswer: (id: number, allow: boolean) => void
}) {
  if (!question) return null
  const { id, sheet, backend, text } = question
  return (
    <Dialog.Root open onOpenChange={(open) => !open && onAnswer(id, false)}>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content wide">
          <Dialog.Title className="dialog-title">Let the agent run this model?</Dialog.Title>
          <Dialog.Description className="trust-lede">
            The model on {sheet} ({backend}) is code. It runs in a separate, limited process. Check
            that its constraints match your problem: a missing one still gives a result.
          </Dialog.Description>
          <div className="trust-code">
            <CodeEditor
              value={text}
              onChange={() => {}}
              readOnly
              language={languageOf(backend)}
              ariaLabel="Model"
            />
          </div>
          <div className="dialog-actions">
            <button className="btn" onClick={() => onAnswer(id, false)}>
              Do not run
            </button>
            <button className="btn-primary" onClick={() => onAnswer(id, true)}>
              Run model
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
