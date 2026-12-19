"""The model behind the assistant, reached through Amazon Bedrock's Converse API.

Everything else in the assistant talks to a ModelClient, so tests can plug in a
scripted fake and CI never calls AWS. Prompts and answers are never logged."""
import logging
import os
from typing import Protocol

log = logging.getLogger("assistant")


class ModelUnavailable(Exception):
    """The model could not be reached or refused the call."""


class ModelClient(Protocol):
    def converse(self, system: str, messages: list, tools: list) -> dict:
        """Return a Converse-shaped answer: {"output": {"message": ...}, "stopReason": ...,
        "usage": {"inputTokens": n, "outputTokens": n}}."""


class BedrockClient:
    def __init__(self, model_id, region, max_tokens=1024, thinking="disabled"):
        import boto3  # imported here so the app starts without it when AI is off
        from botocore.config import Config

        self.model_id = model_id
        self.max_tokens = max_tokens
        # Newer Claude models think by default, which rules out temperature 0 and adds
        # latency. Front desk lookups do not need it. Set AI_THINKING to "" to leave the
        # model's default alone (for a model that rejects the field).
        self.extra = {"thinking": {"type": thinking}} if thinking else {}
        self.client = boto3.client(
            "bedrock-runtime", region_name=region,
            config=Config(connect_timeout=5, read_timeout=60, retries={"max_attempts": 2}),
        )

    def converse(self, system, messages, tools):
        from botocore.exceptions import BotoCoreError, ClientError

        request = {
            "modelId": self.model_id,
            "system": [{"text": system}],
            "messages": messages,
            "toolConfig": {"tools": [{"toolSpec": t} for t in tools]},
            "inferenceConfig": {"maxTokens": self.max_tokens, "temperature": 0},
        }
        if self.extra:
            request["additionalModelRequestFields"] = self.extra
        try:
            return self.client.converse(**request)
        except ClientError as exc:
            # The error code only: the message can echo parts of the request.
            log.error("bedrock call failed: %s", exc.response.get("Error", {}).get("Code"))
            raise ModelUnavailable() from exc
        except BotoCoreError as exc:
            log.error("bedrock call failed: %s", type(exc).__name__)
            raise ModelUnavailable() from exc


_client = None


def get_model_client():
    """The configured client, or None when the assistant is switched off.

    AI_ENABLED=true turns it on. AI_MODEL_ID is a Bedrock model or inference profile id,
    and AWS credentials come from the usual chain (on the cluster, the pod's web identity)."""
    global _client
    if os.getenv("AI_ENABLED", "false").lower() != "true":
        return None
    if _client is None:
        model_id = os.getenv("AI_MODEL_ID")
        region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
        if not model_id or not region:
            log.error("AI_ENABLED is set but AI_MODEL_ID or AWS_REGION is missing")
            return None
        _client = BedrockClient(model_id, region, int(os.getenv("AI_MAX_TOKENS", "1024")),
                                os.getenv("AI_THINKING", "disabled"))
    return _client
