"""Talks to Ollama, which runs the AI models on this computer. Nothing is sent anywhere else."""
import json

import httpx

from ..config import COACH_MODEL, OLLAMA_URL, SEARCH_MODEL


class CoachUnavailable(Exception):
    """The AI can't answer right now. The message is written for the user."""


class Ollama:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        # trust_env: a proxy set on this computer must not see people's questions.
        self.http = httpx.Client(base_url=OLLAMA_URL, timeout=httpx.Timeout(90, connect=3), trust_env=False, transport=transport)

    def _post(self, path: str, body: dict) -> dict:
        try:
            reply = self.http.post(path, json=body)
            if reply.status_code == 404:
                raise CoachUnavailable(f"The Coach's AI model isn't installed. Run: ollama pull {body['model']}")
            return reply.raise_for_status().json()
        except httpx.TimeoutException:
            raise CoachUnavailable("The Coach took too long to answer. Please try again.") from None
        except (httpx.HTTPError, ValueError):
            raise CoachUnavailable("The Coach is offline. It needs Ollama running on the server.") from None

    def embed(self, texts: list[str]) -> list[list[float]]:
        # On the processor, so it doesn't push the bigger model out of the graphics card's memory.
        return self._post("/api/embed", {"model": SEARCH_MODEL, "input": texts, "options": {"num_gpu": 0}})["embeddings"]

    def fill_in(self, messages: list[dict], form: dict) -> dict:
        """The model's reply as a filled-in form, described by a JSON schema. Empty if it didn't finish."""
        reply = self._post("/api/chat", {
            "model": COACH_MODEL, "messages": messages, "stream": False, "think": False, "format": form, "keep_alive": "10m",
            "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 500}})
        try:
            return json.loads(reply["message"]["content"])
        except ValueError:
            return {}
