"""OpenAI-compatible chat completions via the openai client library. Error classes follow the
plan: retry 429/5xx/network with backoff, one token refresh on 401, context-length -> forced
clear, everything else goes to the human."""
from __future__ import annotations

import openai
from openai import AsyncOpenAI


class ContextLengthError(Exception):
    pass


class RetryableError(Exception):
    pass


class AuthError(Exception):
    pass


class UnknownLLMError(Exception):
    pass


class LLM:
    def __init__(self, cfg, tokens):
        self.cfg, self.tokens = cfg, tokens

    async def _client(self, token=None):
        return AsyncOpenAI(base_url=self.cfg.llm.base_url, api_key=(token or await self.tokens.get()) or "none",
                           max_retries=0, timeout=600)

    async def complete(self, messages):
        """-> (text, usage dict). Raises ContextLengthError/RetryableError/AuthError/UnknownLLMError."""
        client = await self._client()
        try:
            r = await client.chat.completions.create(model=self.cfg.llm.model, messages=messages)
        except openai.AuthenticationError as e:
            raise AuthError(str(e))
        except (openai.RateLimitError, openai.InternalServerError, openai.APIConnectionError, openai.APITimeoutError) as e:
            raise RetryableError(str(e))
        except openai.BadRequestError as e:
            text = str(e).lower()
            if "context" in text and ("length" in text or "window" in text) or "maximum context" in text or getattr(e, "code", "") == "context_length_exceeded":
                raise ContextLengthError(str(e))
            raise UnknownLLMError(str(e))
        except openai.OpenAIError as e:
            raise UnknownLLMError("%s: %s" % (type(e).__name__, e))
        u = r.usage
        cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        usage = {"input": getattr(u, "prompt_tokens", 0) or 0, "cached": cached, "output": getattr(u, "completion_tokens", 0) or 0}
        return (r.choices[0].message.content or ""), usage

    async def list_models(self):
        try:
            return sorted(m.id for m in (await (await self._client()).models.list()).data)
        except Exception:
            return []
