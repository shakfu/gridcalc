import type { PywebviewApi } from './types'

// pywebview injects `window.pywebview.api` and fires `pywebviewready` once the
// bridge is live -- but the timing relative to React mounting is not
// guaranteed, and the api object can appear a tick before its method stubs are
// attached. So "the api object is truthy" is NOT a safe readiness signal (that
// was a Phase 0 bug: a real WebView reached `dims()` before it existed).
// Instead we treat "a known method is callable" as ready, listen for the event,
// AND poll -- covering the event having already fired before we listened, or
// methods attaching just after it. A timeout turns a hang into a diagnostic
// naming whatever the bridge did expose.
function bridgeReady(): boolean {
  return typeof window.pywebview?.api?.dims === 'function'
}

function apiMethodNames(): string[] {
  const a = window.pywebview?.api
  if (!a) return []
  const names = new Set<string>()
  for (const k in a) names.add(k)
  Object.getOwnPropertyNames(a).forEach((n) => names.add(n))
  const proto = Object.getPrototypeOf(a) as object | null
  if (proto) Object.getOwnPropertyNames(proto).forEach((n) => names.add(n))
  names.delete('constructor')
  return [...names]
}

export function whenReady(timeoutMs = 8000): Promise<void> {
  if (bridgeReady()) return Promise.resolve()
  return new Promise((resolve, reject) => {
    const start = Date.now()
    let timer: ReturnType<typeof setInterval>
    const cleanup = () => {
      clearInterval(timer)
      window.removeEventListener('pywebviewready', check)
    }
    const check = () => {
      if (bridgeReady()) {
        cleanup()
        resolve()
      } else if (Date.now() - start > timeoutMs) {
        cleanup()
        reject(
          new Error(
            `pywebview bridge not ready after ${timeoutMs}ms; ` +
              `window.pywebview=${!!window.pywebview}, ` +
              `api methods=${JSON.stringify(apiMethodNames())}`,
          ),
        )
      }
    }
    timer = setInterval(check, 25)
    window.addEventListener('pywebviewready', check)
  })
}

function api(): PywebviewApi {
  const a = window.pywebview?.api
  if (!a) throw new Error('pywebview bridge is not available')
  return a
}

// Mutating calls go through one promise chain. pywebview runs each call on its
// own Python thread, so without this a held Ctrl+Z sent overlapping undos.
let tail: Promise<unknown> = Promise.resolve()
function queued<A extends unknown[], R>(fn: (...args: A) => Promise<R>) {
  return (...args: A): Promise<R> => {
    const next = tail.then(
      () => fn(...args),
      () => fn(...args),
    )
    tail = next.catch(() => {})
    return next
  }
}

// The typed client the React app calls. Each method is a thin, awaitable
// forward to the Python `Api`; call sites never touch `window.pywebview`.
// Reads are not queued; the lock in the Python `Api` alone serialises them.
export const bridge: PywebviewApi = {
  dims: () => api().dims(),
  sheets: () => api().sheets(),
  set_active: queued((idx) => api().set_active(idx)),
  search: (pattern) => api().search(pattern),
  list_commands: () => api().list_commands(),
  run_command: queued((name, args, selection) => api().run_command(name, args, selection)),
  col_widths: () => api().col_widths(),
  set_col_width: queued((col, px) => api().set_col_width(col, px)),
  add_sheet: queued((name) => api().add_sheet(name)),
  delete_sheet: queued((name) => api().delete_sheet(name)),
  rename_sheet: queued((old, name) => api().rename_sheet(old, name)),
  move_sheet: queued((name, index) => api().move_sheet(name, index)),
  undo: queued(() => api().undo()),
  redo: queued(() => api().redo()),
  save: queued((path, overwrite) => api().save(path, overwrite)),
  save_dialog: queued(() => api().save_dialog()),
  open_dialog: queued(() => api().open_dialog()),
  open_file: queued((path, policy) => api().open_file(path, policy)),
  inspect: (path) => api().inspect(path),
  pending_trust: () => api().pending_trust(),
  viewport: (r0, c0, rows, cols) => api().viewport(r0, c0, rows, cols),
  stats: (r0, c0, r1, c1) => api().stats(r0, c0, r1, c1),
  cell_source: (r, c) => api().cell_source(r, c),
  formula_hint: (text, caret, r, c) => api().formula_hint(text, caret, r, c),
  set_cell: queued((r, c, text, expected) =>
    expected === undefined ? api().set_cell(r, c, text) : api().set_cell(r, c, text, expected),
  ),
  set_agent_access: queued((access) => api().set_agent_access(access)),
  // Not queued: an agent's question must reach the user while another call runs.
  agent_status: () => api().agent_status(),
  answer_agent: (question, allow) => api().answer_agent(question, allow),
  // Not queued, so Stop works while another call runs.
  ask_status: (ask, have) => api().ask_status(ask, have),
  // Not queued: it waits for the provider's server.
  ask_models: (provider) => api().ask_models(provider),
  ask_stop: () => api().ask_stop(),
  ask_send: queued((text, selected) => api().ask_send(text, selected)),
  ask_new: queued((provider, model) => api().ask_new(provider, model)),
  clear_range: queued((r0, c0, r1, c1) => api().clear_range(r0, c0, r1, c1)),
  set_format: queued((r0, c0, r1, c1, spec) => api().set_format(r0, c0, r1, c1, spec)),
  set_global_format: queued((fmt) => api().set_global_format(fmt)),
  copy: queued((r0, c0, r1, c1, cut) => api().copy(r0, c0, r1, c1, cut)),
  paste: queued((r, c) => api().paste(r, c)),
  paste_text: queued((r, c, text) => api().paste_text(r, c, text)),
  fill: queued((r0, c0, r1, c1, direction, span) => api().fill(r0, c0, r1, c1, direction, span)),
  solve_selection: queued((r0, c0, r1, c1, sense, apply) =>
    api().solve_selection(r0, c0, r1, c1, sense, apply),
  ),
  solve_model: queued((spec) => api().solve_model(spec)),
  goal_seek: queued((formula_ref, target, var_ref, lo, hi, apply) =>
    api().goal_seek(formula_ref, target, var_ref, lo, hi, apply),
  ),
  opt_sweep: (spec) => api().opt_sweep(spec),
  list_models: () => api().list_models(),
  save_model: queued((name, spec) => api().save_model(name, spec)),
  delete_model: queued((name) => api().delete_model(name)),
  run_model: queued((name, spec) => api().run_model(name, spec)),
  infer_model_spec: (r0, c0, r1, c1, sense) => api().infer_model_spec(r0, c0, r1, c1, sense),
  chart_data: (spec) => api().chart_data(spec),
  model: () => api().model(),
  set_model: queued((text) => api().set_model(text)),
  set_model_backend: queued((backend) => api().set_model_backend(backend)),
  // Returns at once; the run itself is off the queue so the grid stays usable.
  start_solve: queued(() => api().start_solve()),
  solve_status: (offset) => api().solve_status(offset ?? 0),
  cancel_solve: () => api().cancel_solve(),
  model_overlay: () => api().model_overlay(),
  data_items: () => api().data_items(),
  tables: () => api().tables(),
}
