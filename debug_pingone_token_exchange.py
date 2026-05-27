import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

import boto3


REGION = os.getenv("AWS_REGION", "us-west-2")
PROVIDER_NAME = os.getenv("AGENTCORE_TOKEN_PROVIDER_NAME", "agentcore-token-exchange")
TOKEN_ENDPOINT = (
    "https://auth.pingone.com/80c00c61-ccaf-46b2-af27-3b724f255ed0/as/token"
)


def csv_env(name: str) -> list[str]:
    raw = os.getenv(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def get_client_credentials() -> tuple[str, str]:
    control = boto3.client("bedrock-agentcore-control", region_name=REGION)
    secrets = boto3.client("secretsmanager", region_name=REGION)
    provider = control.get_oauth2_credential_provider(name=PROVIDER_NAME)
    custom = provider["oauth2ProviderConfigOutput"]["customOauth2ProviderConfig"]
    secret_arn = provider["clientSecretArn"]["secretArn"]
    secret_string = secrets.get_secret_value(SecretId=secret_arn)["SecretString"]
    return custom["clientId"], json.loads(secret_string)["client_secret"]


def main() -> None:
    subject_token = os.getenv("SUBJECT_TOKEN")
    if not subject_token:
        raise SystemExit("Set SUBJECT_TOKEN to the inbound PingOne access token.")

    client_id, client_secret = get_client_credentials()
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": subject_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
    }

    scopes = csv_env("MCP_OAUTH_SCOPES") or [
        "aws-identity-center:read",
        "aws-identity-center:write",
    ]
    data["scope"] = " ".join(scopes)

    resources = csv_env("MCP_OAUTH_RESOURCES")
    if resources:
        data["resource"] = resources[0]

    audiences = csv_env("MCP_OAUTH_AUDIENCES")
    if audiences:
        data["audience"] = audiences[0]

    request = urllib.request.Request(
        TOKEN_ENDPOINT,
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
            print(
                json.dumps(
                    {
                        "status": response.status,
                        "token_type": body.get("token_type"),
                        "expires_in": body.get("expires_in"),
                        "scope": body.get("scope"),
                        "has_access_token": bool(body.get("access_token")),
                    },
                    indent=2,
                )
            )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body[:500]}
        print(
            json.dumps(
                {
                    "status": exc.code,
                    "error": parsed.get("error"),
                    "error_description": parsed.get("error_description"),
                    "correlation": parsed.get("correlationId"),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
