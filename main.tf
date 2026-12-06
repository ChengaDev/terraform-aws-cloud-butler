##############################################
# Data sources & locals
##############################################

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  name_prefix = var.name
  # aws_bedrockagentcore_harness's harness_name only allows letters, digits,
  # and underscores (no hyphens), so name_prefix's hyphens are sanitized
  # here. var.name's own validation guarantees a letter-first, <=40-char
  # string, which combined with this satisfies the harness_name pattern.
  harness_name = coalesce(var.bedrock_harness_name, replace(local.name_prefix, "-", "_"))

  # ---- Web search (opt-in, see var.web_search) ----
  web_search_enabled = var.web_search.enabled

  # The harness-side name of the web search tool. The model sees the tool
  # itself as "<target>___WebSearch" (AgentCore Gateway's naming); this is
  # the name allowed_tools selects it by ("@websearch").
  web_search_tool_name = "websearch"

  # Target-level domain filters, applied by the connector to every search and
  # hidden from the model. Requires connector version >= 1.2.0.
  web_search_domain_filter = {
    for k, v in {
      include = var.web_search.include_domains
      exclude = var.web_search.exclude_domains
    } : k => v if length(v) > 0
  }

  # Always sent, as "{}" when there are no filters: CreateGatewayTarget
  # rejects a connector configuration without parameterValues ("Connector
  # configurations must not be empty"), even though the API marks the field
  # optional. Confirmed against the live API; AWS stores and returns the
  # empty object, so "{}" causes no perpetual diff.
  web_search_parameter_values = length(local.web_search_domain_filter) > 0 ? jsonencode({ domainFilter = local.web_search_domain_filter }) : "{}"

  # Prompts live in prompts/*.md rather than inline heredocs, so they can be
  # read and edited as plain text. Variable defaults can't call file(), so
  # the variables default to null and fall back to the module's files here.
  base_system_prompt = coalesce(var.bedrock_agent_instructions, file("${path.module}/prompts/assistant.md"))

  # Appended to the system prompt only when web search is enabled. Citing
  # sources is not just style: AWS's Web Search terms require the source
  # links returned with each result to be shown to end users.
  web_search_instructions = coalesce(var.web_search.instructions, file("${path.module}/prompts/web_search.md"))

  # Always appended, and deliberately not overridable: it explains the date
  # line processor.py prefixes to every user message, so it must stay in
  # step with that code (tests/test_processor.py checks they match) rather
  # than depend on a consumer's custom prompt mentioning it.
  date_context_instructions = file("${path.module}/prompts/date_context.md")

  system_prompt = join("\n\n", compact([
    trimspace(local.base_system_prompt),
    local.web_search_enabled ? trimspace(local.web_search_instructions) : "",
    trimspace(local.date_context_instructions),
  ]))

  # Distinct gateway ARNs referenced by any agentcore_gateway entry in
  # var.tools (plus the module's own web search gateway, when enabled), used
  # to scope the InvokeGatewayTools IAM statement below.
  gateway_tool_arns = distinct(concat(
    [for t in var.tools : t.agentcore_gateway.gateway_arn if t.type == "agentcore_gateway"],
    local.web_search_enabled ? [aws_bedrockagentcore_gateway.web_search[0].gateway_arn] : [],
  ))

  # Every declared tool's harness-side name, web search included.
  declared_tool_names = concat(
    [for t in var.tools : t.name],
    local.web_search_enabled ? [local.web_search_tool_name] : [],
  )

  # Without an explicit allowed_tools, AgentCore exposes its "recommended
  # built-in tool set" — which includes shell and file read/write/edit tools
  # a WhatsApp assistant has no use for. So whenever tools are declared,
  # restrict the model to exactly those ("@<name>" selects a configured
  # tool). Only possible when every declared tool has a name; otherwise, and
  # when no tools are declared at all, this stays null and AWS's default
  # applies, as before this variable existed. var.bedrock_allowed_tools
  # overrides all of this.
  derived_allowed_tools = (
    length(local.declared_tool_names) > 0 && length(compact(local.declared_tool_names)) == length(local.declared_tool_names)
    ? [for n in compact(local.declared_tool_names) : "@${n}"]
    : null
  )
  allowed_tools = var.bedrock_allowed_tools != null ? var.bedrock_allowed_tools : local.derived_allowed_tools

  # Distinct handler Lambda ARNs referenced by any inline_function entry in
  # var.tools, used to scope the InvokeInlineFunctionHandlers IAM statement
  # below (processor calls these directly — inline_function execution is
  # client-side, there's no AWS-native mechanism for the harness to invoke
  # them on its own).
  inline_function_handler_arns = distinct([
    for t in var.tools : t.inline_function.handler_arn if t.type == "inline_function"
  ])

  # Tool name -> handler Lambda ARN, so processor.py knows which Lambda to
  # invoke for a given inline_function tool call. The module has no opinion
  # on what any handler does — this is purely a routing table.
  inline_function_handlers = jsonencode({
    for t in var.tools : t.name => t.inline_function.handler_arn
    if t.type == "inline_function"
  })

  common_tags = merge(
    {
      "Project"   = "terraform-aws-cloud-butler"
      "ManagedBy" = "terraform"
    },
    var.tags
  )
}

##############################################
# Lambda packaging (no external dependencies,
# so a plain zip of the source file is enough)
##############################################

data "archive_file" "receiver" {
  type        = "zip"
  source_file = "${path.module}/lambda/receiver.py"
  output_path = "${path.module}/.build/receiver.zip"
}

data "archive_file" "processor" {
  type        = "zip"
  source_file = "${path.module}/lambda/processor.py"
  output_path = "${path.module}/.build/processor.zip"
}

##############################################
# SSM Parameter Store (SecureString) — secrets
##############################################

resource "aws_ssm_parameter" "whatsapp_token" {
  name        = "/${local.name_prefix}/whatsapp/token"
  description = "Meta WhatsApp Cloud API permanent access token."
  type        = "SecureString"
  value       = var.whatsapp_token
  tags        = local.common_tags
}

resource "aws_ssm_parameter" "whatsapp_verify_token" {
  name        = "/${local.name_prefix}/whatsapp/verify-token"
  description = "Meta webhook verification token."
  type        = "SecureString"
  value       = var.whatsapp_verify_token
  tags        = local.common_tags
}

resource "aws_ssm_parameter" "whatsapp_phone_number_id" {
  name        = "/${local.name_prefix}/whatsapp/phone-number-id"
  description = "Meta WhatsApp Cloud API phone number ID."
  type        = "SecureString"
  value       = var.whatsapp_phone_number_id
  tags        = local.common_tags
}

resource "aws_ssm_parameter" "whatsapp_app_secret" {
  name        = "/${local.name_prefix}/whatsapp/app-secret"
  description = "Meta App Secret, used to verify the X-Hub-Signature-256 header on incoming webhook POSTs."
  type        = "SecureString"
  value       = var.whatsapp_app_secret
  tags        = local.common_tags
}

##############################################
# CloudWatch Log Groups
##############################################

resource "aws_cloudwatch_log_group" "receiver" {
  count             = var.enable_lambda_logging ? 1 : 0
  name              = "/aws/lambda/${local.name_prefix}-receiver"
  retention_in_days = var.log_retention_in_days
  tags              = local.common_tags
}

resource "aws_cloudwatch_log_group" "processor" {
  count             = var.enable_lambda_logging ? 1 : 0
  name              = "/aws/lambda/${local.name_prefix}-processor"
  retention_in_days = var.log_retention_in_days
  tags              = local.common_tags
}

resource "aws_cloudwatch_log_group" "api_gateway" {
  name              = "/aws/apigateway/${local.name_prefix}-webhook"
  retention_in_days = var.log_retention_in_days
  tags              = local.common_tags
}

##############################################
# IAM — Lambda execution roles (least privilege)
##############################################

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---- receiver ----

resource "aws_iam_role" "receiver" {
  name               = "${local.name_prefix}-receiver-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = local.common_tags
}

resource "aws_iam_role_policy_attachment" "receiver_basic_logs" {
  count      = var.enable_lambda_logging ? 1 : 0
  role       = aws_iam_role.receiver.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# receiver may ONLY invoke processor and read the verify token — nothing else.
data "aws_iam_policy_document" "receiver_permissions" {
  statement {
    sid       = "InvokeProcessor"
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.processor.arn]
  }

  statement {
    sid    = "ReadVerifyTokenAndAppSecret"
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
    ]
    resources = [
      aws_ssm_parameter.whatsapp_verify_token.arn,
      aws_ssm_parameter.whatsapp_app_secret.arn,
    ]
  }

  statement {
    sid       = "DecryptSsmSecureStrings"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${data.aws_region.current.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "receiver_permissions" {
  name   = "${local.name_prefix}-receiver-permissions"
  role   = aws_iam_role.receiver.id
  policy = data.aws_iam_policy_document.receiver_permissions.json
}

# ---- processor ----

resource "aws_iam_role" "processor" {
  name               = "${local.name_prefix}-processor-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = local.common_tags
}

resource "aws_iam_role_policy_attachment" "processor_basic_logs" {
  count      = var.enable_lambda_logging ? 1 : 0
  role       = aws_iam_role.processor.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# processor may ONLY invoke the Bedrock AgentCore harness and read the two
# secrets it needs.
data "aws_iam_policy_document" "processor_permissions" {
  statement {
    sid    = "InvokeBedrockHarness"
    effect = "Allow"
    # Both actions are independently required, confirmed by two separate
    # real AccessDeniedExceptions on two separate invocation attempts:
    # granting only InvokeAgentRuntime got denied wanting InvokeHarness,
    # and (previously) granting only InvokeHarness got denied wanting
    # InvokeAgentRuntime. A harness invocation is authorized as two
    # sequential internal checks, not one — the error only ever names
    # whichever check is reached first.
    actions = [
      "bedrock-agentcore:InvokeHarness",
      "bedrock-agentcore:InvokeAgentRuntime",
    ]
    resources = [aws_bedrockagentcore_harness.this.arn]
  }

  statement {
    sid    = "ReadWhatsAppSecrets"
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
    ]
    resources = [
      aws_ssm_parameter.whatsapp_token.arn,
      aws_ssm_parameter.whatsapp_phone_number_id.arn,
    ]
  }

  statement {
    sid       = "DecryptSsmSecureStrings"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${data.aws_region.current.region}.amazonaws.com"]
    }
  }

  # Grants InvokeFunction only when var.tools declares at least one
  # inline_function entry, scoped to exactly the handler ARNs referenced.
  # processor is the one that calls these directly — see var.tools.
  dynamic "statement" {
    for_each = length(local.inline_function_handler_arns) > 0 ? [1] : []
    content {
      sid       = "InvokeInlineFunctionHandlers"
      effect    = "Allow"
      actions   = ["lambda:InvokeFunction"]
      resources = local.inline_function_handler_arns
    }
  }
}

resource "aws_iam_role_policy" "processor_permissions" {
  name   = "${local.name_prefix}-processor-permissions"
  role   = aws_iam_role.processor.id
  policy = data.aws_iam_policy_document.processor_permissions.json
}

##############################################
# Lambda functions
##############################################

resource "aws_lambda_function" "receiver" {
  function_name    = "${local.name_prefix}-receiver"
  role             = aws_iam_role.receiver.arn
  handler          = "receiver.handler"
  runtime          = "python3.12"
  timeout          = var.receiver_timeout
  memory_size      = var.receiver_memory_size
  filename         = data.archive_file.receiver.output_path
  source_code_hash = data.archive_file.receiver.output_base64sha256

  environment {
    variables = {
      PROCESSOR_FUNCTION_NAME = aws_lambda_function.processor.function_name
      VERIFY_TOKEN_PARAM      = aws_ssm_parameter.whatsapp_verify_token.name
      APP_SECRET_PARAM        = aws_ssm_parameter.whatsapp_app_secret.name
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.receiver,
    aws_iam_role_policy_attachment.receiver_basic_logs,
  ]

  tags = local.common_tags
}

resource "aws_lambda_function" "processor" {
  function_name                  = "${local.name_prefix}-processor"
  role                           = aws_iam_role.processor.arn
  handler                        = "processor.handler"
  runtime                        = "python3.12"
  timeout                        = var.processor_timeout
  memory_size                    = var.processor_memory_size
  reserved_concurrent_executions = var.processor_reserved_concurrent_executions
  filename                       = data.archive_file.processor.output_path
  source_code_hash               = data.archive_file.processor.output_base64sha256

  environment {
    variables = {
      BEDROCK_HARNESS_ARN   = aws_bedrockagentcore_harness.this.arn
      WHATSAPP_TOKEN_PARAM  = aws_ssm_parameter.whatsapp_token.name
      PHONE_NUMBER_ID_PARAM = aws_ssm_parameter.whatsapp_phone_number_id.name
      WHATSAPP_API_VERSION  = var.whatsapp_api_version
      ALLOWED_PHONE_NUMBERS = join(",", var.allowed_phone_numbers)
      # Tool name -> handler Lambda ARN, for routing inline_function tool
      # calls. Unused until the tool-call loop lands (see var.tools).
      INLINE_FUNCTION_HANDLERS = local.inline_function_handlers
      # IANA time zone for the "[Current time (...)]" line processor adds
      # to each message. See var.timezone.
      TIMEZONE = var.timezone
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.processor,
    aws_iam_role_policy_attachment.processor_basic_logs,
  ]

  tags = local.common_tags
}

resource "aws_lambda_permission" "apigw_invoke_receiver" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.receiver.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*"
}

##############################################
# API Gateway (HTTP API v2)
##############################################

resource "aws_apigatewayv2_api" "this" {
  name          = "${local.name_prefix}-webhook"
  protocol_type = "HTTP"
  description   = "Public webhook endpoint for the Meta WhatsApp Cloud API."
  tags          = local.common_tags
}

resource "aws_apigatewayv2_integration" "receiver" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.receiver.invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "get_webhook" {
  api_id    = aws_apigatewayv2_api.this.id
  route_key = "GET /webhook"
  target    = "integrations/${aws_apigatewayv2_integration.receiver.id}"
}

resource "aws_apigatewayv2_route" "post_webhook" {
  api_id    = aws_apigatewayv2_api.this.id
  route_key = "POST /webhook"
  target    = "integrations/${aws_apigatewayv2_integration.receiver.id}"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.this.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = var.api_throttling_burst_limit
    throttling_rate_limit  = var.api_throttling_rate_limit
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api_gateway.arn
    format = jsonencode({
      requestId               = "$context.requestId"
      sourceIp                = "$context.identity.sourceIp"
      requestTime             = "$context.requestTime"
      httpMethod              = "$context.httpMethod"
      routeKey                = "$context.routeKey"
      status                  = "$context.status"
      protocol                = "$context.protocol"
      responseLength          = "$context.responseLength"
      integrationErrorMessage = "$context.integrationErrorMessage"
    })
  }

  tags = local.common_tags
}

##############################################
# Bedrock AgentCore
#
# Uses the AgentCore managed harness rather than "Bedrock Agents Classic"
# (aws_bedrockagent_agent/_agent_alias): Classic is closed to any AWS account
# with no prior Bedrock Agents usage as of July 30, 2026, with no exception
# process — see README > Architecture. The harness is the declarative,
# config-based analog AWS recommends instead: a model + a system prompt +
# managed conversation memory, no container/artifact to build.
##############################################

data "aws_iam_policy_document" "bedrock_harness_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }

    # Scoped to the account only, not a specific resource-type ARN: the
    # harness's execution role is assumed on behalf of several internal
    # AgentCore resource types (the harness itself, its managed runtime, its
    # managed memory), and guessing the wrong one here would silently break
    # AssumeRole rather than just being less strict.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "bedrock_harness" {
  name               = "${local.name_prefix}-bedrock-harness-role"
  assume_role_policy = data.aws_iam_policy_document.bedrock_harness_assume_role.json
  tags               = local.common_tags
}

data "aws_iam_policy_document" "bedrock_harness_permissions" {
  statement {
    sid       = "InvokeModel"
    effect    = "Allow"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = ["*"]
  }

  # Managed memory (conversation history) is read and written by the harness
  # itself via these 5 actions (AWS's own documented minimal list for
  # AgentCore Memory). Resource scoping confirmed empirically against a real
  # deployed harness: the managed memory resource's name is
  # "${harness_name}-<10 random chars>", with no "harness_" prefix and no
  # abbreviation of harness_name (contrary to what AWS's docs imply with
  # "<agentNameAbbrv>") — at least for names well under the 40-character cap
  # this module allows. The trailing wildcard absorbs that random suffix.
  statement {
    sid    = "AgentCoreMemoryAccess"
    effect = "Allow"
    actions = [
      "bedrock-agentcore:CreateEvent",
      "bedrock-agentcore:DeleteEvent",
      "bedrock-agentcore:GetEvent",
      "bedrock-agentcore:ListEvents",
      "bedrock-agentcore:RetrieveMemoryRecords",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:bedrock-agentcore:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:memory/${local.harness_name}*"
    ]
  }

  # Anthropic models on Bedrock are delivered through AWS Marketplace under
  # the hood. Without these, InvokeModel fails with an AccessDeniedException
  # naming these two actions specifically, even with Model access already
  # enabled in the Bedrock console.
  statement {
    sid       = "MarketplaceModelSubscription"
    effect    = "Allow"
    actions   = ["aws-marketplace:ViewSubscriptions", "aws-marketplace:Subscribe"]
    resources = ["*"]
  }

  # Grants InvokeGateway only when var.tools declares at least one
  # agentcore_gateway entry, scoped to exactly the gateway ARNs referenced.
  dynamic "statement" {
    for_each = length(local.gateway_tool_arns) > 0 ? [1] : []
    content {
      sid       = "InvokeGatewayTools"
      effect    = "Allow"
      actions   = ["bedrock-agentcore:InvokeGateway"]
      resources = local.gateway_tool_arns
    }
  }
}

resource "aws_iam_role_policy" "bedrock_harness_permissions" {
  name   = "${local.name_prefix}-bedrock-harness-permissions"
  role   = aws_iam_role.bedrock_harness.id
  policy = data.aws_iam_policy_document.bedrock_harness_permissions.json
}

resource "aws_bedrockagentcore_harness" "this" {
  harness_name       = local.harness_name
  execution_role_arn = aws_iam_role.bedrock_harness.arn

  model {
    bedrock_model_config {
      # Recent Claude models require a cross-region inference profile ID
      # (the "us." prefix), not the bare on-demand model ID — see the
      # bedrock_model_id variable description.
      model_id = var.bedrock_model_id
    }
  }

  system_prompt {
    text = local.system_prompt
  }

  # Caps model<->tool rounds per invocation, so one message can't fan out
  # into an unbounded number of (billable) tool calls. See
  # var.bedrock_max_iterations.
  max_iterations = var.bedrock_max_iterations

  # null leaves AWS's default in place; see local.allowed_tools.
  allowed_tools = local.allowed_tools

  # actorId (the sender's phone number, set per-invocation in processor.py)
  # scopes memory per user; this controls how long those memory events are
  # retained before expiring.
  memory {
    managed_memory_configuration {
      event_expiry_duration = var.bedrock_memory_retention_days
    }
  }

  # The module has no opinion on what any declared tool does — only on
  # wiring its declaration and (for agentcore_gateway) the IAM permission to
  # invoke it. See var.tools.
  dynamic "tool" {
    for_each = var.tools
    content {
      name = tool.value.name
      type = tool.value.type

      config {
        dynamic "agentcore_gateway" {
          for_each = tool.value.agentcore_gateway != null ? [tool.value.agentcore_gateway] : []
          content {
            gateway_arn = agentcore_gateway.value.gateway_arn

            dynamic "outbound_auth" {
              for_each = agentcore_gateway.value.outbound_auth != null ? [agentcore_gateway.value.outbound_auth] : []
              content {
                aws_iam = outbound_auth.value.aws_iam
                none    = outbound_auth.value.none

                dynamic "oauth" {
                  for_each = outbound_auth.value.oauth != null ? [outbound_auth.value.oauth] : []
                  content {
                    provider_arn       = oauth.value.provider_arn
                    scopes             = oauth.value.scopes
                    grant_type         = oauth.value.grant_type
                    default_return_url = oauth.value.default_return_url
                    custom_parameters  = oauth.value.custom_parameters
                  }
                }
              }
            }
          }
        }

        dynamic "inline_function" {
          for_each = tool.value.inline_function != null ? [tool.value.inline_function] : []
          content {
            description  = inline_function.value.description
            input_schema = inline_function.value.input_schema
          }
        }
      }
    }
  }

  # The module's own web search tool (var.web_search), kept as a separate
  # dynamic block rather than merged into var.tools so the two lists never
  # have to unify into one object type.
  dynamic "tool" {
    for_each = local.web_search_enabled ? [aws_bedrockagentcore_gateway.web_search[0].gateway_arn] : []
    content {
      name = local.web_search_tool_name
      type = "agentcore_gateway"

      config {
        agentcore_gateway {
          gateway_arn = tool.value

          # SigV4 as the harness execution role, matching the gateway's
          # AWS_IAM inbound authorizer. That role's InvokeGateway permission
          # comes from the InvokeGatewayTools statement (local.gateway_tool_arns).
          outbound_auth {
            aws_iam = true
          }
        }
      }
    }
  }

  tags = local.common_tags

  lifecycle {
    precondition {
      condition     = !(local.web_search_enabled && contains([for t in var.tools : t.name if t.name != null], local.web_search_tool_name))
      error_message = "A var.tools entry is named \"websearch\", which collides with the module's built-in web search tool. Rename it, or disable web_search."
    }
  }

  depends_on = [aws_iam_role_policy.bedrock_harness_permissions]
}

##############################################
# Web search (opt-in, var.web_search.enabled)
#
# AWS's managed Web Search connector (Amazon-operated index, queries never
# leave AWS), exposed to the harness through an AgentCore Gateway. Billed
# per query after a monthly free tier — see README > AWS cost analysis.
#
#   harness --(SigV4, harness role: InvokeGateway)--> gateway
#   gateway --(gateway role: InvokeWebSearch)--> web-search connector
##############################################

data "aws_iam_policy_document" "web_search_gateway_assume_role" {
  count = local.web_search_enabled ? 1 : 0

  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }

    # Unlike the harness role (assumed on behalf of several internal
    # resource types), this role is only ever assumed by a gateway, so it
    # can be pinned to this account's gateways.
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:bedrock-agentcore:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:gateway/*"]
    }
  }
}

resource "aws_iam_role" "web_search_gateway" {
  count = local.web_search_enabled ? 1 : 0

  name               = "${local.name_prefix}-websearch-gateway-role"
  assume_role_policy = data.aws_iam_policy_document.web_search_gateway_assume_role[0].json
  tags               = local.common_tags
}

# The gateway may ONLY call the web search connector. The account field of
# the tool ARN is the literal "aws" (an AWS-owned tool), not an account ID.
data "aws_iam_policy_document" "web_search_gateway_permissions" {
  count = local.web_search_enabled ? 1 : 0

  statement {
    sid       = "InvokeWebSearch"
    effect    = "Allow"
    actions   = ["bedrock-agentcore:InvokeWebSearch"]
    resources = ["arn:${data.aws_partition.current.partition}:bedrock-agentcore:${data.aws_region.current.region}:aws:tool/web-search.v1"]
  }
}

resource "aws_iam_role_policy" "web_search_gateway_permissions" {
  count = local.web_search_enabled ? 1 : 0

  name   = "${local.name_prefix}-websearch-gateway-permissions"
  role   = aws_iam_role.web_search_gateway[0].id
  policy = data.aws_iam_policy_document.web_search_gateway_permissions[0].json
}

resource "aws_bedrockagentcore_gateway" "web_search" {
  count = local.web_search_enabled ? 1 : 0

  name        = "${local.name_prefix}-websearch"
  description = "Web search for the ${local.name_prefix} assistant's AgentCore harness."
  role_arn    = aws_iam_role.web_search_gateway[0].arn

  # AWS_IAM inbound auth: only SigV4-signed callers with InvokeGateway on
  # this gateway (i.e. the harness execution role) can use it.
  protocol_type   = "MCP"
  authorizer_type = "AWS_IAM"

  tags = local.common_tags

  depends_on = [aws_iam_role_policy.web_search_gateway_permissions]
}

resource "aws_bedrockagentcore_gateway_target" "web_search" {
  count = local.web_search_enabled ? 1 : 0

  name               = "web-search"
  gateway_identifier = aws_bedrockagentcore_gateway.web_search[0].gateway_id
  description        = "AWS-managed Web Search connector."

  credential_provider_configuration {
    gateway_iam_role {}
  }

  target_configuration {
    mcp {
      connector {
        # Pinned: a target keeps its pinned version even when AWS changes
        # the connector's default, so upgrades are a deliberate change here.
        source {
          connector_id = "web-search"
          version      = var.web_search.connector_version
        }

        configuration {
          name             = "WebSearch"
          parameter_values = local.web_search_parameter_values
        }
      }
    }
  }
}
