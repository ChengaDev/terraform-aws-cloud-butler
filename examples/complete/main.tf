terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile
}

##############################################
# add_numbers — an example inline_function tool.
#
# Assumes a Lambda implementing the actual "add two numbers" logic already
# exists elsewhere (its own Terraform, a separate repo, whatever) — this
# module never builds or owns that logic, only its ARN. See var.tools.
##############################################

data "aws_lambda_function" "add_numbers" {
  function_name = "add-numbers"
}

module "whatsapp_assistant" {
  source = "../.."

  name = var.name

  whatsapp_token           = var.whatsapp_token
  whatsapp_verify_token    = var.whatsapp_verify_token
  whatsapp_phone_number_id = var.whatsapp_phone_number_id
  whatsapp_app_secret      = var.whatsapp_app_secret
  allowed_phone_numbers    = var.allowed_phone_numbers

  bedrock_model_id = var.bedrock_model_id

  # AWS-managed web search (first 5,000 queries/month free, then $7 per
  # 1,000). Adds a "websearch" tool alongside the ones declared in `tools`.
  web_search = {
    enabled = true
  }

  tools = [
    {
      name = "add_numbers"
      type = "inline_function"
      inline_function = {
        description = "Add two numbers together."
        input_schema = jsonencode({
          type       = "object"
          properties = { a = { type = "number" }, b = { type = "number" } }
          required   = ["a", "b"]
        })
        handler_arn = data.aws_lambda_function.add_numbers.arn
      }
    },
  ]

  tags = {
    Environment = "personal"
  }
}
