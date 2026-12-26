import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { MenuBar, type EditCommands, type StructureCommands } from './components/MenuBar'
import { Toolbar } from './components/Toolbar'
import { StatusBar } from './components/StatusBar'
import { AboutDialog } from './components/AboutDialog'
import { OptimizeDialog } from './components/OptimizeDialog'
import { GoalDialog } from './components/GoalDialog'
import { SweepDialog } from './components/SweepDialog'
import { ChartDialog } from './components/ChartDialog'
import { SheetDialog, type SheetMode } from './components/SheetDialog'
import { TrustDialog } from './components/TrustDialog'
import { AgentModelDialog } from './components/AgentModelDialog'
import { ConfirmDialog, type ConfirmRequest } from './components/ConfirmDialog'
import { FindBar } from './components/FindBar'
import { CommandPalette } from './components/CommandPalette'
import { ModelPanel } from './components/ModelPanel'
import { AskPanel } from './components/AskPanel'
import { DataItemsDialog } from './components/DataItemsDialog'
import { buildRegistry } from './lib/registry'
import { Grid, type GridHandle } from './components/Grid'
import { useAgent } from './hooks/useAgent'
import { useAsk } from './hooks/useAsk'
import { useWorkbook } from './hooks/useWorkbook'
import type { CellAnnotation, Selection, SheetView } from './lib/grid'
import type { ModelBox, SharedCommand } from './bridge/types'
import { bridge } from './bridge/api'

// Whether an event landed in something the user is typing into. `contentEditable`
// counts: a rich-text host is still a field, even though it is not an <input>.
function isTextField(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

// The application shell: Radix menubar + toolbar wired to the workbook bridge, a
// virtualized grid, a status bar, and the feature dialogs (optimize / goal seek
// / sweep / chart) the Data menu opens over the current selection.
//
// The grid owns its cursor and selection (both change on every mouse move, so
// lifting them would re-render the whole shell); it exposes an imperative
// handle instead, and everything that acts on the grid -- menu items, the
// keyboard -- goes through that one command set.
export function App() {
  // Solver output painted on the sheet. Cleared on every mutation, since an
  // annotation describes one particular solution.
  const [annotations, setAnnotations] = useState<Record<string, CellAnnotation>>({})
  // Nothing is written when there is nothing painted, so a clear on an
  // unannotated sheet is not a re-render.
  const clearAnnotations = useCallback(() => {
    setAnnotations((a) => (Object.keys(a).length ? {} : a))
  }, [])
  // The pending confirmation, with the resolver of the promise `confirm` returned.
  const [asking, setAsking] = useState<(ConfirmRequest & { answer: (yes: boolean) => void }) | null>(
    null,
  )
  const confirm = useCallback(
    (q: ConfirmRequest) => new Promise<boolean>((answer) => setAsking({ ...q, answer })),
    [],
  )
  const wb = useWorkbook({ confirm, onMutate: clearAnnotations })
  const [askOpen, setAskOpen] = useState(false)
  const ask = useAsk({ open: askOpen, loads: wb.loads, fail: wb.fail })
  const agent = useAgent({
    loads: wb.loads,
    asking: ask.running,
    turns: ask.sent,
    onEdit: wb.changedOutside,
    fail: wb.fail,
  })
  const onConflict = useCallback(
    (ref: string, now: string) =>
      confirm({
        title: `Replace the agent's change to ${ref}?`,
        message: `${ref} changed while you were typing. It now holds: ${now || '(empty)'}`,
        action: 'Replace',
      }),
    [confirm],
  )
  const grid = useRef<GridHandle>(null)
  const [selection, setSelection] = useState<Selection | null>(null)
  const [aboutOpen, setAboutOpen] = useState(false)
  const [optOpen, setOptOpen] = useState(false)
  const [goalOpen, setGoalOpen] = useState(false)
  const [sweepOpen, setSweepOpen] = useState(false)
  const [chartOpen, setChartOpen] = useState(false)
  const [sheetOpen, setSheetOpen] = useState(false)
  const [sheetMode, setSheetMode] = useState<SheetMode>('add')
  const [findOpen, setFindOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [modelOpen, setModelOpen] = useState(false)
  const [itemsOpen, setItemsOpen] = useState(false)
  // A range to select once the sheet it is on has mounted (a data item on
  // another sheet). The grid remounts per sheet, so it cannot be done at once.
  const pendingGoto = useRef<{ sheet: string; ref: string } | null>(null)
  const [showModel, setShowModel] = useState(false)
  const [modelBoxes, setModelBoxes] = useState<ModelBox[]>([])
  // The shared command registry, fetched once. The palette is built from it,
  // so a command added on the Python side needs no change here.
  const [sharedCommands, setSharedCommands] = useState<SharedCommand[]>([])

  // Where each sheet was last left. A ref rather than state: it is written on
  // the way out of a sheet and read on the way in, so re-rendering the shell
  // for it would be pure waste. Keyed by sheet *name*, so the entry follows a
  // sheet across a reorder and survives a rename (which does not remount the
  // grid, the tab index being unchanged); the filename keeps a newly-opened
  // workbook from inheriting the previous one's positions. The two halves
  // are joined on NUL, which neither a path nor a sheet name can contain, so
  // no pair of them can collide on one key.
  const sheetViews = useRef(new Map<string, SheetView>())
  // A load replaces the workbook, so every remembered position describes a
  // sheet that is gone. The filename in the key was meant to prevent the
  // inheritance, but it does not separate two different workbooks opened from
  // the same path -- the entries have to be dropped on the load itself.
  useEffect(() => {
    sheetViews.current.clear()
  }, [wb.loads])
  const sheetName = wb.sheets ? (wb.sheets.names[wb.sheets.active] ?? '') : ''
  // Outlines go under any solver marks. The status names its sheet, since it can
  // be a poll older than a tab switch.
  const marks = useMemo(() => {
    if (!agent.cells.length || agent.sheet !== sheetName) return annotations
    const mine = agent.cells.map((a1) => [a1, { role: 'agent', title: 'Changed by the agent' }])
    return { ...(Object.fromEntries(mine) as Record<string, CellAnnotation>), ...annotations }
  }, [agent.cells, agent.sheet, sheetName, annotations])
  const viewKey = wb.dims ? `${wb.dims.filename}\u0000${sheetName}` : ''

  // Leaving the sheet invalidates the last solve too. Annotations are addressed
  // in A1 but painted by position, and an A1 reference names a different cell
  // on a different sheet
  // -- so carrying them across a tab switch does not merely show a stale
  // result, it shows it against the wrong cells. Driven by the same key the
  // view state is stashed under, so opening another workbook clears them too.
  useEffect(() => {
    clearAnnotations()
  }, [viewKey, clearAnnotations])

  // The overlay follows every change that can move or rename a data item: an
  // edit, an undo, a sheet switch, a load.
  const modelRevision = `${viewKey}\u0000${wb.revision}\u0000${wb.mutations}`
  useEffect(() => {
    if (!showModel || !wb.ready) {
      setModelBoxes((b) => (b.length ? [] : b))
      return
    }
    let alive = true
    bridge
      .model_overlay()
      .then((r) => alive && setModelBoxes(r.items))
      .catch(() => alive && wb.fail('could not read the data items'))
    return () => {
      alive = false
    }
  }, [showModel, modelRevision, wb.ready, wb.fail])

  const gotoItem = useCallback(
    (sheet: string, ref: string) => {
      const idx = wb.sheets?.names.indexOf(sheet) ?? -1
      if (idx < 0) return
      if (idx === wb.sheets?.active) {
        grid.current?.goto(ref)
        return
      }
      pendingGoto.current = { sheet, ref }
      void wb.actions.setSheet(idx)
    },
    [wb.sheets, wb.actions],
  )
  useEffect(() => {
    const p = pendingGoto.current
    if (!p || p.sheet !== sheetName) return
    pendingGoto.current = null
    // After the new sheet's grid has mounted and restored its own view.
    const t = setTimeout(() => grid.current?.goto(p.ref), 0)
    return () => clearTimeout(t)
  }, [sheetName])

  const formatSel = useCallback(
    (spec: string) => {
      if (selection) void wb.actions.format(selection, spec)
    },
    [selection, wb.actions],
  )

  // The menu drives the grid's own commands, so a menu item and its keyboard
  // shortcut cannot drift apart. Focus returns to the grid afterwards -- a menu
  // click otherwise leaves the keyboard pointing at the menubar.
  const commands = useMemo<EditCommands>(() => {
    const run = (fn: (g: GridHandle) => void) => () => {
      const g = grid.current
      if (!g) return
      fn(g)
      g.focus()
    }
    return {
      cut: run((g) => g.cut()),
      copy: run((g) => g.copy()),
      paste: run((g) => g.paste()),
      clear: run((g) => g.clear()),
      fillDown: run((g) => g.fillDown()),
      fillRight: run((g) => g.fillRight()),
    }
  }, [])

  // Insert/delete row and column, scoped to the selection: the engine works one
  // line at a time, so a multi-row selection becomes that many inserts, or one
  // batched delete of the span.
  const structure = useMemo<StructureCommands | null>(() => {
    if (!selection) return null
    const { r0, r1, c0, c1 } = selection
    return {
      rows: r1 - r0 + 1,
      cols: c1 - c0 + 1,
      // Straight to the shared registry, so the menu, the palette and the
      // TUI's `:ir`/`:dr` are one implementation.
      insertRows: () => void wb.actions.runCommand('insrow', [], selection),
      insertCols: () => void wb.actions.runCommand('inscol', [], selection),
      deleteRows: () => void wb.actions.runCommand('delrow', [], selection),
      deleteCols: () => void wb.actions.runCommand('delcol', [], selection),
    }
  }, [selection, wb.actions])

  const openSheetDialog = useCallback((mode: SheetMode) => {
    setSheetMode(mode)
    setSheetOpen(true)
  }, [])

  // Rebuilt whenever anything a command closes over changes -- the selection
  // it acts on, the sheet list it names, the enabled predicates. Cheap: it is
  // a list of closures, built only when the palette is about to read it.
  const registry = useMemo(
    () =>
      buildRegistry({
        actions: wb.actions,
        commands,
        structure,
        sheets: wb.sheets,
        selection,
        shared: sharedCommands,
        runShared: (name, args) => void wb.actions.runCommand(name, args, selection),
        goto: (ref) => grid.current?.goto(ref),
        openFind: () => setFindOpen(true),
        openOptimize: () => setOptOpen(true),
        openGoal: () => setGoalOpen(true),
        openSweep: () => setSweepOpen(true),
        openChart: () => setChartOpen(true),
        openAbout: () => setAboutOpen(true),
        openModel: () => setModelOpen(true),
        openItems: () => setItemsOpen(true),
        openAsk: () => setAskOpen(true),
        toggleShowModel: () => setShowModel((v) => !v),
        addSheet: () => openSheetDialog('add'),
        renameSheet: () => openSheetDialog('rename'),
        onFormat: formatSel,
        onDefaultFormat: (fmt) => void wb.actions.setDefaultFormat(fmt),
        touched: wb.touched,
        notify: wb.notify,
        fail: wb.fail,
      }),
    [wb, commands, structure, selection, sharedCommands, formatSel, openSheetDialog],
  )

  const { fail, ready } = wb
  useEffect(() => {
    if (!ready) return
    let alive = true
    bridge
      .list_commands()
      .then((r) => alive && setSharedCommands(r.commands))
      .catch(() => {
        // A palette missing its shared half is worth saying so: the menus still
        // work, but half the commands would silently not be there.
        if (alive) fail('could not load the command registry')
      })
    return () => {
      alive = false
    }
  }, [ready, fail])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey)) return
      const k = e.key.toLowerCase()
      // Open and save are app-level commands that no text field lays claim to,
      // so they work wherever focus is. Undo/redo and the format toggles are
      // different: an <input> handles Ctrl+Z itself, and Ctrl+B inside a dialog
      // means nothing to the sheet behind it. Without this guard, fixing a typo
      // while typing a cell ref in Goal Seek undid the *workbook*. The grid's
      // own editors stop propagation themselves; a dialog cannot, because this
      // listener is on the window.
      if (k === 'o') {
        e.preventDefault()
        void wb.actions.open()
        return
      }
      // Find is deliberately above the text-field guard: Ctrl+F while the find
      // input already has focus should re-focus and select it, not fall
      // through to the browser's own find.
      if (k === 'f') {
        e.preventDefault()
        setFindOpen(true)
        return
      }
      if (k === 'k') {
        e.preventDefault()
        setPaletteOpen(true)
        return
      }
      if (k === 's') {
        e.preventDefault()
        void wb.actions.save()
        return
      }
      if (isTextField(e.target)) return
      if (k === 'z') {
        e.preventDefault()
        void (e.shiftKey ? wb.actions.redo() : wb.actions.undo())
      } else if (k === 'y') {
        e.preventDefault()
        void wb.actions.redo()
      } else if (k === 'b' || k === 'i' || k === 'u') {
        e.preventDefault()
        formatSel(k)
      }
    }
    // Anything that escapes a local handler still reaches the user. Without
    // this a rejected bridge call in a dialog is a silent no-op.
    const onRejection = (e: PromiseRejectionEvent) => {
      const r: unknown = e.reason
      fail(r instanceof Error ? r.message : String(r))
    }
    window.addEventListener('keydown', onKey)
    window.addEventListener('unhandledrejection', onRejection)
    return () => {
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('unhandledrejection', onRejection)
    }
  }, [wb.actions, formatSel, fail])

  return (
    <div className="app">
      <MenuBar
        actions={wb.actions}
        commands={commands}
        structure={structure}
        sheets={wb.sheets}
        onAbout={() => setAboutOpen(true)}
        onOptimize={() => setOptOpen(true)}
        onGoal={() => setGoalOpen(true)}
        onSweep={() => setSweepOpen(true)}
        onChart={() => setChartOpen(true)}
        onFormat={formatSel}
        onDefaultFormat={(fmt) => void wb.actions.setDefaultFormat(fmt)}
        onAddSheet={() => openSheetDialog('add')}
        onRenameSheet={() => openSheetDialog('rename')}
        onFind={() => setFindOpen(true)}
        onModel={() => setModelOpen(true)}
        onItems={() => setItemsOpen(true)}
        onAsk={() => setAskOpen(true)}
        onShowModel={() => setShowModel((v) => !v)}
        showModel={showModel}
      />
      <Toolbar wb={wb} agent={agent} onFormat={formatSel} />
      <FindBar
        open={findOpen}
        onClose={() => {
          setFindOpen(false)
          grid.current?.focus()
        }}
        onGoto={(ref) => grid.current?.goto(ref, false)}
        onError={wb.fail}
        revision={wb.mutations}
      />
      <main className="stage">
        {wb.ready && wb.dims && wb.sheets ? (
          <Grid
            ref={grid}
            key={`${wb.dims.filename}:${wb.loads}:${wb.sheets.active}`}
            ncol={wb.dims.ncol}
            nrow={wb.dims.nrow}
            usedRows={wb.dims.used_rows}
            usedCols={wb.dims.used_cols}
            revision={wb.revision}
            onSelectionChange={setSelection}
            annotations={marks}
            modelBoxes={modelBoxes}
            onError={wb.fail}
            onConflict={agent.access === 'edit' || ask.running ? onConflict : undefined}
            onMutate={wb.markDirty}
            initialView={sheetViews.current.get(viewKey) ?? null}
            onViewChange={(v) => sheetViews.current.set(viewKey, v)}
          />
        ) : (
          <p className="note">connecting to engine...</p>
        )}
        {modelOpen && wb.ready && (
          <ModelPanel
            revision={modelRevision}
            showModel={showModel}
            onShowModel={setShowModel}
            onClose={() => {
              setModelOpen(false)
              grid.current?.focus()
            }}
            onMutated={wb.touched}
            onEdited={wb.markDirty}
            notify={wb.notify}
            fail={wb.fail}
          />
        )}
        {askOpen && wb.ready && (
          <AskPanel
            ask={ask}
            selected={selection ? `${sheetName}!${selection.ref}` : ''}
            onClose={() => {
              setAskOpen(false)
              grid.current?.focus()
            }}
          />
        )}
      </main>
      <StatusBar
        selection={selection}
        status={wb.status}
        statusKind={wb.statusKind}
        dirty={wb.dirty}
        revision={wb.mutations}
      />
      <AboutDialog open={aboutOpen} onOpenChange={setAboutOpen} />
      <OptimizeDialog
        open={optOpen}
        onOpenChange={setOptOpen}
        selection={selection}
        onAnnotations={setAnnotations}
        onMutated={wb.touched}
      />
      <GoalDialog
        open={goalOpen}
        onOpenChange={setGoalOpen}
        activeRef={selection?.active}
        onMutated={wb.touched}
      />
      <SweepDialog open={sweepOpen} onOpenChange={setSweepOpen} />
      <ChartDialog open={chartOpen} onOpenChange={setChartOpen} rangeRef={selection?.ref} />
      <DataItemsDialog
        open={itemsOpen}
        onOpenChange={setItemsOpen}
        selection={selection}
        runCommand={(name, args) => wb.actions.runCommand(name, args, selection)}
        onGoto={gotoItem}
        revision={modelRevision}
      />
      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} commands={registry} />
      <SheetDialog
        open={sheetOpen}
        mode={sheetMode}
        sheets={wb.sheets}
        actions={wb.actions}
        onOpenChange={setSheetOpen}
      />
      <TrustDialog info={wb.trust} onDecide={(policy) => void wb.actions.resolveTrust(policy)} />
      <AgentModelDialog
        question={agent.question}
        onAnswer={(id, allow) => void agent.answer(id, allow)}
      />
      <ConfirmDialog
        request={asking}
        onAnswer={(yes) => {
          asking?.answer(yes)
          setAsking(null)
        }}
      />
    </div>
  )
}
