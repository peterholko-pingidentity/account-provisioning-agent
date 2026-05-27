import argparse
import json
import os
import uuid
from typing import Any

import boto3


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "us-west-2"))
    parser.add_argument("--runtime-arn", default=os.getenv("AGENT_RUNTIME_ARN"))
    parser.add_argument("--bearer-token", default=os.getenv("SUBJECT_TOKEN"))
    parser.add_argument("--session-id", default=os.getenv("AGENT_RUNTIME_SESSION_ID"))
    parser.add_argument("--stream-progress", action="store_true")
    parser.add_argument("prompt")
    args = parser.parse_args()

    if not args.runtime_arn:
        raise SystemExit("Provide --runtime-arn or AGENT_RUNTIME_ARN.")

    client = boto3.client("bedrock-agentcore", region_name=args.region)
    payload: dict[str, Any] = {"prompt": args.prompt}
    if args.stream_progress:
        payload["stream_progress"] = True
    if args.bearer_token:
        payload["subject_token"] = args.bearer_token

    response = client.invoke_agent_runtime(
        agentRuntimeArn=args.runtime_arn,
        payload=json.dumps(payload).encode("utf-8"),
        qualifier="DEFAULT",
        runtimeSessionId=args.session_id or str(uuid.uuid4()),
        contentType="application/json",
        accept="application/json",
    )
    body = response["response"].read().decode("utf-8")
    print(body)


if __name__ == "__main__":
    main()
