import { createRef } from 'react'
import { vi } from 'vitest'
import { act, fireEvent, render, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Grid, type GridHandle } from './Grid'
import { bridge } from '../bridge/api'
import { installMockBridge } from '../bridge/mock'
import { CH, CW, GW } from '../lib/grid'

beforeEach(() => {
  window.pywebview = undefined
  installMockBridge()
})

function renderGrid(props: Partial<Parameters<typeof Grid>[0]> = {}) {
  const utils = render(<Grid ncol={256} nrow={1024} revision={0} {...props} />)
  const scroll = utils.container.querySelector('.grid-scroll') as HTMLElement
  // A1's source also appears in the formula bar, so cell-text assertions are
  // scoped to the cell layer to stay unambiguous.
  const cells = () => within(utils.container.querySelector('.cell-layer') as HTMLElement)
  // The name box and formula bar are inputs (typing a ref jumps; typing a
  // value edits the active cell), so their content is `value`, not text.
  const input = (sel: string) => utils.container.querySelector(sel) as HTMLInputElement
  const nameBox = () => input('.name-box').value
  const formulaBar = () => input('.formula-src').value
  // The in-cell editor and the formula bar mirror the same edit session, so a
  // display-value query would match both -- ask for the cell editor by class.
  const cellEditor = () => input('.cell-editor')
  return { ...utils, scroll, cells, nameBox, formulaBar, cellEditor }
}

test('renders seeded cells fetched from the viewport', async () => {
  const { cells } = renderGrid()
  await waitFor(() => expect(cells().getByText('gridcalc demo')).toBeInTheDocument())
  expect(cells().getByText('Widget')).toBeInTheDocument()
  expect(cells().getByText('Price')).toBeInTheDocument()
})

test('arrow keys move the active cell and update the name box', async () => {
  const { cells, scroll, nameBox } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  expect(nameBox()).toBe('A1')
  await userEvent.setup().keyboard('{ArrowDown}{ArrowDown}{ArrowRight}')
  expect(nameBox()).toBe('B3')
})

test('shift+arrow extends a rectangular selection', async () => {
  const { container, cells, scroll } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  await userEvent.setup().keyboard('{Shift>}{ArrowDown}{ArrowRight}{/Shift}')
  expect(container.querySelector('.sel-rect')).toBeInTheDocument()
})

test('editing a cell commits through set_cell', async () => {
  const { cells, scroll, cellEditor } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{Enter}') // edit A1
  await waitFor(() => expect(cellEditor()).toBeInTheDocument())
  const editor = cellEditor()
  await user.clear(editor)
  await user.type(editor, '42')
  await user.keyboard('{Enter}') // commit
  await waitFor(() => expect(cells().getByText('42')).toBeInTheDocument())
  expect(cells().queryByText('gridcalc demo')).not.toBeInTheDocument()
})

test('a printable key starts editing with that character', async () => {
  const { cells, scroll, cellEditor } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  await userEvent.setup().keyboard('x')
  await waitFor(() => expect(cellEditor()).toHaveValue('x'))
})

test('Delete clears the active cell via clear_range', async () => {
  const { cells, scroll, formulaBar } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  await userEvent.setup().keyboard('{Delete}')
  await waitFor(() => expect(cells().queryByText('gridcalc demo')).not.toBeInTheDocument())
  // The formula bar refreshed too -- the stale source is gone everywhere.
  await waitFor(() => expect(formulaBar()).toBe(''))
})

test('Ctrl+D fills the selection down', async () => {
  const { cells, scroll } = renderGrid()
  await waitFor(() => cells().getByText('Widget')) // A4
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{ArrowDown}{ArrowDown}{ArrowDown}') // to A4
  await user.keyboard('{Shift>}{ArrowDown}{ArrowDown}{/Shift}') // select A4:A6
  await user.keyboard('{Control>}d{/Control}')
  // A4's value fills A5 and A6, overwriting Gadget/Gizmo.
  await waitFor(() => expect(cells().queryAllByText('Widget').length).toBe(3))
})

test('copy then paste duplicates a cell via the internal buffer', async () => {
  const { cells, scroll } = renderGrid()
  await waitFor(() => cells().getByText('Widget')) // A4
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{ArrowDown}{ArrowDown}{ArrowDown}') // A4
  await user.keyboard('{Control>}c{/Control}') // copy A4
  await user.keyboard('{ArrowRight}{ArrowRight}{ArrowRight}') // D4 (empty)
  await user.keyboard('{Control>}v{/Control}') // paste
  await waitFor(() => expect(cells().queryAllByText('Widget').length).toBe(2))
})

test('typing a reference in the name box jumps the cursor there', async () => {
  const { container, cells, nameBox } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const box = container.querySelector('.name-box') as HTMLInputElement
  const user = userEvent.setup()
  await user.clear(box)
  await user.type(box, 'C5{Enter}')
  expect(nameBox()).toBe('C5')
})

test('a bad reference in the name box is refused, not obeyed', async () => {
  const { container, cells, nameBox } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const box = container.querySelector('.name-box') as HTMLInputElement
  const user = userEvent.setup()
  await user.clear(box)
  await user.type(box, 'not-a-ref{Enter}')
  expect(nameBox()).toBe('not-a-ref') // draft kept so it can be corrected
  await user.tab() // blurring snaps back to where the cursor actually is
  expect(nameBox()).toBe('A1')
})

test('the formula bar edits the active cell', async () => {
  const { container, cells, formulaBar } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const bar = container.querySelector('.formula-src') as HTMLInputElement
  const user = userEvent.setup()
  await user.clear(bar)
  await user.type(bar, 'edited{Enter}')
  await waitFor(() => expect(cells().getByText('edited')).toBeInTheDocument())
  // The in-cell editor never opened -- the caret stayed in the bar.
  expect(container.querySelector('.cell-editor')).not.toBeInTheDocument()
  expect(formulaBar()).toBe('')  // committing moved down to A2, which is empty
})

test('Escape in the formula bar abandons the edit', async () => {
  const { container, cells, formulaBar } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const bar = container.querySelector('.formula-src') as HTMLInputElement
  const user = userEvent.setup()
  await user.clear(bar)
  await user.type(bar, 'scrapped{Escape}')
  await waitFor(() => expect(formulaBar()).toBe('gridcalc demo'))
  expect(cells().getByText('gridcalc demo')).toBeInTheDocument()
})

test('the imperative handle drives the same commands as the keyboard', async () => {
  const ref = createRef<GridHandle>()
  const { cells } = renderGrid({ ref })
  await waitFor(() => cells().getByText('gridcalc demo'))

  await act(async () => ref.current?.clear()) // clears A1, the cursor cell
  await waitFor(() => expect(cells().queryByText('gridcalc demo')).not.toBeInTheDocument())

  await act(async () => {
    ref.current?.goto('A4')
    ref.current?.copy()
  })
  await act(async () => {
    ref.current?.goto('D4')
    ref.current?.paste()
  })
  await waitFor(() => expect(cells().queryAllByText('Widget').length).toBe(2))
})

test('a failing bridge call is reported instead of silently swallowed', async () => {
  const onError = vi.fn()
  const api = window.pywebview!.api
  api.set_cell = () => Promise.reject(new Error('engine exploded'))

  const { cells, scroll, cellEditor } = renderGrid({ onError })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{Enter}')
  await waitFor(() => expect(cellEditor()).toBeInTheDocument())
  await user.keyboard('9{Enter}')

  await waitFor(() => expect(onError).toHaveBeenCalled())
  expect(String(onError.mock.calls[0][0])).toContain('engine exploded')
})

test('a mutation notifies the app, a plain move does not', async () => {
  const onMutate = vi.fn()
  const { cells, scroll } = renderGrid({ onMutate })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()

  await user.keyboard('{ArrowDown}{ArrowRight}')
  expect(onMutate).not.toHaveBeenCalled()

  await user.keyboard('{Delete}')
  await waitFor(() => expect(onMutate).toHaveBeenCalled())
})

test('releasing a column-resize drag persists the width and marks the workbook dirty', async () => {
  const onMutate = vi.fn()
  const { container, cells } = renderGrid({ onMutate })
  await waitFor(() => cells().getByText('gridcalc demo'))

  // Widths are per-sheet workbook state, so the release is a mutation: the
  // drag path used to persist without telling the app, leaving the dirty mark
  // clear over a real change.
  const handle = container.querySelector('.col-resize') as HTMLElement
  fireEvent.mouseDown(handle, { clientX: 100 })
  fireEvent.mouseMove(window, { clientX: 160 })
  fireEvent.mouseUp(window)

  await waitFor(() => expect(onMutate).toHaveBeenCalled())
  const { widths } = await bridge.col_widths()
  expect(Number(widths['0'])).toBe(CW + 60)
})

test('solver annotations are painted on the sheet, with hover detail', async () => {
  const { container, cells } = renderGrid({
    annotations: {
      B2: { role: 'objective', title: 'objective = 36' },
      A2: { role: 'decision', title: 'decision A2 = 2' },
      C3: { role: 'binding', title: 'shadow price 1.5 per unit' },
      C2: { role: 'slack', title: 'slack 2 on C2 -- not binding' },
    },
  })
  await waitFor(() => cells().getByText('gridcalc demo'))

  const annots = container.querySelectorAll('.annot')
  expect(annots.length).toBe(4)
  expect(container.querySelector('.annot.binding')).toHaveAttribute(
    'title',
    'shadow price 1.5 per unit',
  )
  // Positioned by reference: C3 is column 2, row 2 (zero-based) -> top 3*22.
  expect((container.querySelector('.annot.binding') as HTMLElement).style.top).toBe('66px')
})

test('a restored view state puts the cursor, selection and scroll back', async () => {
  // The grid is remounted per sheet, so restoring on mount is the whole
  // mechanism by which a sheet switch stops resetting to A1.
  const viewport = vi.fn(window.pywebview!.api.viewport)
  window.pywebview!.api.viewport = viewport

  const { container, nameBox } = renderGrid({
    initialView: { cur: { r: 99, c: 10 }, anchor: { r: 97, c: 10 }, top: 2200, left: 1000 },
  })
  await waitFor(() => expect(viewport).toHaveBeenCalled())

  expect(nameBox()).toBe('K100')
  expect(container.querySelector('.sel-rect')).toBeInTheDocument() // the anchor came back too

  // Scroll offsets are restored before the first fetch, so the rows requested
  // are the ones around the restored position -- not row 0. (happy-dom does no
  // layout -- every box measures zero -- so `scrollTop` is a stored number with
  // no scrolling behind it; what the grid *asks the engine for* is the part
  // that matters and is testable.)
  const [r0, c0] = viewport.mock.calls[0]
  expect(r0).toBe(95) // (2200 - CH) / CH, less the overscan
  expect(c0).toBe(6) // column at x=1000, less the overscan
})

test('leaving the grid reports where the sheet was left', async () => {
  const onViewChange = vi.fn()
  const { container, scroll, unmount } = renderGrid({
    onViewChange,
    initialView: { cur: { r: 0, c: 0 }, anchor: { r: 0, c: 0 }, top: 440, left: 0 },
  })
  // Row 16 is the first fetched at this offset, which is also the proof that
  // the restored scroll drove the fetch.
  await waitFor(() => expect(container.querySelector('.gut')).toHaveTextContent('16'))
  scroll.focus()
  await userEvent.setup().keyboard('{ArrowDown}{ArrowDown}{Shift>}{ArrowRight}{/Shift}')

  expect(onViewChange).not.toHaveBeenCalled() // nothing to stash until it leaves
  unmount()
  expect(onViewChange).toHaveBeenCalledWith({
    cur: { r: 2, c: 1 },
    anchor: { r: 2, c: 0 },
    top: 440,
    left: 0,
  })
})

test('a restored cursor is clamped to the sheet rather than trusted', async () => {
  const { cells, nameBox } = renderGrid({
    initialView: { cur: { r: 5000, c: 900 }, anchor: { r: 5000, c: 900 }, top: 0, left: 0 },
  })
  await waitFor(() => cells().getByText('gridcalc demo'))
  expect(nameBox()).toBe('IV1024') // the last cell of a 256x1024 sheet
})

test('an annotation outside the sheet is skipped rather than misplaced', async () => {
  const { container, cells } = renderGrid({
    annotations: {
      A1: { role: 'decision' },
      'not-a-ref': { role: 'decision' },
    },
  })
  await waitFor(() => cells().getByText('gridcalc demo'))
  expect(container.querySelectorAll('.annot').length).toBe(1)
})

test('a cut does not mark the workbook dirty until the paste that consumes it', async () => {
  // Cut only fills the engine's clipboard buffer; the source cells are cleared
  // later, by the paste. Reporting a mutation here left a cancelled cut showing
  // unsaved changes over a workbook nothing had touched.
  const onMutate = vi.fn()
  const { cells, scroll } = renderGrid({ onMutate })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()

  await user.keyboard('{Control>}x{/Control}')
  await waitFor(() => expect(bridge.copy).toBeDefined())
  expect(onMutate).not.toHaveBeenCalled()

  await user.keyboard('{ArrowDown}')
  await user.keyboard('{Control>}v{/Control}')
  await waitFor(() => expect(onMutate).toHaveBeenCalled())
})

test('a copy does not mark the workbook dirty', async () => {
  const onMutate = vi.fn()
  const { cells, scroll } = renderGrid({ onMutate })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()

  await user.keyboard('{Control>}c{/Control}')
  await new Promise((r) => setTimeout(r, 20))
  expect(onMutate).not.toHaveBeenCalled()
})

// happy-dom does no layout, so a cell's client position is its canvas offset
// less the scroll, which cursor moves still write.
const at = (scroll: HTMLElement, r: number, c: number) => ({
  clientX: GW + c * CW + 5 - scroll.scrollLeft,
  clientY: CH + r * CH + 5 - scroll.scrollTop,
})

test('clicking away to commit leaves the formula bar on the clicked cell', async () => {
  const { container, cells, scroll, cellEditor, formulaBar, nameBox } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  await userEvent.setup().keyboard('z')
  await waitFor(() => expect(cellEditor()).toHaveValue('z'))
  fireEvent.mouseDown(scroll, { ...at(scroll, 3, 1), button: 0 }) // B4 holds 10
  fireEvent.mouseUp(window)
  await waitFor(() => expect(cells().getByText('z')).toBeInTheDocument())
  await new Promise((r) => setTimeout(r, 50))
  expect(nameBox()).toBe('B4')
  expect(formulaBar()).toBe('10')
  expect(container.querySelector('.cell-editor')).not.toBeInTheDocument()
})

test('a key typed right after Enter is not overwritten by the late cell source', async () => {
  const { container, cells, scroll } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const api = window.pywebview!.api
  const source = api.cell_source.bind(api)
  api.cell_source = (r, c) =>
    new Promise((res) => setTimeout(() => void source(r, c).then(res), 40))
  scroll.focus()
  fireEvent.keyDown(scroll, { key: 'Enter' })
  fireEvent.keyDown(scroll, { key: 'q' })
  await new Promise((r) => setTimeout(r, 120))
  expect((container.querySelector('.cell-editor') as HTMLInputElement).value).toBe('q')
})

test('dragging the fill handle repeats a multi-row block', async () => {
  const { container, cells, scroll } = renderGrid()
  await waitFor(() => cells().getByText('Widget')) // A4, Gadget A5
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{ArrowDown}{ArrowDown}{ArrowDown}{Shift>}{ArrowDown}{/Shift}') // A4:A5
  fireEvent.mouseDown(container.querySelector('.fill-handle') as HTMLElement, { button: 0 })
  fireEvent.mouseMove(scroll, { ...at(scroll, 7, 0), buttons: 1 }) // down to A8
  fireEvent.mouseUp(window)
  const api = window.pywebview!.api
  await waitFor(async () => expect(await api.cell_source(6, 0)).toBe('Gadget'))
  const col = await Promise.all([3, 4, 5, 6, 7].map((r) => api.cell_source(r, 0)))
  expect(col).toEqual(['Widget', 'Gadget', 'Widget', 'Gadget', 'Widget'])
})

test('goto can move the cursor without taking focus', async () => {
  const ref = createRef<GridHandle>()
  const { container, cells } = renderGrid({ ref })
  await waitFor(() => cells().getByText('gridcalc demo'))
  const box = container.querySelector('.name-box') as HTMLInputElement
  box.focus()
  act(() => {
    ref.current?.goto('C3', false)
  })
  expect(document.activeElement).toBe(box)
})

describe('xlsx styles', () => {
  it('draws a merge as one box with its anchor, and styles a cell', async () => {
    const api = window.pywebview!.api as unknown as Record<string, unknown>
    api.viewport = async (r0: number, c0: number, rows: number, cols: number) => ({
      r0,
      c0,
      rows,
      cols,
      cells: [
        { r: 0, c: 0, text: 'Title', align: 'l' },
        { r: 1, c: 1, text: 'hidden', align: 'l' },
        { r: 4, c: 0, text: '7', align: 'r', style: { fill: 'FFFF00' } },
      ],
      merges: [[0, 0, 1, 2]],
    })
    const { container } = renderGrid()
    await waitFor(() => expect(container.querySelector('.cell.merge')).not.toBeNull())
    const box = container.querySelector('.cell.merge') as HTMLElement
    expect(box.textContent).toBe('Title')
    expect(box.style.width).toBe(`${3 * CW}px`)
    expect(box.style.height).toBe(`${2 * CH}px`)
    expect(container.textContent).not.toContain('hidden')
    const filled = [...container.querySelectorAll('.cell')].find((el) => el.textContent === '7')
    expect((filled as HTMLElement).style.background).toBe('#FFFF00')
  })
})

test('data items are outlined and labelled over the cells', async () => {
  const { container, cells } = renderGrid({
    modelBoxes: [
      { name: 'costs', label: 'costs[Warehouses,Bars]', r0: 3, c0: 2, r1: 4, c1: 6, problem: '' },
      { name: 'supply', label: 'supply[Bars]', r0: 8, c0: 7, r1: 9, c1: 7, problem: 'supply: 2x1 does not match' },
      { name: 'far', label: 'far', r0: 5000, c0: 0, r1: 5001, c1: 0, problem: '' },
    ],
  })
  await waitFor(() => cells().getByText('gridcalc demo'))
  const costs = container.querySelector('[data-testid="model-box-costs"]') as HTMLElement
  expect(costs).toHaveTextContent('costs[Warehouses,Bars]')
  expect(costs.style.top).toBe(`${CH + 3 * CH}px`)
  expect(costs.style.height).toBe(`${2 * CH}px`)
  expect(costs.style.width).toBe(`${5 * CW}px`)
  const supply = container.querySelector('[data-testid="model-box-supply"]') as HTMLElement
  expect(supply).toHaveClass('bad')
  expect(supply).toHaveAttribute('title', 'supply: 2x1 does not match')
  expect(container.querySelector('[data-testid="model-box-far"]')).toBeNull()
})

// WebKit blocked its main thread for 8 s at a time on a canvas a million rows
// tall, so the canvas spans the used cells plus slack and grows on demand.
describe('the scroll canvas spans the used part of the sheet', () => {
  const canvas = (c: HTMLElement) => c.querySelector('.grid-canvas') as HTMLElement
  const px = (s: string) => Number(s.replace('px', ''))

  test('a million-row sheet gets a canvas of used rows plus slack', async () => {
    const { container, cells } = renderGrid({ nrow: 1048576, ncol: 16384, usedRows: 12, usedCols: 8 })
    await waitFor(() => cells().getByText('gridcalc demo'))
    // Used rows plus slack, plus at most a screen for the visible region.
    const h = px(canvas(container).style.height)
    expect(h).toBeGreaterThanOrEqual(CH + (12 + 200) * CH)
    expect(h).toBeLessThanOrEqual(CH + (12 + 200 + 50) * CH)
    expect(px(canvas(container).style.width)).toBeLessThanOrEqual(GW + (8 + 26 + 20) * CW)
  })

  test('a jump far down grows the canvas to reach it', async () => {
    const ref = createRef<GridHandle>()
    const { container, cells } = renderGrid({ nrow: 1048576, ncol: 16384, ref })
    await waitFor(() => cells().getByText('gridcalc demo'))
    act(() => {
      ref.current?.goto('C5000')
    })
    await waitFor(() =>
      expect(px(canvas(container).style.height)).toBeGreaterThanOrEqual(CH + 5000 * CH),
    )
    expect(px(canvas(container).style.height)).toBeLessThan(CH + 6000 * CH)
  })

  test('scrolling to the end grows it, and it never shrinks', async () => {
    const ref = createRef<GridHandle>()
    const { container, scroll, cells } = renderGrid({ nrow: 1048576, ncol: 16384, ref })
    await waitFor(() => cells().getByText('gridcalc demo'))
    const before = px(canvas(container).style.height)
    scroll.scrollTop = before
    fireEvent.scroll(scroll)
    await waitFor(() => expect(px(canvas(container).style.height)).toBeGreaterThan(before))
    const grown = px(canvas(container).style.height)
    act(() => {
      ref.current?.goto('A1')
    })
    scroll.scrollTop = 0
    fireEvent.scroll(scroll)
    expect(px(canvas(container).style.height)).toBe(grown)
  })

  test('a whole-column overlay box is clipped to the canvas', async () => {
    const { container, cells } = renderGrid({
      nrow: 1048576,
      ncol: 16384,
      modelBoxes: [{ name: 'all', label: 'all', r0: 0, c0: 0, r1: 1048575, c1: 0, problem: '' }],
    })
    await waitFor(() => cells().getByText('gridcalc demo'))
    const box = container.querySelector('[data-testid="model-box-all"]') as HTMLElement
    expect(px(box.style.height)).toBe(px(canvas(container).style.height) - CH)
  })
})

describe('a long label runs on over empty cells to its right', () => {
  const cell = (r: number, c: number, text: string, extra: Record<string, unknown> = {}) => ({
    r,
    c,
    text,
    align: 'l' as const,
    ...extra,
  })
  const widthOf = (container: HTMLElement, text: string) => {
    const el = [...container.querySelectorAll('.cell-layer .cell')].find(
      (e) => e.textContent === text,
    ) as HTMLElement
    return Number(el.style.width.replace('px', ''))
  }

  test('to the first cell with content, and not for numbers, fills or borders', async () => {
    vi.spyOn(bridge, 'viewport').mockResolvedValue({
      r0: 0,
      c0: 0,
      rows: 10,
      cols: 8,
      cells: [
        cell(0, 0, 'a long title that needs room'), // B1:E1 empty, F1 holds text
        cell(0, 5, 'stop'),
        cell(1, 0, 'next to text'), // B2 has content
        cell(1, 1, 'x'),
        cell(2, 0, '12345678901234', { align: 'r' }), // a number
        cell(3, 0, 'filled label', { style: { fill: 'ffff00' } }),
        cell(4, 0, 'boxed label', { style: { bottom: { style: 'thin' } } }),
        cell(5, 0, 'before a blank', {}),
        cell(5, 1, ''), // formatted but empty: does not stop the overflow
      ],
    })
    const { container, cells } = renderGrid()
    await waitFor(() => cells().getByText('stop'))
    expect(widthOf(container, 'a long title that needs room')).toBe(5 * CW) // A..E
    expect(widthOf(container, 'next to text')).toBe(CW)
    expect(widthOf(container, '12345678901234')).toBe(CW)
    expect(widthOf(container, 'filled label')).toBe(CW)
    expect(widthOf(container, 'boxed label')).toBe(CW)
    expect(widthOf(container, 'before a blank')).toBe(8 * CW) // to the window's edge
    vi.restoreAllMocks()
  })
})

// --- formula entry assistance ---

async function typeFormula(text: string) {
  const utils = renderGrid()
  await waitFor(() => utils.cells().getByText('gridcalc demo'))
  utils.scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{ArrowRight}{ArrowRight}{ArrowRight}{ArrowRight}{ArrowRight}') // F1, empty
  await user.keyboard(text)
  await waitFor(() => expect(utils.cellEditor()).toBeInTheDocument())
  return { ...utils, user }
}

test('typing a function prefix lists the matching functions', async () => {
  const { container, cellEditor } = await typeFormula('=su')
  const list = await waitFor(() => within(container).getByRole('listbox'))
  const options = within(list).getAllByRole('option')
  expect(options.map((o) => o.textContent)).toEqual(['SUM(x, ...)', 'SUMIF(rng, criteria, [sum_rng])'])
  expect(options[0]).toHaveAttribute('aria-selected', 'true')
  expect(cellEditor()).toHaveAttribute('aria-expanded', 'true')
  expect(cellEditor()).toHaveAttribute('aria-activedescendant', options[0].id)
})

test('Tab accepts the selected completion instead of committing', async () => {
  const { container, cellEditor, user } = await typeFormula('=su')
  await waitFor(() => within(container).getByRole('listbox'))
  await user.keyboard('{ArrowDown}{Tab}')
  await waitFor(() => expect(cellEditor().value).toBe('=SUMIF('))
  // The list gives way to the signature, with the argument being typed marked.
  await waitFor(() => expect(container.querySelector('.hint-call b')).toHaveTextContent('rng'))
  expect(within(container).queryByRole('listbox')).not.toBeInTheDocument()
})

test('the signature follows the argument being typed', async () => {
  const { container } = await typeFormula('=VLOOKUP(A1,B1:C9,')
  await waitFor(() => expect(container.querySelector('.hint-call b')).toHaveTextContent('col_idx'))
})

test('Escape closes the list and keeps the edit; Enter commits what was typed', async () => {
  const { container, cellEditor, user } = await typeFormula('=su')
  await waitFor(() => within(container).getByRole('listbox'))
  await user.keyboard('{Escape}')
  expect(within(container).queryByRole('listbox')).not.toBeInTheDocument()
  expect(cellEditor().value).toBe('=su')
  await user.keyboard('{Enter}')
  await waitFor(async () => expect(await bridge.cell_source(0, 5)).toBe('=su')) // F1
})

test('clicking a completion inserts it', async () => {
  const { container, cellEditor } = await typeFormula('=vl')
  const option = await waitFor(() => within(container).getByRole('option'))
  fireEvent.mouseDown(option)
  await waitFor(() => expect(cellEditor().value).toBe('=VLOOKUP('))
})

test('a label gets no completions', async () => {
  const { container, cellEditor, user } = await typeFormula('su')
  await user.keyboard('m')
  expect(cellEditor().value).toBe('sum')
  expect(within(container).queryByRole('listbox')).not.toBeInTheDocument()
})

test('the formula bar offers the same completions', async () => {
  const { container, cells } = renderGrid()
  await waitFor(() => cells().getByText('gridcalc demo'))
  const bar = container.querySelector('.formula-src') as HTMLInputElement
  const user = userEvent.setup()
  await user.clear(bar)
  await user.type(bar, '=i')
  await waitFor(() => within(container).getByRole('option'))
  await user.keyboard('{Tab}')
  await waitFor(() => expect(bar.value).toBe('=IF('))
})

test('the hint request carries the edited cell, and non-functions show their kind', async () => {
  const spy = vi.fn(async () => ({
    start: 2,
    call: null,
    candidates: [
      { name: 'Amount', kind: 'column' as const, insert: '@Amount]', signature: '', summary: '' },
      { name: '#All', kind: 'item' as const, insert: '#All]', signature: '', summary: '' },
    ],
  }))
  window.pywebview!.api.formula_hint = spy
  const { container } = await typeFormula('=[[') // `[[` types one `[`
  const options = await waitFor(() => within(container).getAllByRole('option'))
  expect(options.map((o) => o.textContent)).toEqual(['Amountcolumn', '#Allitem'])
  expect(spy).toHaveBeenLastCalledWith('=[', 2, 0, 5) // F1
})

// Types 42 over A1 while an agent changes it, and returns what the cell ends up holding.
async function editDuringAgentChange(replace: boolean, start: string) {
  const onConflict = vi.fn(async () => replace)
  const { cells, scroll, cellEditor } = renderGrid({ onConflict })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard(start)
  await waitFor(() => expect(cellEditor()).toBeInTheDocument())
  await act(async () => {
    await bridge.set_cell(0, 0, 'from the agent')
  })
  await user.clear(cellEditor())
  await user.type(cellEditor(), '42')
  await user.keyboard('{Enter}')
  await waitFor(() => expect(onConflict).toHaveBeenCalledWith('A1', 'from the agent'))
  await waitFor(() => expect(cells().getByText(replace ? '42' : 'from the agent')).toBeInTheDocument())
}

test('typing over a cell the agent changed asks, and keeps its change on no', () =>
  editDuringAgentChange(false, '{Enter}'))

test('typing over a cell the agent changed asks, and replaces it on yes', () =>
  editDuringAgentChange(true, 'x'))

test('an edit to a cell nobody else changed does not ask', async () => {
  const onConflict = vi.fn(async () => false)
  const { cells, scroll, cellEditor } = renderGrid({ onConflict })
  await waitFor(() => cells().getByText('gridcalc demo'))
  scroll.focus()
  const user = userEvent.setup()
  await user.keyboard('{Enter}')
  await waitFor(() => expect(cellEditor()).toBeInTheDocument())
  await user.clear(cellEditor())
  await user.type(cellEditor(), '42{Enter}')
  await waitFor(() => expect(cells().getByText('42')).toBeInTheDocument())
  expect(onConflict).not.toHaveBeenCalled()
})
