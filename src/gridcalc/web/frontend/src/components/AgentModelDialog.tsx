import * as Dialog from '@radix-ui/react-dialog'
import type { AgentQuestion } from '../bridge/types'
import { CodeEditor, languageOf } from './CodeEditor'

// Asked before the first run of each model text, and before what an agent of the
// user's own wants to do outside gridcalc. The whole text is shown.
export function AgentModelDialog({
  question,
  onAnswer,
}: {
  question: AgentQuestion | null
  onAnswer: (id: number, allow: boolean) => void
}) {
  if (!question) return null
  const { id, title, note, backend, text } = question
  return (
    <Dialog.Root open onOpenChange={(open) => !open && onAnswer(id, false)}>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-content wide">
          <Dialog.Title className="dialog-title">{title}</Dialog.Title>
          <Dialog.Description className="trust-lede">
            {note}
          </Dialog.Description>
          <div className="trust-code">
            <CodeEditor
              value={text}
              onChange={() => {}}
              readOnly
              language={backend ? languageOf(backend) : 'plain'}
              ariaLabel={backend ? 'Model' : 'Request'}
            />
          </div>
          <div className="dialog-actions">
            <button className="btn" onClick={() => onAnswer(id, false)}>
              {backend ? 'Do not run' : 'Refuse'}
            </button>
            <button className="btn-primary" onClick={() => onAnswer(id, true)}>
              {backend ? 'Run model' : 'Allow once'}
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
