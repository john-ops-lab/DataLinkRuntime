# DLR（DataLinkRuntime）Product Definition

> This guide starts with the default single-host Compose deployment. v0.9.0 adds [remote Workers and pool routing](worker-pool-routing.md) and [separately configured dual Control and HA infrastructure](releases/v0.9.0.md). The fixed-node and ACK examples below describe the default v3 path.

## 1. Product Positioning

DLR is a lightweight data adapter runtime platform for data collection, receiving,
parsing, transformation and output for CMDB and other systems.

Core goals:

- Run the default services with Docker Compose on one compatible host.
- Adapter creation, editing, saving, running, stopping, Clone upgrade and
  troubleshooting all happen in the browser;
- Python, JavaScript, TypeScript, Java and Go share the input, output and logging model.
- The AI Assistant only produces Candidate changes; saving and running are always
  explicit administrator actions;
- It must not grow into a workflow engine, a low-code platform or a generic plugin
  platform.

## 2. Core Objects

| Object | Current definition |
|--------|--------------------|
| Adapter | An independent data processing unit of type Task or Webhook |
| Revision | The immutable code, dependency and run-parameter snapshot produced by each save; an internal audit fact |
| Execution | One logical run, fixing input, Revision, target Worker, backend, generation, state and result |
| Attempt / Slot | One physical RabbitMQ execution attempt and the per-Adapter `Slot 0` concurrency authority |
| Worker | The node that runs user code, selected by language, protocol and isolation capability |
| Credential | An encrypted credential; the browser never receives its true value |

Users only perform “Save”. The system creates an immutable Revision in the background
and pins later runs to the latest saved content.

### 2.1 Template Gallery and Recipe Instantiation

Template Gallery offers 5 themes and 17 scenarios. The default All tab searches across categories; vendor, type, protocol, and language filters narrow the results. Vendor templates use vendor logos. Each scenario lists the languages it supports.

```text
Template Gallery → choose a scenario and language → name and copy → edit the new Adapter → check or change configuration → save → run
```

Copying creates an independent Adapter and opens its code and dependencies as an editor draft. Saving creates the first version. The copy has no template association and is unaffected by later template updates. Choose a Worker, prepare dependencies, and bind credentials through the ordinary Adapter workflow before running.

Most templates need no input: editable settings live together at the top of the code with explanatory comments. Passwords and Tokens are read from credentials; comments identify the required credential and binding names. Input examples appear only for files, Webhooks, or tasks requiring per-run values. Short result examples explain the output. Details show purpose, usage, language, code, and dependencies; parameter rules and execution-mode configuration belong in code comments.

## 3. Adapter Types

### 3.1 Task Adapter

Task supports two run modes:

- Manual run: `Run Once` / `Stop Running`;
- Scheduled run: configure Cron, Timezone and Input, use `Enable Schedule` /
  `Disable Schedule`, and optionally `Run Once Now`.

The page information architecture is fixed as:

```text
Edit
Run Settings
Execution History
```

### 3.2 Webhook Adapter

Webhook is served by Control through one unified entry:

```text
POST /api/hooks/{public_id}
Authorization: Bearer <token>
```

Users configure a readable path, a Token Credential and the run node, and use
`Start Receiving` / `Stop Receiving`. After validation the request asynchronously
creates an Execution. The default response mode returns `202 + execution_id` immediately;
“Return after completion” waits for the JSON output or execution error. Its independent wait
limit is 1–300 seconds (default 30); a response timeout does not cancel the execution.
See the [response contract and validation example](../integrations/webhook-response.md).
The RabbitMQ backend may keep
multiple immutable `queued/retry_wait` Executions, while one Adapter still has only
one active Attempt.

The page information architecture is fixed as:

```text
Edit
Run Settings
Call History
```

Webhook, Task, and Schedule terminal Executions are cleaned in retryable batches
using deployment-configured age and per-Adapter count limits. `queued`, `retry_wait`, and
`running` rows are never removed by retention. See
`docs/deployment/platform-logs.md` for defaults and platform-log rotation.

### 3.3 Batch actions in the catalog

Select adapters, select the current visible list, clear the selection, and start or stop up to 100 items per batch. Each item shows its actual action and independent result: schedules toggle dispatch, Webhooks and event triggers toggle intake, and manual tasks run once or cancel executions fixed during preparation. Actions use saved configuration without submitting or discarding editor drafts; accepted messages and existing executions follow their original rules. Create a new operation after a configuration conflict, and query the original operation when its result is unconfirmed. See [batch operations](adapter-batch-operations.md).

## 4. Saving and the Run Node

- Saving code creates a revision. Input, credential bindings and run settings are saved separately.
- On the first save of a new Task, the editor can select a single compatible Worker automatically. Choose a node when several qualify. A Webhook can save code before the node and token checks at activation.
- A stopped adapter can bind a fixed Worker or a pool revision. Pool routing requires reserved placement. Rebind after cloning or importing when prompted.
- An automatic retry keeps the accepted route. See [route provenance](worker-pool-routing.md) for the difference between replay with the original or the current configuration.

## 5. Unified Run Lock

Execution permits bounded queueing, while database `Slot 0` binds at most one
active Attempt. Task manual runs, Schedule, and Webhook share the same Admission,
snapshot, and Slot rules.

When a Schedule/Webhook entry is enabled or an active Attempt exists, the following are forbidden:

- changing code, dependencies, run parameters or Credential bindings;
- changing the Worker, Task run mode, Cron, Webhook path or Token;
- saving and deleting the Adapter.

A plain `queued/retry_wait` Execution already owns an immutable snapshot and does not
by itself lock the current InputConfig; later saves affect only new Executions. Name
and description remain editable. The frontend must explain the disabled reason; the
backend keeps the stable 409 error as the final gate.

## 6. Live Logs and History

All trigger modes reuse the Execution SSE and the same watcher:

- Task shows the bottom live log automatically after clicking Run;
- When a Schedule Execution starts, the UI hints and follows that log without
  switching away from the history detail the user is viewing;
- Webhook shows “Waiting for Webhook request…” once enabled, and automatically tracks
  the Execution created by a real request;
- The log workspace supports bottom, fullscreen and restore-to-bottom modes;
- After an Execution reaches a terminal state, full details remain available from
  Execution History or Call History.

## 7. Clone Upgrade

Upgrading while running uses Clone:

```text
Copy Adapter
→ select the run route, then modify and save the new Adapter
→ optional verification
→ stop the old Adapter
→ run the new Adapter
→ delete the old Adapter after verification
```

Clone copies language, code, dependencies, run parameters, Credential references,
and trigger configuration. The new Adapter starts stopped with no Execution history.
Whether the source uses a fixed Worker or a Pool, explicitly bind the copy before use.

A Webhook Clone may use the same path as its source Adapter, but only one of them can
receive at a time, so the external URL can stay unchanged while an operator stops the
old one and starts the new one.

## 8. Deletion

The user action is always “Delete Adapter”. A running Adapter must be stopped first;
after a successful delete the Adapter disappears from the active Catalog. The backend
keeps a soft-delete fact as the boundary for a future, independently designed recycle
bin, but the current product offers no recycle bin entry.

## 9. Runtime Contract

Each invocation receives the runtime context and input, then returns the adapter output. Entry points are case-sensitive.

| Language | Entry point |
| --- | --- |
| Python | `def handle(context, input)` |
| JavaScript | `export async function handle(context, input)` |
| TypeScript | `export function handle(context: Context, input: unknown)` |
| Java | `handle(Context context, Object input)` on the `Adapter` class |
| Go | `func Handle(ctx *Context, input any) (any, error)` |

Python, JavaScript, TypeScript and Java expose non-sensitive parameters through `context.config`, bound credentials through `context.secrets.get(key)` and live logging through `context.logger`. Go uses `ctx.Config`, `ctx.Secrets.Get(key)` and `ctx.Logger`, respectively.

The sole execution path uses `queued / running / retry_wait / dead_letter` and the
existing terminal states. The default v3 Worker ACKs after the durable Control Claim commits and
its private journal is atomically persisted, then enters the resource Sandbox. A
post-ACK crash is recovered through Attempt Lease/Fencing and a new generation, not
by relying on the original message redelivery. Adapter side effects against external
systems still need business idempotency keys.

The Task Starter Code logs “Task started / Task finished” and the Webhook Starter
Code logs “Webhook request received / Webhook request processed” (in `zh-CN`:
“任务开始 / 任务结束” and “收到 Webhook 请求 / 处理完 Webhook 请求”). When a new
Adapter is created, the Starter Code comments and example platform logs follow the
current system language (`zh-CN` Chinese / `en` English); existing Adapter code is
never rewritten by a language switch and no new Revision is created.

## 10. AI Assistant Boundaries

The AI Assistant can read the current Working Copy and minimal non-sensitive context,
return a complete Candidate and provide a Diff. One-request attachments support PDF,
DOCX, XLS, XLSX, text, code, and supported images. Spreadsheet extraction is bounded
and in-memory; it never evaluates formulas, macros, or external links. Current Managed
Input contributes only ordered safe labels and language-specific file access guidance.
Worker code uses `context.input_files` (Python), `context.inputFiles` (JavaScript, TypeScript and Java)
or `ctx.InputFiles` (Go). The assistant never reads the stored Blob and
must not claim to know content that was not separately attached. Apply only updates
the browser Working Copy; it does not save, run, or modify Credential true values or
run state.

AI conversation text is held only in the current page memory for debugging the current Adapter Working Copy. Closing and reopening the same panel keeps temporary messages; refreshing, remounting, or changing account/Adapter clears messages and Candidates. Saved conversations and historical restoration are unavailable. Each turn includes bounded recent messages; attachments, snippets and tools keep their request boundaries. Retry and regeneration reuse the frozen round request. Candidate changes still require explicit Diff review and Apply, without automatic save or execution.

The composer keeps only attachment and send actions. Composer text uses the same font size and line height as conversation text. The header **Usage guide** button directly explains attachment limits and model capabilities, temporary chat and manual review. Details open independently without squeezing the composer. Code proposals support a read-only preview; Apply still requires Diff review. By default, all generated, modified, repaired, regenerated and attachment-driven code proposals must contain sufficient comments in the server-configured system language (Chinese or English), regardless of the request language.

## 11. Security Principles

- Adapter code must not hard-code passwords, Tokens or private keys;
- Credential true values are never returned to the browser, written to logs, or put
  into AI Prompts;
- Webhook Bearer Tokens are compared in constant time;
- Runtime logs are redacted against the injected Secret set;
- DLR remains a trusted-administrator code model. The Linux cgroup v2 Sandbox bounds
  resources and processes but is not a security boundary for untrusted tenants;
- the default single-node RabbitMQ deployment is not HA; Quorum Queue durability is
  not a substitute for multi-node disaster tolerance.

## 12. System Language and Display Names

The “Language” entry in System Settings is a deployment-level system language,
default `zh-CN`, switchable to `en`:

- It is changed by an administrator and persisted as the authenticated authority;
  the Console and built-in Ant Design copy follow it. Unauthenticated login uses a
  separate browser preference (first visit defaults to `zh-CN`) and restores the
  system language immediately after authentication;
- A new Execution captures the system language at creation time and keeps it fixed
  for its whole lifecycle, regardless of later switches;
- Stable backend errors keep `error code + structured params` as the machine
  contract; the frontend localizes the display per the current language, keeping the
  existing message as a compatible fallback;
- System preset content (package sources, Credential types, etc.) shows localized
  names per language while internal codes / IDs stay unchanged; business logic never
  depends on display names;
- User-created Adapter names, descriptions, Credential names, etc. are never
  auto-translated;
- A language switch never modifies existing code, never creates a new Revision, and
  never rewrites historical Execution logs in bulk.

## 13. Explicitly Not Implemented

No Adapter chaining, DAG, URL takeover, resident Adapter,
RBAC, AI auto-execution loop, generic plugin framework, unified Sink, user-level
language preference, machine translation of user content, a third UI language. Reliable Runtime retry is a bounded recovery contract for one
Execution, not general workflow orchestration.

## 14. Current Completion Criteria

A technical user who does not know the internal Revision implementation can complete
the following without consulting the docs:

```text
Task / Webhook creation
→ edit and save
→ choose a run node
→ run or start receiving
→ view live logs and history
→ stop
→ Clone upgrade
→ delete the old Adapter
```

Alternatively, start from a Recipe:

```text
choose a scenario and language in Template Gallery
→ name and copy it
→ edit the independent Adapter immediately
→ configure Worker / Dependency / Input / Credential / Endpoint
→ check code settings, save, and run
```

## 15. Reliable Runtime Operational Boundary

- Fresh installations use only RabbitMQ, Attempt/Slot, and the Linux resource Sandbox.
  There is no legacy mode, canary switch, protocol selector, or manual Cutover attestation.
- Workers must pass real private-cgroup-namespace and delegated cgroup v2 capability
  checks. Incomplete isolation prevents execution and appears in system status.
- Run `alembic upgrade head` against an empty database. Online migration of old runtime
  data and old-binary rollback are unsupported; test-version rollback uses a clean
  environment matching that version, not schema downgrade.
- See [Sandbox deployment](issue130-sandbox-deployment.md) for current installation,
  host preparation, and diagnostics. [Old migration notes](issue130-reliable-runtime-migrations.md)
  are historical records, not fresh-install instructions.


### Null characters in Task JSON input saves

When saving JSON input, DLR first parses JSON and then recursively removes actual U+0000 characters from string values and object keys. The page reports the removed count and displays the actual value returned by the server. Literal `\\u0000` text, line breaks, tabs, other Unicode characters, and all JSON types remain unchanged. If normalized keys collide, saving returns a locatable field conflict; the draft is preserved and the current input and revision remain unchanged.

The direct InputConfig API, compatibility Schedule writes, and Adapter imports share this rule. Current input and the Schedule compatibility mirror are updated consistently in the existing transaction. `PUT /api/adapters/{id}/input-config` returns `removed_null_characters`; `GET` defaults to 0. Counts are not persisted. JSON requests may include a nonnegative integer `original_json_size_bytes`, declaring the compact UTF-8 size before client normalization. This declaration can only increase the size checked by the server; without it, the actual submitted value is still checked, and declaring a smaller size cannot relax the limit. Only the JSON branch accepts this field.

This behavior is limited to Task input saves: it does not change JSONB columns, clean historical data, or alter Webhook, code, credential, log, or execution-output contracts.
