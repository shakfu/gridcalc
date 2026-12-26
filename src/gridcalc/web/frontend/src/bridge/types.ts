// Typed mirror of the Python `gridcalc.web.Api` bridge. The contract grows one
// phase at a time -- Phase 1 covers workbook-level actions (dimensions, sheets,
// file open/save, undo/redo). Grid, editing, and optimization methods are added
// in later phases alongside the UI that uses them. Every method returns
// JSON-serializable data marshalled across the pywebview js_api boundary.

export interface Dims {
  ncol: number
  nrow: number
  // Up to the last stored cell of the active sheet; the grid sizes its scroll
  // canvas from these, growing it as the cursor or scroll nears the edge.
  used_rows?: number
  used_cols?: number
  filename: string
  // True when the workbook has changes not yet written to disk.
  dirty: boolean
}

export interface Sheets {
  active: number
  names: string[]
}

// The sheet-management methods return the new tab list along with the usual
// ok/error, so one call both mutates and refreshes the tab strip.
export interface SheetsResult extends Sheets {
  ok?: boolean
  error?: string
}

export interface OkResult {
  ok: boolean
  // Every mutating method reports the workbook's dirty state back, so the
  // client learns it from the call that caused it rather than re-polling.
  dirty?: boolean
}

// Selection summary for the status bar. `count` includes labels; the
// aggregates cover only the numeric cells and are null when there are none,
// or (sum and avg) when the sum overflows. `message` says why a one-cell
// selection shows an error, and is null otherwise.
export interface Stats {
  message: string | null
  count: number
  numeric: number
  sum: number | null
  avg: number | null
  min: number | null
  max: number | null
}

export interface SaveResult {
  ok: boolean
  path?: string
  // Static problems with the workbook's models and data items. The save
  // happens anyway, so a half-written model is not lost.
  problems?: string[]
  needs_path?: boolean
  // Someone else changed the file at `path` since it was opened. Nothing was
  // written; `save(path, true)` replaces it.
  changed_on_disk?: boolean
  cancelled?: boolean
  error?: string
}

interface OpenOk {
  ok: boolean
  filename?: string
  cancelled?: boolean
  error?: string
  // What the load could not import, e.g. cells beyond the grid.
  warnings?: string[]
}

// `needs_trust` discriminates: when it is set the load did *not* happen and
// the reply carries everything the dialog needs, so narrowing on it hands the
// caller a `TrustInfo` without a cast.
export type OpenResult = (OpenOk & { needs_trust?: false }) | (OpenOk & { needs_trust: true } & TrustInfo)

// What the trust dialog shows about a file, gathered by parsing it -- never by
// running it. Mirrors the curses prompt: how big the file is, its modules split
// by how much is known about each, and the code itself.
export interface TrustInfo {
  path: string
  name: string
  cells: number
  formulas: number
  has_code: boolean
  // Each piece of code, highlighted in its own language: the code block is
  // "python"; a model has its sheet's model language ("pulp", "gmpl", "minizinc", ...).
  parts: { title: string; lang: string; text: string }[]
  code_lines: number
  // PYTHON-mode formulas, which `eval()` runs; declining leaves them unevaluated.
  python_formulas: boolean
  requires: string[]
  // Refused outright; never approved, and never offered by the dialog.
  blocked: string[]
  // Known, but able to touch the filesystem or the network.
  side_effect: string[]
  // On no list. Unreviewed rather than known-safe, so approving these is a
  // second, separate answer.
  unknown: string[]
}

// The dialog's answer. Absent `load_code`, the file loads formulas-only.
export interface TrustPolicy {
  load_code: boolean
  allow_unknown?: boolean
}

export type TrustQuery = ({ needs_trust: false } & Partial<TrustInfo>) | ({ needs_trust: true } & TrustInfo)

export interface BorderSide {
  style: string
  color: string | null
}

// `gridcalc.cellstyle.XStyle.to_json`: only the fields a cell sets.
export interface CellStyle {
  font?: string
  size?: number
  color?: string
  strike?: boolean
  fill?: string
  left?: BorderSide
  right?: BorderSide
  top?: BorderSide
  bottom?: BorderSide
  halign?: string
  valign?: string
  wrap?: boolean
  indent?: number
  rotation?: number
}

export interface ViewportCell {
  r: number
  c: number
  text: string
  align: 'l' | 'r'
  bold?: boolean
  italic?: boolean
  underline?: boolean
  style?: CellStyle
  // The number format's colour (`[Red]`), as a CSS colour.
  color?: string
}

export interface Viewport {
  r0: number
  c0: number
  rows: number
  cols: number
  cells: ViewportCell[]
  // Merged ranges meeting the window, as [r0, c0, r1, c1].
  merges?: [number, number, number, number][]
}

// One search hit: zero-based coordinates plus the A1 form the client jumps to.
export interface SearchMatch {
  r: number
  c: number
  ref: string
}

// `total` is the true number of hits even when `matches` was capped, so the
// counter never understates what is on the sheet.
export interface SearchResult {
  matches: SearchMatch[]
  total: number
  truncated: boolean
}

// Formula entry assistance (`gridcalc.formulahelp`). A candidate's `insert`
// replaces the text from `start` to the caret.
export interface FormulaCandidate {
  name: string
  kind: 'function' | 'name' | 'table' | 'column' | 'item' | 'sheet'
  insert: string
  signature: string
  summary: string
}

// `active` indexes `params`, or is -1 past the last one.
export interface FormulaCall {
  name: string
  params: string[]
  active: number
  summary: string
}

export interface FormulaHint {
  start: number
  candidates: FormulaCandidate[]
  call: FormulaCall | null
}

// One entry of the shared command registry (`gridcalc.commands`), as data.
// The palette renders whatever arrives here, so a command registered on the
// Python side needs no edit in this file beyond the shape it already has.
export interface SharedArg {
  name: string
  help: string
  required: boolean
  kind: string
  choices: string[]
}

export interface SharedCommand {
  name: string
  aliases: string[]
  title: string
  group: string
  needs_selection: boolean
  args: SharedArg[]
}

export interface CommandsResult {
  commands: SharedCommand[]
}

// What a shared command reports back. `lines` is the list form for commands
// that answer with a listing; `changed` is false for a query, so the client
// knows not to mark the workbook dirty.
export interface CommandRun {
  ok: boolean
  message: string
  changed: boolean
  lines: string[]
  dirty?: boolean
}

// Per-column pixel widths for the active sheet, keyed by column index as a
// string (JSON object keys are strings). Columns with no entry use the view's
// own default width.
export interface ColWidths {
  widths: Record<string, number>
}

export interface CopyResult {
  ok: boolean
  tsv?: string
}

// --- optimization ---
// Every numeric field in a result is null when the engine's value is not
// finite (`report.num`): JSON has no Infinity or NaN.

export interface VarSensitivity {
  cell: string
  value: number | null
  reduced_cost: number | null
  obj_coef: number | null
  obj_from: number | null
  obj_till: number | null
}

export interface ConSensitivity {
  cell: string
  shadow_price: number | null
  rhs: number | null
  activity: number | null
  slack: number | null
  binding: boolean
  rhs_from: number | null
  rhs_till: number | null
}

export interface Sensitivity {
  variables: VarSensitivity[]
  constraints: ConSensitivity[]
}

export interface SolveResult {
  ok: boolean
  error?: string
  status?: string
  optimal?: boolean
  objective?: number | null
  values?: Record<string, number | null>
  applied?: boolean
  quadratic?: boolean
  sensitivity?: Sensitivity
  conflict?: string[]
  unbounded?: string[]
  // `solve_selection` only: the workbook's unsaved state after it stored the
  // inferred model as `default`, which can change it even when not applied.
  dirty?: boolean
}

export interface GoalResult {
  ok: boolean
  error?: string
  converged?: boolean
  iterations?: number
  formula_cell?: string
  var_cell?: string
  target?: number | null
  var_value?: number | null
  formula_value?: number | null
  residual?: number | null
  applied?: boolean
}

export interface SweepPoint {
  rhs: number | null
  status: string
  objective: number | null
  shadow_price: number | null
  delta: number | null
  breakpoint: boolean
}

export interface SweepResult {
  ok: boolean
  error?: string
  constraint?: string
  points?: SweepPoint[]
  breakpoints?: (number | null)[]
}

export interface ChartSeries {
  name: string
  values: (number | null)[]
}

export interface ChartData {
  title?: string
  labels?: string[]
  series?: ChartSeries[]
  error?: string
}

export type ModelSpec = Record<string, unknown>

// A model definition persisted in the workbook (`grid.models`), shared with the
// TUI's `:opt run <name>`. The fields are the *spec strings* the user typed --
// cell refs resolve at solve time, so a model outlives edits to the sheet.
export interface SavedModel {
  name: string
  sense: string
  objective: string
  vars: string
  constraints: string
  bounds?: string
  integers?: string
  binaries?: string
}

export interface ModelsResult {
  models: SavedModel[]
}

export interface SaveModelResult {
  ok: boolean
  name?: string
  error?: string
}

// What `solve_selection` would build from a block, without running it.
export interface InferResult {
  ok: boolean
  error?: string
  sense?: string
  objective?: string
  vars?: string
  constraints?: string
}

export interface PywebviewApi {
  dims(): Promise<Dims>
  sheets(): Promise<Sheets>
  set_active(idx: number): Promise<Sheets>
  search(pattern: string): Promise<SearchResult>
  list_commands(): Promise<CommandsResult>
  run_command(
    name: string,
    args?: string[],
    selection?: { r0: number; c0: number; r1: number; c1: number } | null,
  ): Promise<CommandRun>
  col_widths(): Promise<ColWidths>
  set_col_width(col: number, px: number): Promise<OkResult & { error?: string }>
  add_sheet(name: string): Promise<SheetsResult>
  delete_sheet(name: string): Promise<SheetsResult>
  rename_sheet(old: string, name: string): Promise<SheetsResult>
  move_sheet(name: string, index: number): Promise<SheetsResult>
  undo(): Promise<OkResult>
  redo(): Promise<OkResult>
  save(path?: string, overwrite?: boolean): Promise<SaveResult>
  save_dialog(): Promise<SaveResult>
  open_dialog(): Promise<OpenResult>
  open_file(path: string, policy?: TrustPolicy | null): Promise<OpenResult>
  inspect(path: string): Promise<TrustQuery>
  pending_trust(): Promise<TrustQuery>
  viewport(r0: number, c0: number, rows: number, cols: number): Promise<Viewport>
  stats(r0: number, c0: number, r1: number, c1: number): Promise<Stats>
  cell_source(r: number, c: number): Promise<string>
  formula_hint(text: string, caret?: number, r?: number, c?: number): Promise<FormulaHint>
  // With `expected`, a cell that no longer holds that text is left alone.
  set_cell(r: number, c: number, text: string, expected?: string): Promise<SetCellResult>
  set_agent_access(access: AgentAccess): Promise<{ ok: boolean; error?: string }>
  agent_status(): Promise<AgentStatus>
  answer_agent(question: number, allow: boolean): Promise<OkResult>
  ask_status(ask: string, have: number): Promise<AskStatus>
  ask_send(text: string, selected: string): Promise<{ ok: boolean; error?: string }>
  ask_models(provider: string): Promise<{ ok: boolean; models: string[]; error?: string }>
  ask_stop(): Promise<OkResult>
  // What is given is used from then on, in later sessions too. An empty `model`
  // is the provider's default.
  ask_new(provider?: string, model?: string): Promise<{ ok: boolean; error?: string }>
  clear_range(r0: number, c0: number, r1: number, c1: number): Promise<OkResult>
  set_format(
    r0: number,
    c0: number,
    r1: number,
    c1: number,
    spec: string,
  ): Promise<OkResult & { error?: string }>
  set_global_format(fmt: string): Promise<OkResult & { error?: string }>
  copy(r0: number, c0: number, r1: number, c1: number, cut: boolean): Promise<CopyResult>
  // Refusals (`ok: false`): an empty buffer, a paste that would not fit on the
  // sheet, or clipboard text holding no values.
  paste(r: number, c: number): Promise<OkResult & { error?: string }>
  paste_text(r: number, c: number, text: string): Promise<OkResult & { rows?: number; cols?: number }>
  // `span` rows (down) or columns (right) at the leading edge repeat as a block.
  fill(
    r0: number,
    c0: number,
    r1: number,
    c1: number,
    direction: 'down' | 'right',
    span?: number,
  ): Promise<OkResult>
  solve_selection(
    r0: number,
    c0: number,
    r1: number,
    c1: number,
    sense: string,
    apply: boolean,
  ): Promise<SolveResult>
  solve_model(spec: ModelSpec): Promise<SolveResult>
  goal_seek(
    formula_ref: string,
    target: number,
    var_ref: string,
    lo?: number | null,
    hi?: number | null,
    apply?: boolean,
  ): Promise<GoalResult>
  opt_sweep(spec: ModelSpec): Promise<SweepResult>
  list_models(): Promise<ModelsResult>
  save_model(name: string, spec: ModelSpec): Promise<SaveModelResult>
  delete_model(name: string): Promise<OkResult & { error?: string }>
  run_model(name: string, spec?: ModelSpec): Promise<SolveResult>
  infer_model_spec(
    r0: number,
    c0: number,
    r1: number,
    c1: number,
    sense: string,
  ): Promise<InferResult>
  chart_data(spec: string): Promise<ChartData>
  model(): Promise<SheetModel>
  set_model(text: string): Promise<SetModelResult>
  set_model_backend(backend: string): Promise<SetModelResult>
  start_solve(): Promise<StartSolveResult>
  solve_status(offset?: number): Promise<SolveStatus>
  cancel_solve(): Promise<{ ok: boolean; error?: string }>
  model_overlay(): Promise<{ items: ModelBox[] }>
  data_items(): Promise<{ items: DataItemInfo[] }>
  tables(): Promise<{ tables: TableInfo[] }>
}

// The active sheet's solver model (docs/guide/models.md).
export interface SheetModel {
  sheet: string
  lang: string
  // What runs it: the builtin PuLP subset on HiGHS, the PuLP library, Pyomo, glpsol (GMPL text),
  // CP-SAT, or minizinc (MiniZinc text).
  backend: 'builtin' | 'pulp' | 'pyomo' | 'gmpl' | 'cpsat' | 'minizinc'
  text: string
  problems: string[]
  running: boolean
}

export interface SetModelResult {
  ok: boolean
  dirty?: boolean
  error?: string
  problems?: string[]
}

export interface StartSolveResult {
  ok: boolean
  error?: string
  lines?: string[]
}

// How a background solve ended. `line` is 1-based in the model text.
export interface ModelRunResult {
  ok: boolean
  message: string
  lines: string[]
  line: number | null
  changed: boolean
  dirty?: boolean
}

export interface SolveStatus {
  running: boolean
  elapsed?: number
  // While running: the model's output from the offset asked for, and the
  // offset to ask from next time.
  output?: string
  offset?: number
  // Set once, on the first poll after the run ends.
  result?: ModelRunResult | null
}

// One data item, for the data items dialog. `sheet`/`ref` are null when its
// name no longer resolves to a range.
export interface DataItemInfo {
  name: string
  index: string[]
  has_missing: boolean
  missing: number | string | boolean | null
  // Filled from the model variable bound to its name after a solve.
  output: boolean
  // A long-format item's table, and its source as `:items` shows it.
  table: string | null
  source: string
  problem: string
  sheet: string | null
  ref: string | null
}

export interface TableInfo {
  name: string
  sheet: string
  columns: string[]
}

// A data item's range, row-first, for the "Show model" overlay.
export interface ModelBox {
  name: string
  label: string
  r0: number
  c0: number
  r1: number
  c1: number
  problem: string
}

export interface SetCellResult extends OkResult {
  // Nothing was written: the cell holds this text now, not `expected`.
  conflict?: string
}

export type AgentAccess = 'off' | 'read' | 'edit'

// A model an agent wants to run, waiting for the user's answer.
export interface AgentQuestion {
  id: number
  title: string
  note: string
  text: string
  // For a model only.
  sheet?: string
  backend?: string
}

export interface AgentStatus {
  access: AgentAccess
  // Rises with each agent edit; `message` describes the last.
  edits: number
  message: string
  // The active sheet, and the cells of it the agent's last edit changed.
  sheet: string
  cells: string[]
  question: AgentQuestion | null
}

export interface AskEntry {
  kind: 'user' | 'text' | 'tool' | 'note'
  text: string
  failed: boolean
  // Why a failed tool call was refused.
  detail: string
}

export interface AskStatus {
  id: string
  running: boolean
  provider: string
  // Those that can be chosen.
  providers: string[]
  model: string
  // Empty if `model` is the default.
  chosen_model: string
  // Who receives the messages and the cells the agent reads.
  notice: string
  // In dollars; null if the provider reports none.
  cost: number | null
  // `entries` are those from this number on.
  start: number
  entries: AskEntry[]
}

declare global {
  interface Window {
    pywebview?: { api: PywebviewApi }
  }
}
