# Account Provisioning Agent

This project defines an AWS Strands agent packaged for AWS Bedrock AgentCore
Runtime in `us-west-2`.

The agent uses the existing AgentCore Identity OAuth credential provider named
`agentcore-token-exchange` to perform `ON_BEHALF_OF_TOKEN_EXCHANGE` and passes
the resulting downstream access token to the MCP server as a bearer token.

## Configure

Set the downstream MCP server details before deployment:

```bash
export MCP_SERVER_URL="https://your-mcp-server.example.com/mcp"
export MCP_TRANSPORT="streamable-http"
export MCP_OAUTH_SCOPES="scope1,scope2"
```

For AgentCore to automatically pass `WorkloadAccessToken` to the runtime, also
configure inbound JWT authorization:

```bash
export AGENTCORE_AUTHORIZER_DISCOVERY_URL="https://issuer.example.com/.well-known/openid-configuration"
export AGENTCORE_ALLOWED_AUDIENCE="your-audience"
export AGENTCORE_ALLOWED_CLIENTS="your-client-id"
```

If those values are not available yet, the agent can still be deployed and later
updated by rerunning `deploy.py` with the environment variables set. For local or
test invocations, the runtime also supports a payload `subject_token` fallback
when `AGENTCORE_WORKLOAD_NAME` is set.

## Deploy

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python deploy.py --region us-west-2
```

The deploy script:

- Builds and pushes the container to ECR.
- Creates or updates the AgentCore execution IAM role.
- Creates or updates the AgentCore runtime using HTTP protocol.
- Writes the deployed runtime metadata to `deploy-output.json`.

## Runtime Flow

1. AgentCore Runtime validates the inbound JWT when authorizer settings are
   configured.
2. AgentCore passes `WorkloadAccessToken` to the runtime.
3. The agent calls `GetResourceOauth2Token` with
   `oauth2Flow=ON_BEHALF_OF_TOKEN_EXCHANGE` and
   `resourceCredentialProviderName=agentcore-token-exchange`.
4. The returned downstream access token is sent to the MCP server.
5. Strands loads the MCP tools and uses them to satisfy account provisioning
   requests.
