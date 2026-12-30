# Built-in agent

Status: built 2026-12-25. `gridcalc/agent.py` is the loop, `gridcalc/agentsdk.py` its OpenAI and Anthropic clients, `gridcalc/acp.py` the client for outside agents, `gridcalc/ask.py` the conversation both panels poll. User guide: `docs/guide/ask.md`.

Goal: a user without a coding agent can ask for a sheet or a model in the app.

`Agent` talks to OpenRouter, OpenAI, Anthropic or a local OpenAI-compatible server. Its only tools are a `Workspace`'s. The workbook text the tools return goes to the chosen provider.

## Why not something existing

| Option | Against |
|-|-|
| `scripts/agent.py` of [myra](https://github.com/shakfu/myra), as a program | Always offers `shell` and file tools, so text in a workbook could direct them. `--permissions read-only` refuses every gridcalc tool. It does not pass on the server's instructions. |
| The same file, imported | Stop needs the main thread, which the window holds. State is per module. Needs Python 3.11 and Unix. |
| An ACP client alone | The external agent keeps its own shell and file tools, and the user must have one. Built beside the loop, as the `acp` provider ([below](#acp)). |

The loop follows myra's, with these differences:

- **Stop** shuts the socket down from another thread, so it does not wait for the server. Against OpenRouter it took 3 ms or less. On Windows a shutdown does not wake the reader, so the socket is closed as well. Only there: on macOS a close right after the shutdown can lose the wake-up.
- **A failed or stopped turn keeps its finished tool calls** in the history. The workbook keeps their edits, so the agent must remember them.
- **Several edits in one reply** may name the same revision. Each is moved to the revision the previous one made. An edit by the user in between is still refused.
- **Dropped tool output** is left out of requests only; the history keeps it. If the newest result alone is too long, it is replaced by a request to ask for less.
- **A reply is capped at 32,000 tokens on OpenRouter**, which reserves credit for the most a reply can cost.

## Which models can use it

The 12 optimisation problems on an open workbook, once each, 240 s limit, through OpenRouter. A problem is solved if the agent reports the optimum.

| Model | Solved | Cost of 12 | Notes |
|-|-|-|-|
| `anthropic/claude-sonnet-5.6` | 12 | $0.53 | |
| `anthropic/claude-haiku-5.5` | 12 | $0.05 | |
| `openai/gpt-5.6-luna` | 11 | $0.07 | Problem 12 wrong twice. |
| `qwen/qwen3.8-27b` | 11 | $0.61 | Two runs: 1, 3, 9, 11 and 12 are from the second. Slow; one reply hit the token cap. |
| `qwen/qwen3.5-9b` | 4 | $0.42 | Five runs hit the time limit. |
| `google/gemma-4-26b-a4b-it` | 2 | $0.35 | Four runs looped to the 100-call cap. |
| `openai/gpt-oss-20b` | 1 | $0.02 | Often answered without building a model. |

Haiku and Sonnet ran on the final loop. The others ran mostly before the change for several edits in one reply. One run each does not separate models that are close.

## OpenAI and Anthropic

Each needs its package. Without it the panel gives the `pip install` line, over a fallback to chat completions with the same key:

- **OpenAI** does not offer function calling there on its larger current models ([reasoning guide](https://developers.openai.com/api/docs/guides/reasoning)). On `gpt-6-luna` it needs reasoning turned off ([model page](https://developers.openai.com/api/docs/models/gpt-6-luna)).
- **Anthropic** has no prompt caching there and offers it for testing ([OpenAI SDK compatibility](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk)). A turn resends the history with each call, so caching decides its cost.

Choices:

- **The history is kept in one form**, chat completions messages, with the vendor's own items beside them. Those carry the model's reasoning, which is refused once the text before it changes. Where tool output was dropped they are therefore left out.
- **OpenAI requests are not stored** (`store=False`).
- **The base URL is always passed.** The packages otherwise read it from the environment, and the panel would name the wrong receiver.
- **The loop retries, not the package**, so Stop ends the wait too.

Checked against both vendors' own endpoints on 2026-12-26, with each default model on one model problem and a follow-up: right optimum, over 80% of input cached, Stop within 25 ms.

## ACP

gridcalc is the client of [protocol version 1](https://agentclientprotocol.com). It starts `agent_command` and speaks JSON-RPC over its stdin and stdout.

- **Tools.** The agent gets `gridcalc-mcp --app` as an MCP server on a socket in a private folder, so it reaches this conversation only, in either app. The server is named `gridcalc-ask`, since the user's agent may already have a `gridcalc`.
- **No file or terminal service is offered.** Both are optional, and the agent has its own.
- **The agent's own tools are not limited.** opencode, and Claude in its `auto` and `default` modes, ran a shell command without a request reaching gridcalc. The panel therefore warns before the first message.
- **Requests for permission** are shown, with "once" and "refuse" only: "always" would outlast the user's attention to one conversation. Requests for gridcalc's own tools are allowed, since each has its own check.
- **gridcalc lists its tool calls from its own side.** opencode wraps MCP calls in a tool, `execute`, that is hidden when it calls nothing else.
- **Calls outside a running turn are refused**, so a stopped agent cannot go on editing.
- **Stop** sends `session/cancel` and kills the process group after 5 s.

Checked with opencode 2.6.7 and claude-agent-acp 0.119.2. Claude's requests for gridcalc's tools were seen and allowed. A request that reaches the user has come only from the scripted agent in `tests/acp_agent.py`.

## Building a sheet from scratch

Ten requests on a blank workbook, such as a budget, a loan schedule and an invoice, once each with `claude-haiku-5-5` on 2026-12-26. Each was checked as built and after two changes of its inputs against an independent calculation.

| | Before | After |
|-|-|-|
| Correct in all three checks | 10 | 10 |
| Sheets with bold headings | 0 | 10 |
| Sheets with number formats | 2 | 10 |
| Sheets with fitted columns | 0 | 10 |
| Tool calls | 87 | 163 |

"After" adds the `STYLE` text in `gridcalc/mcptools.py` to the instructions, and the `colwidth` command. The requests named the input cells, which may have helped the layout. ACP agents get the same text, but these requests were not run with one.

## The panels

- **One `Session` for both frontends.** It runs the turn on a worker thread and holds the transcript. A frontend polls it, because Python cannot call the page off the window's thread, and curses is not thread-safe.
- **The terminal has no lock of its own.** Its thread takes the agent's lock at the first `:ask` and lets it go only while the main loop or the panel waits for a key. An edit therefore never lands inside a command, at the cost that the agent waits while a prompt is open.
- **`Grid.changes`** counts edits, for the revision in the terminal. The desktop app counts its own.
- **One undo step per turn.** Each edit is a full snapshot, so the second of two adjacent ones can be dropped. The latest is kept apart until the next edit, so `undo_edit` can take back one call; the stack never holds more than two per turn, or a long turn would push out the user's history.
- **Stop** is polled by the running model, not sent to it, so a stop before the child starts is not lost.
- **Repeated calls:** the model is told at three identical calls and stopped at five. An edit clears the count of reads.
- **The provider and models chosen in a panel are saved in a state file**, over writing to `gridcalc.toml`, since rewriting that would lose its comments. The file records the config's provider and model, so a later edit to them wins over the saved choice. `agent_url` is dropped for any other provider: its key would go to that address.
- **Settings are user-only.** A `gridcalc.toml` in a downloaded directory could otherwise send the key and the workbook to its author.

Not done:

- `http.client`, used for OpenRouter and local servers, ignores `HTTPS_PROXY`. The OpenAI and Anthropic packages read it.
- `acp` on Windows.
- Stop waits for a tool other than a model, such as `run_cases` or `solve`.
- Conversations are not saved, and replies are shown as plain text.
