import argparse
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError


DEFAULT_REGION = "us-west-2"
DEFAULT_AGENT_NAME = "account_provisioning_agent"
DEFAULT_REPOSITORY_NAME = "bedrock-agentcore-account-provisioning-agent"
DEFAULT_ROLE_NAME = "AmazonBedrockAgentCoreRuntimeAccountProvisioningAgent"
DEFAULT_AZURE_MCP_URL = "https://azure-mcp.ping-tap-demo.com/mcp"
DEFAULT_AZURE_MCP_SCOPES = "azure-graph:read"
DEFAULT_AZURE_MCP_RESOURCES = "https://azure-mcp.ping-tap-demo.com/mcp"
DEFAULT_PING_USERS_MCP_URL = "https://ping-users-mcp.ping-tap-demo.com/mcp"
DEFAULT_PING_USERS_MCP_SCOPES = "pingone-users:read"
DEFAULT_PING_USERS_MCP_RESOURCES = "https://ping-users-mcp.ping-tap-demo.com/mcp"


def run(command: list[str], **kwargs: Any) -> None:
    print("+ " + " ".join(command))
    subprocess.run(command, check=True, **kwargs)


def get_account_id(region: str) -> str:
    return boto3.client("sts", region_name=region).get_caller_identity()["Account"]


def ensure_ecr_repository(region: str, repository_name: str) -> str:
    ecr = boto3.client("ecr", region_name=region)
    try:
        response = ecr.describe_repositories(repositoryNames=[repository_name])
        return response["repositories"][0]["repositoryUri"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "RepositoryNotFoundException":
            raise

    response = ecr.create_repository(
        repositoryName=repository_name,
        imageScanningConfiguration={"scanOnPush": True},
    )
    return response["repository"]["repositoryUri"]


def docker_login(region: str, account_id: str) -> None:
    password = subprocess.check_output(
        ["aws", "ecr", "get-login-password", "--region", region],
        text=True,
    )
    registry = f"{account_id}.dkr.ecr.{region}.amazonaws.com"
    subprocess.run(
        ["docker", "login", "--username", "AWS", "--password-stdin", registry],
        input=password,
        text=True,
        check=True,
    )


def build_and_push(repository_uri: str, tag: str, platform: str) -> str:
    image_uri = f"{repository_uri}:{tag}"
    run(
        [
            "docker",
            "buildx",
            "build",
            "--platform",
            platform,
            "-t",
            image_uri,
            "--push",
            ".",
        ]
    )
    return image_uri


def ensure_execution_role(
    region: str, account_id: str, role_name: str, repository_name: str
) -> str:
    iam = boto3.client("iam")
    assume_role_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                    "ArnLike": {
                        "aws:SourceArn": (
                            f"arn:aws:bedrock-agentcore:{region}:{account_id}:*"
                        )
                    },
                },
            }
        ],
    }

    try:
        role = iam.get_role(RoleName=role_name)["Role"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        role = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(assume_role_policy),
            Description="Execution role for the Account Provisioning AgentCore runtime.",
        )["Role"]

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "InvokeBedrockModels",
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                ],
                "Resource": "*",
            },
            {
                "Sid": "UseAgentCoreIdentityTokenExchange",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:GetResourceOauth2Token",
                    "bedrock-agentcore:GetWorkloadAccessToken",
                    "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                ],
                "Resource": "*",
            },
            {
                "Sid": "UseAgentCoreMemory",
                "Effect": "Allow",
                "Action": [
                    "bedrock-agentcore:BatchCreateMemoryRecords",
                    "bedrock-agentcore:BatchDeleteMemoryRecords",
                    "bedrock-agentcore:BatchUpdateMemoryRecords",
                    "bedrock-agentcore:DeleteMemoryRecord",
                    "bedrock-agentcore:CreateEvent",
                    "bedrock-agentcore:DeleteEvent",
                    "bedrock-agentcore:GetEvent",
                    "bedrock-agentcore:GetMemoryRecord",
                    "bedrock-agentcore:ListEvents",
                    "bedrock-agentcore:ListMemoryRecords",
                    "bedrock-agentcore:RetrieveMemoryRecords",
                ],
                "Resource": "*",
            },
            {
                "Sid": "PullContainerImage",
                "Effect": "Allow",
                "Action": [
                    "ecr:BatchCheckLayerAvailability",
                    "ecr:BatchGetImage",
                    "ecr:GetDownloadUrlForLayer",
                ],
                "Resource": (
                    f"arn:aws:ecr:{region}:{account_id}:repository/"
                    f"{repository_name}"
                ),
            },
            {
                "Sid": "AuthenticateToEcr",
                "Effect": "Allow",
                "Action": "ecr:GetAuthorizationToken",
                "Resource": "*",
            },
            {
                "Sid": "WriteLogs",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogStreams",
                ],
                "Resource": "*",
            },
        ],
    }

    iam.put_role_policy(
        RoleName=role_name,
        PolicyName="AccountProvisioningAgentCoreRuntimePolicy",
        PolicyDocument=json.dumps(policy),
    )
    time.sleep(10)
    return role["Arn"]


def allow_token_exchange_secret_access(region: str, role_name: str) -> None:
    control = boto3.client("bedrock-agentcore-control", region_name=region)
    iam = boto3.client("iam")

    try:
        provider = control.get_oauth2_credential_provider(
            name=os.getenv("AGENTCORE_TOKEN_PROVIDER_NAME", "agentcore-token-exchange")
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"ResourceNotFoundException", "ValidationException"}:
            return
        raise

    secret_arn = provider.get("clientSecretArn", {}).get("secretArn")
    if not secret_arn:
        return

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "ReadAgentCoreTokenExchangeSecret",
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": secret_arn,
            }
        ],
    }

    iam.put_role_policy(
        RoleName=role_name,
        PolicyName="AgentCoreTokenExchangeSecretAccess",
        PolicyDocument=json.dumps(policy),
    )


def memory_name(agent_name: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9_]", "_", f"{agent_name}_memory")
    if not re.match(r"^[a-zA-Z]", name):
        name = f"Memory_{name}"
    return name[:48]


def ensure_memory(
    region: str,
    agent_name: str,
    memory_id: str | None,
    event_expiry_days: int,
) -> str:
    control = boto3.client("bedrock-agentcore-control", region_name=region)
    if memory_id:
        control.get_memory(memoryId=memory_id)
        return memory_id

    response = control.create_memory(
        name=memory_name(agent_name),
        description="Session memory for the Account Provisioning Agent.",
        eventExpiryDuration=event_expiry_days,
        clientToken=f"account-provisioning-memory-{uuid.uuid4().hex}",
        tags={"application": agent_name},
    )
    memory = response["memory"]
    print(f"Created AgentCore memory: {memory['id']}")
    return memory["id"]


def runtime_payload(
    *,
    image_uri: str,
    role_arn: str,
    env: dict[str, str],
    authorizer_discovery_url: str | None,
    allowed_audience: list[str],
    allowed_clients: list[str],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agentRuntimeArtifact": {
            "containerConfiguration": {"containerUri": image_uri}
        },
        "roleArn": role_arn,
        "networkConfiguration": {"networkMode": "PUBLIC"},
        "protocolConfiguration": {"serverProtocol": "HTTP"},
        "lifecycleConfiguration": {
            "idleRuntimeSessionTimeout": 900,
            "maxLifetime": 28800,
        },
        "environmentVariables": env,
    }

    if authorizer_discovery_url:
        payload["authorizerConfiguration"] = {
            "customJWTAuthorizer": {
                "discoveryUrl": authorizer_discovery_url,
            }
        }
        if allowed_audience:
            payload["authorizerConfiguration"]["customJWTAuthorizer"][
                "allowedAudience"
            ] = allowed_audience
        if allowed_clients:
            payload["authorizerConfiguration"]["customJWTAuthorizer"][
                "allowedClients"
            ] = allowed_clients
        payload["requestHeaderConfiguration"] = {
            "requestHeaderAllowlist": ["Authorization"]
        }

    return payload


def find_runtime(client: Any, name: str) -> dict[str, Any] | None:
    token = None
    while True:
        args: dict[str, Any] = {"maxResults": 100}
        if token:
            args["nextToken"] = token
        response = client.list_agent_runtimes(**args)
        for runtime in response.get("agentRuntimes", []):
            if runtime["agentRuntimeName"] == name:
                return runtime
        token = response.get("nextToken")
        if not token:
            return None


def wait_for_ready(client: Any, runtime_id: str) -> dict[str, Any]:
    while True:
        response = client.get_agent_runtime(agentRuntimeId=runtime_id)
        status = response["status"]
        print(f"AgentCore runtime status: {status}")
        if status == "READY":
            return response
        if status in {"FAILED", "CREATE_FAILED", "UPDATE_FAILED"}:
            raise RuntimeError(json.dumps(response, indent=2, default=str))
        time.sleep(20)


def csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def joined(values: list[str] | None) -> str:
    return ",".join(values or [])


def existing_authorizer_values(runtime: dict[str, Any] | None) -> dict[str, str]:
    if not runtime:
        return {
            "discovery_url": "",
            "allowed_audience": "",
            "allowed_clients": "",
        }
    authorizer = runtime.get("authorizerConfiguration", {})
    jwt = authorizer.get("customJWTAuthorizer", {})
    return {
        "discovery_url": jwt.get("discoveryUrl", ""),
        "allowed_audience": joined(jwt.get("allowedAudience")),
        "allowed_clients": joined(jwt.get("allowedClients")),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", default=os.getenv("AWS_REGION", DEFAULT_REGION))
    parser.add_argument("--agent-name", default=DEFAULT_AGENT_NAME)
    parser.add_argument("--repository-name", default=DEFAULT_REPOSITORY_NAME)
    parser.add_argument("--role-name", default=DEFAULT_ROLE_NAME)
    parser.add_argument("--tag", default=str(int(time.time())))
    parser.add_argument("--platform", default="linux/arm64")
    parser.add_argument("--mcp-url", default=os.getenv("MCP_SERVER_URL", ""))
    parser.add_argument("--mcp-transport", default=os.getenv("MCP_TRANSPORT", "streamable-http"))
    parser.add_argument("--mcp-scopes", default=os.getenv("MCP_OAUTH_SCOPES", ""))
    parser.add_argument("--mcp-resources", default=os.getenv("MCP_OAUTH_RESOURCES", ""))
    parser.add_argument("--mcp-audiences", default=os.getenv("MCP_OAUTH_AUDIENCES", ""))
    parser.add_argument("--azure-mcp-url", default=os.getenv("AZURE_MCP_SERVER_URL", DEFAULT_AZURE_MCP_URL))
    parser.add_argument("--azure-mcp-transport", default=os.getenv("AZURE_MCP_TRANSPORT", "streamable-http"))
    parser.add_argument("--azure-mcp-scopes", default=os.getenv("AZURE_MCP_OAUTH_SCOPES", DEFAULT_AZURE_MCP_SCOPES))
    parser.add_argument("--azure-mcp-resources", default=os.getenv("AZURE_MCP_OAUTH_RESOURCES", DEFAULT_AZURE_MCP_RESOURCES))
    parser.add_argument("--azure-mcp-audiences", default=os.getenv("AZURE_MCP_OAUTH_AUDIENCES", ""))
    parser.add_argument("--ping-users-mcp-url", default=os.getenv("PING_USERS_MCP_SERVER_URL", DEFAULT_PING_USERS_MCP_URL))
    parser.add_argument("--ping-users-mcp-transport", default=os.getenv("PING_USERS_MCP_TRANSPORT", "streamable-http"))
    parser.add_argument("--ping-users-mcp-scopes", default=os.getenv("PING_USERS_MCP_OAUTH_SCOPES", DEFAULT_PING_USERS_MCP_SCOPES))
    parser.add_argument("--ping-users-mcp-resources", default=os.getenv("PING_USERS_MCP_OAUTH_RESOURCES", DEFAULT_PING_USERS_MCP_RESOURCES))
    parser.add_argument("--ping-users-mcp-audiences", default=os.getenv("PING_USERS_MCP_OAUTH_AUDIENCES", ""))
    parser.add_argument("--bedrock-model-id", default=os.getenv("BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0"))
    parser.add_argument("--credential-provider-name", default=os.getenv("AGENTCORE_TOKEN_PROVIDER_NAME", "agentcore-token-exchange"))
    parser.add_argument("--memory-id", default=os.getenv("AGENTCORE_MEMORY_ID", ""))
    parser.add_argument("--memory-event-expiry-days", type=int, default=int(os.getenv("AGENTCORE_MEMORY_EVENT_EXPIRY_DAYS", "30")))
    parser.add_argument("--authorizer-discovery-url", default=os.getenv("AGENTCORE_AUTHORIZER_DISCOVERY_URL"))
    parser.add_argument("--allowed-audience", default=os.getenv("AGENTCORE_ALLOWED_AUDIENCE", ""))
    parser.add_argument("--allowed-clients", default=os.getenv("AGENTCORE_ALLOWED_CLIENTS", ""))
    args = parser.parse_args()

    account_id = get_account_id(args.region)
    repository_uri = ensure_ecr_repository(args.region, args.repository_name)
    docker_login(args.region, account_id)
    image_uri = build_and_push(repository_uri, args.tag, args.platform)
    role_arn = ensure_execution_role(
        args.region, account_id, args.role_name, args.repository_name
    )
    allow_token_exchange_secret_access(args.region, args.role_name)

    client = boto3.client("bedrock-agentcore-control", region_name=args.region)
    existing = find_runtime(client, args.agent_name)
    existing_details = (
        client.get_agent_runtime(agentRuntimeId=existing["agentRuntimeId"])
        if existing
        else None
    )
    existing_env = dict((existing_details or {}).get("environmentVariables") or {})
    existing_auth = existing_authorizer_values(existing_details)
    memory_id = ensure_memory(
        args.region,
        args.agent_name,
        args.memory_id or existing_env.get("AGENTCORE_MEMORY_ID", ""),
        args.memory_event_expiry_days,
    )

    env = dict(existing_env)
    env.update({
        "AWS_REGION": args.region,
        "AWS_DEFAULT_REGION": args.region,
        "BEDROCK_MODEL_ID": args.bedrock_model_id,
        "AGENTCORE_TOKEN_PROVIDER_NAME": args.credential_provider_name,
        "MCP_SERVER_URL": args.mcp_url or existing_env.get("MCP_SERVER_URL", ""),
        "MCP_TRANSPORT": args.mcp_transport or existing_env.get("MCP_TRANSPORT", "streamable-http"),
        "MCP_OAUTH_SCOPES": args.mcp_scopes or existing_env.get("MCP_OAUTH_SCOPES", ""),
        "MCP_OAUTH_RESOURCES": args.mcp_resources or existing_env.get("MCP_OAUTH_RESOURCES", ""),
        "MCP_OAUTH_AUDIENCES": args.mcp_audiences or existing_env.get("MCP_OAUTH_AUDIENCES", ""),
        "AZURE_MCP_SERVER_NAME": existing_env.get("AZURE_MCP_SERVER_NAME", "azure_graph"),
        "AZURE_MCP_SERVER_URL": args.azure_mcp_url or existing_env.get("AZURE_MCP_SERVER_URL", ""),
        "AZURE_MCP_TRANSPORT": args.azure_mcp_transport or existing_env.get("AZURE_MCP_TRANSPORT", "streamable-http"),
        "AZURE_MCP_OAUTH_SCOPES": args.azure_mcp_scopes or existing_env.get("AZURE_MCP_OAUTH_SCOPES", ""),
        "AZURE_MCP_OAUTH_RESOURCES": args.azure_mcp_resources or existing_env.get("AZURE_MCP_OAUTH_RESOURCES", ""),
        "AZURE_MCP_OAUTH_AUDIENCES": args.azure_mcp_audiences or existing_env.get("AZURE_MCP_OAUTH_AUDIENCES", ""),
        "PING_USERS_MCP_SERVER_NAME": existing_env.get("PING_USERS_MCP_SERVER_NAME", "pingone_users"),
        "PING_USERS_MCP_SERVER_URL": args.ping_users_mcp_url or existing_env.get("PING_USERS_MCP_SERVER_URL", ""),
        "PING_USERS_MCP_TRANSPORT": args.ping_users_mcp_transport or existing_env.get("PING_USERS_MCP_TRANSPORT", "streamable-http"),
        "PING_USERS_MCP_OAUTH_SCOPES": args.ping_users_mcp_scopes or existing_env.get("PING_USERS_MCP_OAUTH_SCOPES", ""),
        "PING_USERS_MCP_OAUTH_RESOURCES": args.ping_users_mcp_resources or existing_env.get("PING_USERS_MCP_OAUTH_RESOURCES", ""),
        "PING_USERS_MCP_OAUTH_AUDIENCES": args.ping_users_mcp_audiences or existing_env.get("PING_USERS_MCP_OAUTH_AUDIENCES", ""),
        "AGENTCORE_MEMORY_ID": memory_id,
        "AGENTCORE_MEMORY_MAX_RECORDS": existing_env.get("AGENTCORE_MEMORY_MAX_RECORDS", "10"),
    })

    authorizer_discovery_url = (
        args.authorizer_discovery_url or existing_auth["discovery_url"] or None
    )
    allowed_audience = csv(args.allowed_audience or existing_auth["allowed_audience"])
    allowed_clients = csv(args.allowed_clients or existing_auth["allowed_clients"])

    payload = runtime_payload(
        image_uri=image_uri,
        role_arn=role_arn,
        env=env,
        authorizer_discovery_url=authorizer_discovery_url,
        allowed_audience=allowed_audience,
        allowed_clients=allowed_clients,
    )

    if existing:
        runtime_id = existing["agentRuntimeId"]
        env["AGENTCORE_WORKLOAD_NAME"] = runtime_id
        payload = runtime_payload(
            image_uri=image_uri,
            role_arn=role_arn,
            env=env,
            authorizer_discovery_url=authorizer_discovery_url,
            allowed_audience=allowed_audience,
            allowed_clients=allowed_clients,
        )
        response = client.update_agent_runtime(
            agentRuntimeId=runtime_id,
            description="Account Provisioning Agent using Strands and AgentCore Identity token exchange.",
            **payload,
        )
    else:
        response = client.create_agent_runtime(
            agentRuntimeName=args.agent_name,
            description="Account Provisioning Agent using Strands and AgentCore Identity token exchange.",
            clientToken=f"account-provisioning-{uuid.uuid4().hex}",
            **payload,
        )
        runtime_id = response["agentRuntimeId"]
        wait_for_ready(client, runtime_id)
        env["AGENTCORE_WORKLOAD_NAME"] = runtime_id
        payload = runtime_payload(
            image_uri=image_uri,
            role_arn=role_arn,
            env=env,
            authorizer_discovery_url=authorizer_discovery_url,
            allowed_audience=allowed_audience,
            allowed_clients=allowed_clients,
        )
        client.update_agent_runtime(
            agentRuntimeId=runtime_id,
            description="Account Provisioning Agent using Strands and AgentCore Identity token exchange.",
            **payload,
        )

    runtime = wait_for_ready(client, runtime_id)
    output = {
        "agentRuntimeId": runtime_id,
        "agentRuntimeArn": runtime["agentRuntimeArn"],
        "agentRuntimeVersion": runtime["agentRuntimeVersion"],
        "imageUri": image_uri,
        "memoryId": memory_id,
        "region": args.region,
    }
    Path("deploy-output.json").write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
