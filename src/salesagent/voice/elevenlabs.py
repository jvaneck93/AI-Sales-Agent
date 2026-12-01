"""ElevenLabs Agents API: agent check and creation, fetching a finished conversation.

Endpoints and fields: see docs/koppelingen.md. Not tested against the live API yet.
"""

import httpx

API = "https://api.elevenlabs.io/v1/convai"
OUTBOUND_PATHS = {
    "twilio": "/twilio/outbound-call",
    "sip_trunk": "/sip-trunk/outbound-call",
}
# The agent's first message must speak our disclosure (hard rule 4).
DISCLOSURE_PLACEHOLDERS = ("{{eerste_bericht}}", "{{ai_melding}}")


class ElevenLabsError(Exception):
    """A call to ElevenLabs failed. Message is Dutch and holds no personal data."""


def outbound_url(telephony: str) -> str:
    path = OUTBOUND_PATHS.get(telephony)
    if path is None:
        raise ElevenLabsError(
            f"ELEVENLABS_TELEPHONY moet twilio of sip_trunk zijn, niet '{telephony}'."
        )
    return API + path


class ElevenLabsClient:
    def __init__(self, api_key: str, http_client: httpx.Client | None = None) -> None:
        if not api_key:
            raise ElevenLabsError("Geen ELEVENLABS_API_KEY ingesteld.")
        self._headers = {"xi-api-key": api_key}
        self._http = http_client or httpx.Client(timeout=30)

    def _get(self, path: str) -> dict:
        response = self._http.get(API + path, headers=self._headers)
        if response.status_code == 404:
            raise ElevenLabsError("Niet gevonden bij ElevenLabs (controleer het ID).")
        if response.status_code in (401, 403):
            raise ElevenLabsError("ElevenLabs weigert de API-sleutel.")
        if response.status_code != 200:
            raise ElevenLabsError(f"ElevenLabs gaf status {response.status_code}.")
        return response.json()

    def get_agent(self, agent_id: str) -> dict:
        return self._get(f"/agents/{agent_id}")

    def get_conversation(self, conversation_id: str) -> dict:
        return self._get(f"/conversations/{conversation_id}")

    def create_agent(self, body: dict) -> str:
        response = self._http.post(API + "/agents/create", json=body, headers=self._headers)
        if response.status_code != 200:
            detail = response.text[:300] if response.status_code == 422 else ""
            raise ElevenLabsError(
                f"Agent aanmaken mislukt (status {response.status_code}). {detail}".strip()
            )
        return response.json()["agent_id"]


def agent_problems(agent: dict) -> list[str]:
    """Why this agent configuration may not be used for calls (empty = fine)."""
    problems = []
    config = (agent.get("conversation_config") or {}).get("agent") or {}
    first = config.get("first_message") or ""
    if not any(p in first for p in DISCLOSURE_PLACEHOLDERS):
        problems.append(
            "Het eerste bericht van de agent moet {{eerste_bericht}} zijn, zodat de AI-melding "
            "altijd als eerste wordt uitgesproken."
        )
    if config.get("language") not in (None, "nl"):
        problems.append("De taal van de agent moet Nederlands (nl) zijn.")
    return problems


def agent_definition(system_prompt: str, data_collection: dict, name: str) -> dict:
    """Body for POST /v1/convai/agents/create."""
    return {
        "name": name,
        "conversation_config": {
            "agent": {
                "first_message": "{{eerste_bericht}}",
                "language": "nl",
                "prompt": {"prompt": system_prompt},
            },
        },
        "platform_settings": {
            "data_collection": {
                key: {"type": spec["type"], "description": spec["description"]}
                for key, spec in data_collection.items()
            }
        },
    }


def as_post_call_payload(conversation: dict) -> dict:
    """A fetched conversation in the shape of the post-call webhook, for one code path."""
    return {"type": "post_call_transcription", "data": conversation}
