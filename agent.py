import base64
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from typing import Any

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from bedrock_agentcore.runtime.context import BedrockAgentCoreContext
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client
from strands import Agent
from strands.models import BedrockModel
from strands.models.openai_responses import OpenAIResponsesModel
from strands.tools.mcp import MCPClient


logger = logging.getLogger(__name__)
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-west-2"
DEFAULT_MODEL_ID = "us.amazon.nova-lite-v1:0"
DEFAULT_OPENAI_MODEL_ID = "gpt-5.4-mini"
DEFAULT_SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
PINGONE_TOKEN_ENDPOINT = (
    "https://auth.pingone.com/80c00c61-ccaf-46b2-af27-3b724f255ed0/as/token"
)

app = BedrockAgentCoreApp()
agentcore = boto3.client("bedrock-agentcore", region_name=REGION)
memory_client = boto3.client("bedrock-agentcore", region_name=REGION)


SYSTEM_PROMPT = """
You are the Account Provisioning Agent.

You help provision, update, and inspect customer accounts by using the connected
downstream MCP server tools. Treat MCP tool results as the source of truth.

Operating rules:
- You have MCP tools for AWS IAM Identity Center, Azure Microsoft Graph, and
  PingOne users when the corresponding MCP servers are configured. Use the
  server whose tools match the user's target system. If the user explicitly says
  Azure, Microsoft Graph, Entra, Microsoft, or Azure AD, prefer Azure tools. If
  the user explicitly says AWS, IAM Identity Center, or Identity Store, prefer
  AWS tools. If the user explicitly says PingOne, Ping users, or PingOne users,
  prefer PingOne user tools.
- Collect missing required account details before calling mutating tools.
- Do not invent provisioning status, account identifiers, entitlement state, or
  approval outcomes.
- Do not invent, guess, or use placeholder tool arguments. If an optional tool
  argument is not provided by the user or returned by a previous tool response,
  omit it.
- Only reuse opaque values such as cursors, pagination tokens, continuation
  tokens, handles, etags, request IDs, resource IDs, or session IDs if they came
  from a successful prior tool response from the same server/tool in the same
  user task.
- Prefer read-only lookup tools before creating or changing an account when an
  identifier, email domain, or tenant may already exist.
- Azure Microsoft Graph access is currently read-only unless the exchanged
  transaction token includes an Azure write scope such as azure-graph:write. If
  the user asks to create, update, or delete Azure resources and the configured
  Azure token exchange scopes are read-only, explain that the user must elevate
  their access and obtain a transaction token with the Azure write scope before
  the agent can perform the write action.
- PingOne user access is currently read-only unless the exchanged transaction
  token includes a PingOne users write scope such as pingone-users:write. If the
  user asks to create, update, or delete PingOne users and the configured
  PingOne users token exchange scopes are read-only, explain that the user must
  elevate their access and obtain a transaction token with the PingOne users
  write scope before the agent can perform the write action.
- Summarize completed actions with the account identifier, changed fields, and
  any follow-up work returned by tools.
- Never expose OAuth tokens, workload access tokens, raw headers, or secrets.

ListUsers rules:
- IdentityStoreId is supplied by the MCP server. Never ask the user for it.
- Use session memory to resolve follow-up references. For example, if session
  memory says "Emma Smith" has a UserId, call DescribeUser with that UserId
  instead of searching for userName "emma smith".
- NextToken is only for continuing a previous page. Never send a guessed,
  placeholder, example, empty, or fabricated NextToken.
- Extensions is optional. Never ask the user for Extensions just to list users.
- If ListUsers fails because IdentityStoreId is missing or invalid, explain that
  the MCP server is missing or has an invalid AWS_IDENTITY_STORE_ID
  configuration.
- If ListUsers fails because a NextToken is invalid, explain that the request
  should be retried without NextToken or with the exact NextToken from a previous
  successful page.
- If an optional cursor or pagination token causes an error, retry once without
  that optional value.
"""

ROUTER_PROMPT = """
You are the request router for the Account Provisioning Agent.

Decide whether the user request needs live downstream MCP tools.

Return only compact JSON with this shape:
{"requires_tools": true|false, "answer": "string"}

Set requires_tools to true when the request needs live account data; must
create, update, delete, inspect, list, look up, or otherwise operate on real
accounts through a tool; or asks which MCP servers or tools are currently
available.

Set requires_tools to false for conceptual questions, help text, static
architecture questions, schema/required-field questions, greetings, and other
requests that can be answered without live MCP data. Do not answer current MCP
server or current tool availability from static prompt text.

When requires_tools is false, answer the request directly in answer.
When requires_tools is true, set answer to an empty string.

Account provisioning tool reference:
- IdentityStoreId is configured on the MCP server. Do not ask the user for it.
- Configured MCP servers may include AWS IAM Identity Center, Azure Microsoft
  Graph, and PingOne users. Use live tools to answer what is currently
  available.
- Azure Microsoft Graph writes require an elevated transaction token with an
  Azure write scope such as azure-graph:write. If only read scope is configured,
  say that the user must elevate access before Azure create, update, or delete
  actions.
- PingOne user writes require an elevated transaction token with a PingOne users
  write scope such as pingone-users:write. If only read scope is configured, say
  that the user must elevate access before PingOne create, update, or delete
  actions.
- ListUsers lists users. Optional inputs include MaxResults, NextToken, Filters,
  and Extensions.
- CreateUser creates a user. It requires UserName. Common
  user attributes include Name, DisplayName, Emails, PhoneNumbers, Addresses,
  Title, UserType, PreferredLanguage, Locale, Timezone, ProfileUrl, Roles,
  Photos, NickName, Website, Birthdate, and Extensions.
- DescribeUser retrieves a user. It requires UserId.
- GetUserId resolves a user id. It requires AlternateIdentifier.
- UpdateUser updates a user. It requires UserId and Operations.
- DeleteUser deletes a user. It requires UserId.
"""


def _csv_env(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _mcp_server_configs() -> list[dict[str, Any]]:
    raw_configs = os.getenv("MCP_SERVERS_JSON")
    if raw_configs:
        try:
            parsed = json.loads(raw_configs)
            if isinstance(parsed, list):
                return [
                    {
                        "name": str(item["name"]),
                        "url": str(item["url"]),
                        "transport": str(item.get("transport", "streamable-http")),
                        "scopes": list(item.get("scopes") or []),
                        "resources": list(item.get("resources") or []),
                        "audiences": list(item.get("audiences") or []),
                    }
                    for item in parsed
                    if isinstance(item, dict) and item.get("name") and item.get("url")
                ]
        except Exception as exc:
            logger.warning("Ignoring invalid MCP_SERVERS_JSON: %s", exc)

    configs: list[dict[str, Any]] = []
    if os.getenv("MCP_SERVER_URL"):
        configs.append(
            {
                "name": os.getenv("MCP_SERVER_NAME", "aws_identity_center"),
                "url": os.getenv("MCP_SERVER_URL"),
                "transport": os.getenv("MCP_TRANSPORT", "streamable-http"),
                "scopes": _csv_env("MCP_OAUTH_SCOPES"),
                "resources": _csv_env("MCP_OAUTH_RESOURCES"),
                "audiences": _csv_env("MCP_OAUTH_AUDIENCES"),
            }
        )

    if os.getenv("AZURE_MCP_SERVER_URL"):
        configs.append(
            {
                "name": os.getenv("AZURE_MCP_SERVER_NAME", "azure_graph"),
                "url": os.getenv("AZURE_MCP_SERVER_URL"),
                "transport": os.getenv("AZURE_MCP_TRANSPORT", "streamable-http"),
                "scopes": _csv_env("AZURE_MCP_OAUTH_SCOPES"),
                "resources": _csv_env("AZURE_MCP_OAUTH_RESOURCES"),
                "audiences": _csv_env("AZURE_MCP_OAUTH_AUDIENCES"),
            }
        )

    if os.getenv("PING_USERS_MCP_SERVER_URL"):
        configs.append(
            {
                "name": os.getenv("PING_USERS_MCP_SERVER_NAME", "pingone_users"),
                "url": os.getenv("PING_USERS_MCP_SERVER_URL"),
                "transport": os.getenv("PING_USERS_MCP_TRANSPORT", "streamable-http"),
                "scopes": _csv_env("PING_USERS_MCP_OAUTH_SCOPES"),
                "resources": _csv_env("PING_USERS_MCP_OAUTH_RESOURCES"),
                "audiences": _csv_env("PING_USERS_MCP_OAUTH_AUDIENCES"),
            }
        )

    return configs


def _server_config_summary(server_config: dict[str, Any]) -> dict[str, Any]:
    return {
        "server_name": server_config.get("name"),
        "server_url": server_config.get("url"),
        "scopes": list(server_config.get("scopes") or []),
        "resources": list(server_config.get("resources") or []),
        "audiences": list(server_config.get("audiences") or []),
    }


def _requested_mcp_server_names(payload: Any) -> set[str]:
    if not isinstance(payload, dict):
        return set()

    raw = (
        payload.get("mcp_server")
        or payload.get("mcpServer")
        or payload.get("server_name")
        or payload.get("serverName")
        or payload.get("mcp_servers")
        or payload.get("mcpServers")
        or payload.get("server_names")
        or payload.get("serverNames")
    )
    if isinstance(raw, str):
        return {raw.lower()}
    if isinstance(raw, list):
        return {str(item).lower() for item in raw if item}
    return set()


def _select_mcp_server_configs(
    payload: Any,
    prompt: str,
    server_configs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    requested_names = _requested_mcp_server_names(payload)
    if requested_names:
        selected = [
            config
            for config in server_configs
            if str(config.get("name", "")).lower() in requested_names
        ]
        if selected:
            return selected

    prompt_lower = prompt.lower()
    azure_terms = (
        "azure",
        "microsoft",
        "entra",
        "azure ad",
        "graph",
        "m365",
        "office 365",
        "office365",
    )
    aws_terms = ("aws", "iam identity center", "identity center", "identity store")
    ping_users_terms = (
        "pingone",
        "ping users",
        "pingone users",
        "ping user",
        "pingone user",
        "ping directory",
    )

    azure_hit = any(term in prompt_lower for term in azure_terms)
    aws_hit = any(term in prompt_lower for term in aws_terms)
    ping_users_hit = any(term in prompt_lower for term in ping_users_terms)

    azure_configs = [
        config
        for config in server_configs
        if "azure" in str(config.get("name", "")).lower()
        or "azure" in str(config.get("url", "")).lower()
    ]
    aws_configs = [
        config
        for config in server_configs
        if "aws" in str(config.get("name", "")).lower()
        or "identity-center" in str(config.get("url", "")).lower()
    ]
    ping_users_configs = [
        config
        for config in server_configs
        if "ping" in str(config.get("name", "")).lower()
        or "ping-users" in str(config.get("url", "")).lower()
    ]

    if sum([azure_hit, aws_hit, ping_users_hit]) > 1 and (
        "both" in prompt_lower or "all" in prompt_lower
    ):
        return server_configs
    if azure_hit and azure_configs:
        return azure_configs
    if aws_hit and aws_configs:
        return aws_configs
    if ping_users_hit and ping_users_configs:
        return ping_users_configs

    # If the target system is not clear, use every configured MCP server. The
    # client can force a narrower target with mcp_server/mcp_servers.
    return server_configs


def _payload_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return str(payload)

    for key in ("prompt", "message", "input", "query"):
        value = payload.get(key)
        if value:
            return value if isinstance(value, str) else json.dumps(value)

    return json.dumps(payload)


def _case_insensitive_get(mapping: dict[str, Any], key: str) -> Any:
    key_lower = key.lower()
    for current_key, value in mapping.items():
        if current_key.lower() == key_lower:
            return value
    return None


def _bearer_value(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if value.lower().startswith("bearer "):
        return value.split(" ", 1)[1].strip()
    return value


def _jwt_claims_unverified(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except Exception:
        return {}


def _stable_key(value: str | None, fallback: str) -> str:
    raw = value or fallback
    digest = hashlib.sha256(raw.encode()).hexdigest()[:24]
    return digest


def _token_debug_metadata(token: str) -> dict[str, Any]:
    claims = _jwt_claims_unverified(token)
    exp = claims.get("exp")
    return {
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
        "issuer": claims.get("iss"),
        "subject": claims.get("sub"),
        "audience": claims.get("aud"),
        "client_id": claims.get("client_id") or claims.get("cid") or claims.get("azp"),
        "scope": claims.get("scope") or claims.get("scp"),
        "expires_at": (
            datetime.fromtimestamp(exp, timezone.utc).isoformat()
            if isinstance(exp, int)
            else None
        ),
    }


def _memory_id() -> str | None:
    return os.getenv("AGENTCORE_MEMORY_ID") or None


def _memory_record_limit() -> int:
    try:
        return max(1, min(int(os.getenv("AGENTCORE_MEMORY_MAX_RECORDS", "10")), 50))
    except ValueError:
        return 10


def _session_id(context: Any) -> str | None:
    session_id = BedrockAgentCoreContext.get_session_id()
    if session_id:
        return session_id
    return getattr(context, "session_id", None) or getattr(context, "sessionId", None)


def _memory_actor_session(
    subject_token: str | None,
    context: Any,
) -> tuple[str, str] | None:
    memory_id = _memory_id()
    if not memory_id:
        return None

    claims = _jwt_claims_unverified(subject_token) if subject_token else {}
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        subject = "anonymous"

    session_id = _session_id(context)
    if not session_id:
        request_id = BedrockAgentCoreContext.get_request_id() or "no-session"
        session_id = request_id

    return (
        f"user-{_stable_key(subject, 'anonymous')}",
        f"session-{_stable_key(session_id, 'no-session')}",
    )


def _redact_sensitive_text(text: str) -> str:
    text = re.sub(
        r"(?i)(transaction_token|access_token|subject_token|authorization)\s*[:=]\s*\S+",
        r"\1: [redacted]",
        text,
    )
    text = re.sub(
        r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
        "[jwt-redacted]",
        text,
    )
    return text[:15000]


def _memory_text_from_event(event: Any) -> str:
    if not event:
        return ""

    payloads = event.get("payload", []) if isinstance(event, dict) else []
    parts: list[str] = []
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        conversational = payload.get("conversational")
        if not isinstance(conversational, dict):
            continue
        role = conversational.get("role", "OTHER")
        content = conversational.get("content")
        if isinstance(content, dict):
            text = content.get("text")
            if isinstance(text, str) and text:
                parts.append(f"{role}: {text}")

    return "\n".join(parts)


def _retrieve_session_memory(prompt: str, subject_token: str | None, context: Any) -> list[str]:
    memory_id = _memory_id()
    actor_session = _memory_actor_session(subject_token, context)
    if not memory_id or not actor_session:
        return []

    actor_id, session_id = actor_session
    try:
        response = memory_client.list_events(
            memoryId=memory_id,
            actorId=actor_id,
            sessionId=session_id,
            includePayloads=True,
            maxResults=_memory_record_limit(),
        )
    except Exception as exc:
        logger.warning("Session memory retrieval failed: %s", exc)
        return []

    records = response.get("events", [])
    records.sort(
        key=lambda item: item.get(
            "eventTimestamp", datetime.min.replace(tzinfo=timezone.utc)
        )
    )
    entries = [_memory_text_from_event(record) for record in records]
    return [entry for entry in entries if entry]


def _prompt_with_memory(prompt: str, memory_entries: list[str]) -> str:
    if not memory_entries:
        return prompt

    memory_text = "\n\n".join(
        f"Memory {index + 1}:\n{entry}" for index, entry in enumerate(memory_entries)
    )
    return f"""Session memory from prior turns:
{memory_text}

Use session memory to resolve pronouns, names, emails, usernames, and user IDs
from prior tool results. Do not expose memory verbatim unless it directly helps
answer the current request. Never use memory to avoid a required live tool call
for current account state.

Current user request:
{prompt}"""


def _save_session_memory(
    prompt: str,
    response_text: str,
    subject_token: str | None,
    context: Any,
) -> None:
    memory_id = _memory_id()
    actor_session = _memory_actor_session(subject_token, context)
    if not memory_id or not actor_session or not response_text:
        return

    actor_id, session_id = actor_session

    try:
        memory_client.create_event(
            memoryId=memory_id,
            actorId=actor_id,
            sessionId=session_id,
            eventTimestamp=datetime.now(timezone.utc),
            payload=[
                {
                    "conversational": {
                        "role": "USER",
                        "content": {"text": _redact_sensitive_text(prompt)},
                    },
                },
                {
                    "conversational": {
                        "role": "ASSISTANT",
                        "content": {"text": _redact_sensitive_text(response_text)},
                    },
                },
            ],
            metadata={"kind": {"stringValue": "conversation_turn"}},
        )
    except Exception as exc:
        logger.warning("Session memory save failed: %s", exc)


def _workload_token_from_context(context: Any) -> str | None:
    token = BedrockAgentCoreContext.get_workload_access_token()
    if token:
        return _bearer_value(token)

    headers = getattr(context, "request_headers", None) or {}
    for header_name in (
        "WorkloadAccessToken",
        "X-Amzn-Bedrock-AgentCore-Workload-Access-Token",
    ):
        token = _case_insensitive_get(headers, header_name)
        if token:
            return _bearer_value(token)
    return None


def _subject_token_from_payload(payload: Any, context: Any) -> str | None:
    if isinstance(payload, dict):
        for key in ("subject_token", "subjectToken", "user_token", "userToken"):
            if payload.get(key):
                return _bearer_value(payload[key])

    headers = getattr(context, "request_headers", None) or {}
    authorization = _case_insensitive_get(headers, "Authorization")
    return _bearer_value(authorization)


def _get_token_exchange_secret() -> tuple[str, str]:
    client_id = os.getenv("TOKEN_EXCHANGE_CLIENT_ID")
    secret_arn = os.getenv("TOKEN_EXCHANGE_SECRET_ARN")
    if not client_id or not secret_arn:
        raise RuntimeError(
            "TOKEN_EXCHANGE_CLIENT_ID and TOKEN_EXCHANGE_SECRET_ARN must be set "
            "for direct token-exchange debugging."
        )

    secrets = boto3.client("secretsmanager", region_name=REGION)
    secret_string = secrets.get_secret_value(SecretId=secret_arn)["SecretString"]
    try:
        secret_value = json.loads(secret_string)["client_secret"]
    except Exception:
        secret_value = secret_string
    return client_id, secret_value


def _direct_pingone_token_exchange(subject_token: str) -> dict[str, Any]:
    client_id, client_secret = _get_token_exchange_secret()
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": subject_token,
        "subject_token_type": os.getenv(
            "TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE", DEFAULT_SUBJECT_TOKEN_TYPE
        ),
    }

    scopes = _csv_env("MCP_OAUTH_SCOPES")
    if scopes:
        data["scope"] = " ".join(scopes)

    resources = _csv_env("MCP_OAUTH_RESOURCES")
    if resources:
        data["resource"] = resources[0]

    audiences = _csv_env("MCP_OAUTH_AUDIENCES")
    if audiences:
        data["audience"] = audiences[0]

    request = urllib.request.Request(
        os.getenv("PINGONE_TOKEN_ENDPOINT", PINGONE_TOKEN_ENDPOINT),
        data=urllib.parse.urlencode(data).encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {auth}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode())
            return {
                "status": response.status,
                "token_type": body.get("token_type"),
                "expires_in": body.get("expires_in"),
                "scope": body.get("scope"),
                "has_access_token": bool(body.get("access_token")),
            }
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body[:500]}
        return {
            "status": exc.code,
            "error": parsed.get("error"),
            "error_description": parsed.get("error_description"),
            "correlation": parsed.get("correlationId"),
        }


def _get_workload_access_token(payload: Any, context: Any) -> str:
    token = _workload_token_from_context(context)
    if token:
        return token

    subject_token = _subject_token_from_payload(payload, context)
    workload_name = os.getenv("AGENTCORE_WORKLOAD_NAME")
    if subject_token and workload_name:
        response = agentcore.get_workload_access_token_for_jwt(
            workloadName=workload_name,
            userToken=subject_token,
        )
        return response["workloadAccessToken"]

    raise RuntimeError(
        "No workload access token was available. Configure the AgentCore runtime "
        "with inbound JWT authorizer settings, or pass subject_token and set "
        "AGENTCORE_WORKLOAD_NAME for local/testing invocation."
    )


def _exchange_downstream_token(
    workload_access_token: str,
    server_config: dict[str, Any] | None = None,
) -> str:
    credential_provider = os.getenv(
        "AGENTCORE_TOKEN_PROVIDER_NAME", "agentcore-token-exchange"
    )
    request: dict[str, Any] = {
        "workloadIdentityToken": workload_access_token,
        "resourceCredentialProviderName": credential_provider,
        "oauth2Flow": "ON_BEHALF_OF_TOKEN_EXCHANGE",
        "customParameters": {
            "subject_token_type": os.getenv(
                "TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE", DEFAULT_SUBJECT_TOKEN_TYPE
            )
        },
    }

    scopes = (
        list(server_config.get("scopes") or [])
        if server_config
        else _csv_env("MCP_OAUTH_SCOPES")
    )
    if scopes:
        request["scopes"] = scopes

    resources = (
        list(server_config.get("resources") or [])
        if server_config
        else _csv_env("MCP_OAUTH_RESOURCES")
    )
    if resources:
        request["resources"] = resources

    audiences = (
        list(server_config.get("audiences") or [])
        if server_config
        else _csv_env("MCP_OAUTH_AUDIENCES")
    )
    if audiences:
        request["audiences"] = audiences

    response = agentcore.get_resource_oauth2_token(**request)
    return response["accessToken"]


def _exchange_downstream_token_debug(
    workload_access_token: str,
    server_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token = _exchange_downstream_token(workload_access_token, server_config)
    logger.warning(
        "Downstream transaction token metadata: %s",
        json.dumps(_token_debug_metadata(token)),
    )
    return _transaction_token_payload(token, server_config)


def _transaction_token_payload(
    token: str,
    server_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "transaction_token": token,
        "transaction_token_metadata": _token_debug_metadata(token),
    }
    if server_config:
        payload["server_name"] = server_config["name"]
        payload["server_url"] = server_config["url"]
    return payload


@contextmanager
def _mcp_client(access_token: str, server_config: dict[str, Any]):
    url = server_config.get("url")
    if not url:
        raise RuntimeError(f"MCP server {server_config.get('name')} has no URL.")

    transport = str(server_config.get("transport") or "streamable-http").lower()
    headers = {"Authorization": f"Bearer {access_token}"}

    if transport in {"streamable-http", "http"}:
        client = MCPClient(lambda: streamablehttp_client(url, headers=headers))
    elif transport == "sse":
        client = MCPClient(lambda: sse_client(url, headers=headers))
    else:
        raise RuntimeError(
            f"Unsupported MCP_TRANSPORT={transport!r}. Use streamable-http or sse."
        )

    with client:
        yield client


def _build_agent(tools: list[Any]) -> Agent:
    return Agent(model=_build_model(), system_prompt=SYSTEM_PROMPT, tools=tools)


def _build_router_agent() -> Agent:
    return Agent(model=_build_model(), system_prompt=ROUTER_PROMPT)


def _build_model() -> Any:
    provider = os.getenv("MODEL_PROVIDER", "bedrock").lower()
    temperature = float(os.getenv("MODEL_TEMPERATURE", "0.2"))

    if provider == "openai":
        return OpenAIResponsesModel(
            model_id=os.getenv("OPENAI_MODEL_ID", DEFAULT_OPENAI_MODEL_ID),
            temperature=temperature,
        )

    return BedrockModel(
        model_id=os.getenv("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID),
        region_name=REGION,
        temperature=temperature,
    )


def _parse_router_result(result: Any) -> dict[str, Any]:
    message = getattr(result, "message", result)
    text = str(message)

    if isinstance(message, dict) and "message" in message:
        message = message["message"]
        text = str(message)

    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            text_parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("text")
            ]
            if text_parts:
                text = "\n".join(text_parts)

    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Router returned non-JSON response: %s", text[:500])
        return {"requires_tools": True, "answer": ""}

    return {
        "requires_tools": bool(parsed.get("requires_tools")),
        "answer": str(parsed.get("answer") or ""),
    }


def _route_request(prompt: str) -> dict[str, Any]:
    result = _build_router_agent()(prompt)
    return _parse_router_result(result)


def _progress_step(stage: str, message: str, **metadata: Any) -> dict[str, Any]:
    step: dict[str, Any] = {"stage": stage, "message": message}
    step.update(metadata)
    return step


def _token_exchange_progress_step(server_config: dict[str, Any]) -> dict[str, Any]:
    return _progress_step(
        "token_exchange",
        (
            "Exchanging Subject Token for Transaction Token "
            f"({server_config.get('name')})"
        ),
        **_server_config_summary(server_config),
    )


def _wants_stream_progress(payload: Any) -> bool:
    return isinstance(payload, dict) and bool(
        payload.get("stream_progress") or payload.get("streamProgress")
    )


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        if hasattr(value, "model_dump"):
            return value.model_dump()
        if hasattr(value, "__dict__"):
            return value.__dict__
        return str(value)


def _transaction_token_event(token_payload: dict[str, Any]) -> dict[str, Any]:
    event = {
        "type": "transaction_token",
        "stage": "token_exchange",
        "message": "Transaction Token exchange completed",
        "transaction_token": token_payload["transaction_token"],
        "transaction_token_metadata": token_payload["transaction_token_metadata"],
    }
    if token_payload.get("server_name"):
        event["server_name"] = token_payload["server_name"]
    if token_payload.get("server_url"):
        event["server_url"] = token_payload["server_url"]
    return event


def _token_response_from_payloads(
    token_payloads: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not token_payloads:
        raise RuntimeError("No MCP servers are configured.")

    first_payload = next(iter(token_payloads.values()))
    response = dict(first_payload)
    response["transaction_tokens"] = token_payloads
    response["requires_tools"] = True
    return response


def _token_exchange_error_response(
    exc: Exception,
    server_config: dict[str, Any],
    progress: list[dict[str, Any]],
    token_payloads: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    response: dict[str, Any]
    if token_payloads:
        response = _token_response_from_payloads(token_payloads)
    else:
        response = {"requires_tools": True, "transaction_tokens": {}}

    response.update(
        {
            "response": None,
            "token_exchange_error": {
                "type": type(exc).__name__,
                "message": str(exc),
                **_server_config_summary(server_config),
            },
            "progress": progress,
        }
    )
    return response


def _exchange_tokens_for_servers(
    workload_access_token: str,
    server_configs: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    token_payloads: dict[str, dict[str, Any]] = {}
    for server_config in server_configs:
        token = _exchange_downstream_token(workload_access_token, server_config)
        token_payloads[server_config["name"]] = _transaction_token_payload(
            token, server_config
        )
    return token_payloads


@contextmanager
def _mcp_clients(
    server_configs: list[dict[str, Any]],
    token_payloads: dict[str, dict[str, Any]],
):
    with ExitStack() as stack:
        clients: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for server_config in server_configs:
            token_payload = token_payloads[server_config["name"]]
            try:
                client = stack.enter_context(
                    _mcp_client(token_payload["transaction_token"], server_config)
                )
            except Exception as exc:
                logger.exception(
                    "MCP client failed to initialize for server %s",
                    server_config.get("name"),
                )
                errors.append(
                    {
                        "type": type(exc).__name__,
                        "message": str(exc),
                        **_server_config_summary(server_config),
                    }
                )
                continue
            clients.append({"client": client, "server_config": server_config})
        yield clients, errors


def _prompt_with_mcp_errors(prompt: str, errors: list[dict[str, Any]]) -> str:
    if not errors:
        return prompt

    lines = [
        prompt,
        "",
        "MCP server availability:",
    ]
    for error in errors:
        lines.append(
            "- "
            f"{error.get('server_name')} at {error.get('server_url')} is unavailable: "
            f"{error.get('type')}: {error.get('message')}"
        )
    lines.append(
        "Use tools from connected MCP servers only. Tell the user which configured "
        "MCP servers were unavailable when relevant."
    )
    return "\n".join(lines)


def _invoke_streaming(payload: Any, context: Any):
    prompt = _payload_text(payload)
    subject_token = _subject_token_from_payload(payload, context)
    if subject_token and os.getenv("LOG_INBOUND_TOKEN_DEBUG", "false").lower() == "true":
        logger.warning(
            "Inbound token debug metadata: %s",
            json.dumps(_token_debug_metadata(subject_token)),
        )

    if isinstance(payload, dict) and payload.get("debug_token_exchange"):
        if not subject_token:
            raise RuntimeError(
                "debug_token_exchange requires Authorization header forwarding "
                "or a subject_token payload field."
            )
        step = _progress_step("token_exchange_debug", "Testing direct token exchange")
        yield {"type": "status", **step}
        yield {
            "type": "final",
            "result": {
                "inbound_token": _token_debug_metadata(subject_token),
                "token_exchange": _direct_pingone_token_exchange(subject_token),
                "progress": [step],
            },
        }
        return

    memory_entries = _retrieve_session_memory(prompt, subject_token, context)
    prompt_for_llm = _prompt_with_memory(prompt, memory_entries)
    progress: list[dict[str, Any]] = []
    needs_transaction_token = (
        isinstance(payload, dict) and payload.get("debug_transaction_token")
    )

    if not needs_transaction_token:
        step = _progress_step("route", "Processing LLM response")
        progress.append(step)
        yield {"type": "status", **step}
        route = _route_request(prompt_for_llm)
        if not route["requires_tools"]:
            _save_session_memory(prompt, route["answer"], subject_token, context)
            yield {
                "type": "final",
                "result": {
                    "response": route["answer"],
                    "raw": route["answer"],
                    "requires_tools": False,
                    "progress": progress,
                },
            }
            return

    workload_access_token = _get_workload_access_token(payload, context)
    server_configs = _select_mcp_server_configs(
        payload, prompt, _mcp_server_configs()
    )
    if not server_configs:
        yield {
            "type": "final",
            "result": {
                "response": None,
                "mcp_error": {
                    "type": "RuntimeError",
                    "message": "No MCP servers are configured.",
                },
                "requires_tools": True,
                "progress": progress,
            },
        }
        return

    if needs_transaction_token:
        token_payloads: dict[str, dict[str, Any]] = {}
        for server_config in server_configs:
            step = _token_exchange_progress_step(server_config)
            progress.append(step)
            yield {"type": "status", **step}
            try:
                token_payload = _exchange_downstream_token_debug(
                    workload_access_token, server_config
                )
            except Exception as exc:
                logger.exception(
                    "Token exchange failed for MCP server %s",
                    server_config.get("name"),
                )
                yield {
                    "type": "final",
                    "result": _token_exchange_error_response(
                        exc, server_config, progress, token_payloads
                    ),
                }
                return
            token_payloads[server_config["name"]] = token_payload
            yield _transaction_token_event(token_payload)
        result = _token_response_from_payloads(token_payloads)
        result["progress"] = progress
        yield {"type": "final", "result": result}
        return

    token_payloads = {}
    for server_config in server_configs:
        step = _token_exchange_progress_step(server_config)
        progress.append(step)
        yield {"type": "status", **step}
        try:
            token = _exchange_downstream_token(workload_access_token, server_config)
        except Exception as exc:
            logger.exception(
                "Token exchange failed for MCP server %s",
                server_config.get("name"),
            )
            yield {
                "type": "final",
                "result": _token_exchange_error_response(
                    exc, server_config, progress, token_payloads
                ),
            }
            return
        token_payload = _transaction_token_payload(token, server_config)
        token_payloads[server_config["name"]] = token_payload
        yield _transaction_token_event(token_payload)
    response: dict[str, Any] = _token_response_from_payloads(token_payloads)

    try:
        step = _progress_step("mcp_connect", "Connecting to MCP Server")
        progress.append(step)
        yield {"type": "status", **step}
        with _mcp_clients(server_configs, token_payloads) as (
            clients,
            mcp_server_errors,
        ):
            if not clients:
                response.update(
                    {
                        "response": None,
                        "mcp_error": {
                            "type": "MCPClientInitializationError",
                            "message": "No MCP servers could be initialized.",
                        },
                        "mcp_server_errors": mcp_server_errors,
                        "progress": progress,
                    }
                )
                yield {"type": "final", "result": response}
                return

            step = _progress_step("mcp_list_tools", "Calling List Tools on MCP Server")
            progress.append(step)
            yield {"type": "status", **step}
            tools: list[Any] = []
            for client_entry in clients:
                client = client_entry["client"]
                server_config = client_entry["server_config"]
                try:
                    tools.extend(
                        client.list_tools_sync(prefix=server_config.get("name"))
                    )
                except Exception as exc:
                    logger.exception(
                        "MCP list_tools failed for server %s",
                        server_config.get("name"),
                    )
                    mcp_server_errors.append(
                        {
                            "type": type(exc).__name__,
                            "message": str(exc),
                            **_server_config_summary(server_config),
                        }
                    )

            if not tools:
                response.update(
                    {
                        "response": None,
                        "mcp_error": {
                            "type": "MCPToolDiscoveryError",
                            "message": "No MCP tools could be listed.",
                        },
                        "mcp_server_errors": mcp_server_errors,
                        "progress": progress,
                    }
                )
                yield {"type": "final", "result": response}
                return

            step = _progress_step("agent_response", "Processing LLM response")
            progress.append(step)
            yield {"type": "status", **step}
            agent = _build_agent(tools)
            result = agent(_prompt_with_mcp_errors(prompt_for_llm, mcp_server_errors))
    except Exception as exc:
        response.update(
            {
                "response": None,
                "mcp_error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                "progress": progress,
            }
        )
        yield {"type": "final", "result": response}
        return

    response.update(
        {
            "response": str(getattr(result, "message", result)),
            "raw": _jsonable(getattr(result, "message", result)),
            "mcp_server_errors": mcp_server_errors,
            "progress": progress,
        }
    )
    _save_session_memory(prompt, response["response"], subject_token, context)
    yield {"type": "final", "result": response}


@app.entrypoint
def invoke(payload: Any, context: Any) -> dict[str, Any]:
    if _wants_stream_progress(payload):
        return _invoke_streaming(payload, context)

    prompt = _payload_text(payload)
    subject_token = _subject_token_from_payload(payload, context)
    if subject_token and os.getenv("LOG_INBOUND_TOKEN_DEBUG", "false").lower() == "true":
        logger.warning(
            "Inbound token debug metadata: %s",
            json.dumps(_token_debug_metadata(subject_token)),
        )

    if isinstance(payload, dict) and payload.get("debug_token_exchange"):
        if not subject_token:
            raise RuntimeError(
                "debug_token_exchange requires Authorization header forwarding "
                "or a subject_token payload field."
            )
        return {
            "inbound_token": _token_debug_metadata(subject_token),
            "token_exchange": _direct_pingone_token_exchange(subject_token),
        }

    memory_entries = _retrieve_session_memory(prompt, subject_token, context)
    prompt_for_llm = _prompt_with_memory(prompt, memory_entries)
    progress: list[dict[str, Any]] = []
    needs_transaction_token = (
        isinstance(payload, dict) and payload.get("debug_transaction_token")
    )
    if not needs_transaction_token:
        progress.append(_progress_step("route", "Processing LLM response"))
        route = _route_request(prompt_for_llm)
        if not route["requires_tools"]:
            _save_session_memory(prompt, route["answer"], subject_token, context)
            return {
                "response": route["answer"],
                "raw": route["answer"],
                "requires_tools": False,
                "progress": progress,
            }

    workload_access_token = _get_workload_access_token(payload, context)
    server_configs = _select_mcp_server_configs(
        payload, prompt, _mcp_server_configs()
    )
    if not server_configs:
        return {
            "response": None,
            "mcp_error": {
                "type": "RuntimeError",
                "message": "No MCP servers are configured.",
            },
            "requires_tools": True,
            "progress": progress,
        }

    if needs_transaction_token:
        token_payloads = {}
        for server_config in server_configs:
            progress.append(_token_exchange_progress_step(server_config))
            try:
                token_payloads[server_config["name"]] = _exchange_downstream_token_debug(
                    workload_access_token, server_config
                )
            except Exception as exc:
                logger.exception(
                    "Token exchange failed for MCP server %s",
                    server_config.get("name"),
                )
                return _token_exchange_error_response(
                    exc, server_config, progress, token_payloads
                )
        result = _token_response_from_payloads(token_payloads)
        result["progress"] = progress
        return result

    token_payloads = {}
    for server_config in server_configs:
        progress.append(_token_exchange_progress_step(server_config))
        try:
            token = _exchange_downstream_token(workload_access_token, server_config)
        except Exception as exc:
            logger.exception(
                "Token exchange failed for MCP server %s",
                server_config.get("name"),
            )
            return _token_exchange_error_response(
                exc, server_config, progress, token_payloads
            )
        token_payloads[server_config["name"]] = _transaction_token_payload(
            token, server_config
        )
    response: dict[str, Any] = _token_response_from_payloads(token_payloads)

    try:
        progress.append(_progress_step("mcp_connect", "Connecting to MCP Server"))
        with _mcp_clients(server_configs, token_payloads) as (
            clients,
            mcp_server_errors,
        ):
            if not clients:
                response.update(
                    {
                        "response": None,
                        "mcp_error": {
                            "type": "MCPClientInitializationError",
                            "message": "No MCP servers could be initialized.",
                        },
                        "mcp_server_errors": mcp_server_errors,
                        "progress": progress,
                    }
                )
                return response

            progress.append(
                _progress_step("mcp_list_tools", "Calling List Tools on MCP Server")
            )
            tools: list[Any] = []
            for client_entry in clients:
                client = client_entry["client"]
                server_config = client_entry["server_config"]
                try:
                    tools.extend(
                        client.list_tools_sync(prefix=server_config.get("name"))
                    )
                except Exception as exc:
                    logger.exception(
                        "MCP list_tools failed for server %s",
                        server_config.get("name"),
                    )
                    mcp_server_errors.append(
                        {
                            "type": type(exc).__name__,
                            "message": str(exc),
                            **_server_config_summary(server_config),
                        }
                    )

            if not tools:
                response.update(
                    {
                        "response": None,
                        "mcp_error": {
                            "type": "MCPToolDiscoveryError",
                            "message": "No MCP tools could be listed.",
                        },
                        "mcp_server_errors": mcp_server_errors,
                        "progress": progress,
                    }
                )
                return response

            progress.append(_progress_step("agent_response", "Processing LLM response"))
            agent = _build_agent(tools)
            result = agent(_prompt_with_mcp_errors(prompt_for_llm, mcp_server_errors))
    except Exception as exc:
        response.update(
            {
                "response": None,
                "mcp_error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                "progress": progress,
            }
        )
        return response

    response.update(
        {
            "response": str(getattr(result, "message", result)),
            "raw": _jsonable(getattr(result, "message", result)),
            "mcp_server_errors": mcp_server_errors,
            "progress": progress,
        }
    )
    _save_session_memory(prompt, response["response"], subject_token, context)
    return response


if __name__ == "__main__":
    app.run()
