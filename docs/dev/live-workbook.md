# Live workbook: agent tools on the open workbook

Status: built 2026-12-25 for macOS and Linux, as option C with one undo step per tool call and a prompt before each new model. Windows is open. Use: `docs/guide/mcp.md`.

Goal: an agent reads and edits the workbook open in `gridcalc-web`, including unsaved changes, and the user sees each edit and can undo it. Without `--app`, `gridcalc-mcp` works on files, and the app notices an agent's edit only when the user saves.

## Alternatives

| Option | For | Against |
|-|-|-|
| A. Keep files; the app reloads a file that changed | Smallest. No connection to secure. Works for any program. | The agent cannot see unsaved work. A reload drops the undo history. Unsaved edits on both sides still conflict. |
| B. The app serves MCP over HTTP on localhost | No relay process. | Any local user, and web pages through DNS rebinding, can reach the port. Needs a token and origin checks. |
| **C. The app listens on a private local socket; `gridcalc-mcp --app` relays to it** | No port. File permissions limit it to the user. The agent starts it like any stdio server. | A relay process, and a second code path on Windows. |

Recommendation: C. A is a fair stopping point if agent sessions are occasional.

## How it works

```
agent <-- stdio --> gridcalc-mcp --app <-- socket --> gridcalc-web (workbook, lock, undo)
```

**Relay.** An agent starts its servers before the user opens the app. So `gridcalc-mcp --app` answers `initialize` and `tools/list` itself, and forwards only `tools/call`. With no app sharing a workbook, the call returns an error that says how to turn sharing on.

**Socket.** `multiprocessing.connection` from the standard library: a Unix socket in a directory only the user can open, or a named pipe on Windows. It carries `send_bytes` JSON only; `send` and `recv` unpickle, which would let a peer run code. A 200 kB round trip took 0.2 ms.

**Tools.** The same as for files, without `path`, `save_as` and `allow_loss`. `create_workbook` and `check_workbook` are left out. There is no save tool: only the user saves.

**Calculations use a copy.** `describe_workbook`, `read_cells` and `explain_cell` read the workbook itself under the lock, since loading a copy of 100,000 cells takes over a second. For the rest, the app serialises the workbook under its lock, then loads the copy outside it. The copy is kept until the workbook changes. Existing read, what-if and solve tools then run unchanged, and a 120 s model does not freeze the grid.

| Cells (half formulas) | Lock held to serialise | Load the copy | Undo snapshot | Recalculate |
|-|-|-|-|-|
| 2,500 | 3 ms | 19 ms | 1 ms | 8 ms |
| 25,000 | 22 ms | 207 ms | 14 ms | 99 ms |
| 100,000 | 104 ms | 1,209 ms | 65 ms | 598 ms |

Best of three on the development Mac. The copy calculates `RAND` and `NOW` again, so those values differ from the screen.

**Edits use the live workbook**, under the lock:

1. Refuse if the revision the agent names is not the current one, and list the changed cells.
2. Take an undo snapshot.
3. Apply the edit and recalculate.
4. On any failure, roll back to the snapshot.

The revision leaves out the active sheet, over refusing every edit after a tab click. An edit in a workbook with several sheets must name its sheet instead.

The revision is a counter with a random session prefix, raised on every change by either side. `Api._touch` already sees edits, undo and redo; opening a file must raise it too.

## Undo

Each tool call that edits is one undo step. An earlier idea was one step per agent turn, but MCP does not tell a server when a turn starts or ends. An agent panel would know, and could group steps then.

- `undo_edit` undoes only the agent's own last edit, and only if nothing has changed since.
- `UndoManager.save_grid` must also save every sheet's model. `edit_model` changes names, data items and a model together, and today no single entry covers all three.
- History holds 64 entries, shared with the user. A long agent run can push the user's older steps out.

## What the user sees

- **Agent access** in the toolbar: Off, Read, or Edit. It starts Off, and returns to Off when another file is opened.
- While access is on, the client polls the revision twice a second and refreshes when it changes. Polling over pushing from Python, because it needs no call into the window's thread and the browser tests can mock it.
- Cells the agent changed are outlined until the next user edit. The status line names the last call, such as `Agent: 12 cells on Plan`.
- An agent edit does not move the selection, scroll position or active sheet.
- If the agent changes the cell the user is typing in, Enter asks before replacing it. `set_cell` compares the text under the lock.

## Safety

| Risk | Rule |
|-|-|
| Another program connects | Off by default, and the directory is private. A program already running as the user can connect while access is on; it can also edit the user's files. |
| Text in a workbook instructs the agent | The tools reach this workbook only: no paths, no save, no other files. The agent's other tools are outside gridcalc's control. |
| Agent-written model code | The first run of each new model text shows the text and asks. The sandbox limits in `docs/guide/models.md` still apply. |
| Untrusted workbook Python | Follows the app's trust decision. The copy loads only modules the app has loaded, not all the file asks for. |
| PYTHON mode | Cannot be shared: writing a formula would run Python. |
| Two app windows | One may share at a time. The second is told which file is shared. |

## Build order

1. **Undo:** `save_grid` covers models. Useful alone.
2. **`LiveWorkspace`:** the tools over an `Api`, tested in-process with no window or socket.
3. **Socket and relay,** macOS and Linux.
4. **Client:** access control, polling, outlines, the typing conflict, the model prompt.
5. **Windows pipe.**

Done when (all checked 2026-12-25):

- a user edit between an agent's read and write is refused, with the cell listed;
- a failed edit leaves the workbook and undo history as they were;
- Undo after `edit_model` restores cells, names, data items and the model;
- the grid stays usable during a 60 s model run (in the macOS window, 284 cell writes took 0.11 s at most);
- the 12 agent problems are still solved with `--app` (12 of 12 with Claude Sonnet, against the app's `Api` with no window).

## Not verified

- Named pipe permissions on Windows. The pipe may need a key file as well.
- That agents cope with tools that fail until the user turns sharing on.
