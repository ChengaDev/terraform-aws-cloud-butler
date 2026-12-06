# Changelog

All notable changes to this module are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versioning
follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- A `tools` variable on the harness, supporting `agentcore_gateway`
  (server-side, executed by AgentCore Gateway) and `inline_function`
  (client-side, executed by `processor`) tool declarations. The module has
  no opinion on what a tool does — only on wiring its declaration and
  granting the IAM permission to invoke it:
  `bedrock-agentcore:InvokeGateway` on `agentcore_gateway`'s `gateway_arn`,
  or `lambda:InvokeFunction` on `inline_function`'s `handler_arn`. Each
  statement is scoped to exactly the ARNs referenced and added only when at
  least one tool of that type is declared. `inline_function`'s actual
  handler logic lives entirely in the Lambda at `handler_arn`, defined
  outside this module; `processor` is only given a routing table (tool name
  -> `handler_arn`, via the `INLINE_FUNCTION_HANDLERS` environment
  variable) to forward the call to.
- A tool-call loop in `processor.py`: when `invoke_harness` comes back with
  `stopReason: tool_use`, `processor` synchronously invokes the
  `inline_function` handler registered in `INLINE_FUNCTION_HANDLERS`
  (`lambda:InvokeFunction`, `InvocationType=RequestResponse`), sends the
  result back to `invoke_harness` as a `toolResult` alongside the
  assistant's `toolUse` message, and repeats until a final text response or
  a 5-iteration cap. `agentcore_gateway` tools need no client-side handling
  — AgentCore executes those server-side inside a single `invoke_harness`
  call. No real tool handlers are wired up by this module; that's left to
  the module's consumer, same as `handler_arn` itself. Consumers deploying
  this should give `processor_timeout` headroom, since a tool round trip
  now chains a second Lambda's cold start + execution onto `processor`'s
  own execution time.
- Opt-in web search (`web_search` variable), backed by AWS's managed
  AgentCore Web Search connector. When enabled, the module creates an
  AgentCore Gateway (MCP, `AWS_IAM` inbound auth) with a `web-search`
  connector target pinned to version `1.3.0`, a gateway IAM role trusted
  only by this account's gateways and allowed only
  `bedrock-agentcore:InvokeWebSearch` on `tool/web-search.v1`, and attaches
  the gateway to the harness as a tool named `websearch`. Optional
  target-level domain allow/deny lists. Appends a "when to search, and
  always cite sources" paragraph to the system prompt (overridable via
  `web_search.instructions`). Off by default. Free for the first 5,000
  queries per account per month, then $7.00 per 1,000.
- `timezone` (default `"UTC"`): IANA time zone for the time line
  `processor` adds to each message.
- `bedrock_max_iterations` (default `5`): caps the harness's agent loop per
  message, bounding how many billable tool calls one message can trigger.
- `bedrock_allowed_tools` (default `null`): explicit override for the
  harness's `allowed_tools`.
- `web_search_gateway_arn` and `web_search_gateway_id` outputs.

### Changed

- The default prompts moved from inline heredocs into `prompts/assistant.md`
  (system prompt) and `prompts/web_search.md` (web search guidance), read
  with `file()`. `bedrock_agent_instructions` now defaults to `null`, which
  means "use `prompts/assistant.md`".
- The default system prompt was revised: reply in the user's language; use
  WhatsApp's own formatting (`*bold*`, `_italic_`, `- ` lists) rather than
  banning it outright, while still avoiding Markdown headers, `**`, tables
  and `[text](url)` links; say "I don't know" rather than invent; and never
  promise to act later (reminders, follow-ups) unless a tool can do it.
  Existing deployments using the default get an in-place update of the
  harness's system prompt.
- A fixed note (`prompts/date_context.md`) is now always appended to the
  system prompt, including custom ones, explaining the time line `processor`
  adds to each message so the model uses it without repeating it.
- `processor` now prefixes each user message with the current local date,
  time and weekday (`[Current time (Asia/Jerusalem): 2026-12-06 00:54, Sunday]`),
  so time-relative questions and the searches they trigger aren't anchored
  to the model's training cutoff. The time zone comes from the new
  `timezone` variable (default `UTC`); without it, "tomorrow" asked just
  after local midnight resolved to the wrong day. If the zone can't be
  loaded in the Lambda environment, `processor` falls back to UTC, labelled
  as such, and logs a warning. The prefix is stored in the harness's
  managed memory along with the message.
- `processor` now takes only the **last** assistant message of a harness
  stream as the reply. When the model calls a server-side (gateway) tool
  such as web search, the harness streams the whole exchange in one
  response; previously, lead-in text such as "Let me search..." was glued
  onto the answer, and the already-executed gateway tool call was also
  returned as if it still needed executing.
- The harness's `max_iterations` is now set explicitly (default `5`, via
  `bedrock_max_iterations`) instead of inheriting AWS's default of `75`.
  An in-place update on existing deployments.
- Whenever any tool is declared (`tools` or `web_search`), the harness's
  `allowed_tools` is restricted to exactly those tools (`"@<name>"` each),
  instead of AWS's default, which also exposes built-in shell and file
  read/write/edit tools. Requires every declared tool to have a `name`;
  otherwise AWS's default still applies. With no tools declared, behavior
  is unchanged.
- The AWS provider requirement is now `>= 6.63, < 7.0` (was `~> 6.0`):
  6.63 added `aws_bedrockagentcore_gateway_target`'s `mcp.connector` block.

- Narrowed the harness execution role's `AgentCoreMemoryAccess` IAM
  statement from `bedrock-agentcore:*` on `*` to the 5 actions AWS
  documents as the minimal set for managed memory
  (`CreateEvent`/`DeleteEvent`/`GetEvent`/`ListEvents`/`RetrieveMemoryRecords`),
  scoped to `memory/${harness_name}*`. Confirmed empirically against a real
  deployed harness that the managed memory resource's name is
  `${harness_name}-<10 random chars>`, with no `harness_` prefix and no
  abbreviation of `harness_name` — for names well under this module's
  40-character cap.

## [1.0.0]

Initial public release. Deployed and confirmed working end to end against
a real AWS account and a real WhatsApp conversation — including a full
`terraform destroy` → `apply` cycle — before being tagged.

### Added

- Decoupled async `receiver`/`processor` Lambda pattern behind an HTTP API
  v2 webhook, so Meta never sees a slow response or retries a delivery
  while the assistant is generating a reply.
- Amazon Bedrock AgentCore integration (a managed harness: model + system
  prompt + per-user managed conversation memory), chosen over "Bedrock
  Agents Classic" because Classic is closed to any AWS account with no
  prior usage as of July 30, 2026, with no exception process — see
  README > Architecture.
- Every webhook POST authenticated via `X-Hub-Signature-256`
  (HMAC-SHA256, constant-time comparison) before it can trigger a model
  invocation or reach `processor` at all.
- A phone-number allow-list, enforced fail-closed (an empty or malformed
  list drops every sender, never allows everyone).
- Every text message in a batched webhook payload processed and isolated
  independently, so one failure can't block or duplicate the others.
- Cost/abuse bounded by default: `processor_reserved_concurrent_executions`
  and API Gateway request throttling, both configurable.
- Least-privilege IAM per Lambda role; secrets in SSM `SecureString`
  parameters, never in plain environment variables or Terraform state
  outputs.
- Zero third-party Python dependencies in either deployed Lambda —
  `boto3` and the standard library only, packaged as a plain zip with no
  build step, no layer, no Docker image.
- A runnable example (`examples/complete`) and a full unit test suite for
  both Lambda handlers (`tests/`, all AWS calls mocked).
- `AGENTS.md` / `CLAUDE.md` for AI coding agents working on this repo;
  `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, issue/PR
  templates, and CI (GitHub Actions) running `terraform fmt`/`validate`,
  a `terraform-docs` drift check, and the Python test suite.

### Notes on things that only show up with real usage

- Recent Claude models require a cross-region inference profile ID (the
  `us.` prefix) rather than a bare on-demand model ID, and model
  lifecycles change over time — check Bedrock's Model catalog if
  invocation fails with a lifecycle-related error.
- Anthropic models on Bedrock need two account-level steps beyond
  enabling Model access: Anthropic's one-time use-case-details form, and
  AWS Marketplace subscription permissions on the invoking role (this
  module's IAM policy already grants the latter).
- After a Meta app is set up, two more one-time steps are required before
  it receives any real webhook traffic at all: the app must be
  **published** (an unpublished app silently drops all real data, even
  from its own developers), and it must be **subscribed to the WhatsApp
  Business Account's webhook events** via `POST /{waba-id}/subscribed_apps`
  — a WABA can default to being subscribed to a different app entirely,
  in which case Meta receives messages fine but never forwards them, with
  no error anywhere to point at. Both are documented in the README's
  setup guide.
- `terraform destroy` works cleanly, but immediately recreating a harness
  with the same name can hit a transient `CreateMemory: Memory with name
  <name> already exists` error — the harness's managed-memory resource
  takes about a minute longer to finish deleting than the harness itself
  reports. Self-resolves by waiting and retrying `apply`.
