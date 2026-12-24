import * as Select from '@radix-ui/react-select'
import type { AgentAccess } from '../bridge/types'
import type { Agent } from '../hooks/useAgent'
import type { Workbook } from '../hooks/useWorkbook'

// The active-sheet dropdown. A single-sheet workbook has nothing to pick, so it
// renders as a static label rather than a control.
function SheetSelect({ wb }: { wb: Workbook }) {
  const sheets = wb.sheets
  if (!sheets) return null
  if (sheets.names.length < 2) {
    return <span className="sheet-label">{sheets.names[sheets.active]}</span>
  }
  return (
    <Select.Root
      value={String(sheets.active)}
      onValueChange={(v) => void wb.actions.setSheet(Number(v))}
    >
      <Select.Trigger className="select-trigger" aria-label="Active sheet">
        <Select.Value />
        <Select.Icon className="select-icon">▾</Select.Icon>
      </Select.Trigger>
      <Select.Portal>
        <Select.Content className="select-content" position="popper" sideOffset={4}>
          <Select.Viewport>
            {sheets.names.map((name, i) => (
              <Select.Item key={i} value={String(i)} className="select-item">
                <Select.ItemText>{name}</Select.ItemText>
              </Select.Item>
            ))}
          </Select.Viewport>
        </Select.Content>
      </Select.Portal>
    </Select.Root>
  )
}

const ACCESS: { value: AgentAccess; label: string }[] = [
  { value: 'off', label: 'Off' },
  { value: 'read', label: 'Read' },
  { value: 'edit', label: 'Edit' },
]

// What an agent connected through `gridcalc-mcp --app` may do to this workbook.
function AgentSelect({ agent, disabled }: { agent: Agent; disabled: boolean }) {
  return (
    <Select.Root
      value={agent.access}
      onValueChange={(v) => void agent.setAccess(v as AgentAccess)}
      disabled={disabled}
    >
      <Select.Trigger
        className={'select-trigger' + (agent.access === 'off' ? '' : ' agent-on')}
        aria-label="Agent access"
        title="What an AI agent may do to this workbook. It cannot save."
      >
        <Select.Value />
        <Select.Icon className="select-icon">▾</Select.Icon>
      </Select.Trigger>
      <Select.Portal>
        <Select.Content className="select-content" position="popper" sideOffset={4}>
          <Select.Viewport>
            {ACCESS.map(({ value, label }) => (
              <Select.Item key={value} value={value} className="select-item">
                <Select.ItemText>{label}</Select.ItemText>
              </Select.Item>
            ))}
          </Select.Viewport>
        </Select.Content>
      </Select.Portal>
    </Select.Root>
  )
}

export function Toolbar({
  wb,
  agent,
  onFormat,
}: {
  wb: Workbook
  agent: Agent
  onFormat: (spec: string) => void
}) {
  const disabled = !wb.ready
  return (
    <div className="toolbar">
      <button className="tool-btn" onClick={() => void wb.actions.open()} disabled={disabled}>
        Open
      </button>
      <button className="tool-btn" onClick={() => void wb.actions.save()} disabled={disabled}>
        Save
      </button>
      <span className="tool-sep" />
      <button
        className="tool-btn"
        onClick={() => void wb.actions.undo()}
        disabled={disabled}
        title="Undo (⌘Z)"
      >
        Undo
      </button>
      <button
        className="tool-btn"
        onClick={() => void wb.actions.redo()}
        disabled={disabled}
        title="Redo (⇧⌘Z)"
      >
        Redo
      </button>
      <span className="tool-sep" />
      <button
        className="tool-btn fmt-b"
        onClick={() => onFormat('b')}
        disabled={disabled}
        title="Bold (⌘B)"
      >
        B
      </button>
      <button
        className="tool-btn fmt-i"
        onClick={() => onFormat('i')}
        disabled={disabled}
        title="Italic (⌘I)"
      >
        I
      </button>
      <button
        className="tool-btn fmt-u"
        onClick={() => onFormat('u')}
        disabled={disabled}
        title="Underline (⌘U)"
      >
        U
      </button>
      <span className="tool-sep" />
      <span className="tool-label">Sheet</span>
      <SheetSelect wb={wb} />
      <span className="tool-sep" />
      <span className="tool-label">Agent access</span>
      <AgentSelect agent={agent} disabled={disabled} />

      <span className="tool-spacer" />
      {/* The unsaved marker matches the window title's trailing `*`. */}
      <span className="tool-file">
        {wb.dims?.filename || '(demo)'}
        {wb.dirty ? ' *' : ''}
      </span>
    </div>
  )
}
