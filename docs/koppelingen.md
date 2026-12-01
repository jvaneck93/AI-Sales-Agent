# Koppelingen

Per externe koppeling: welke endpoints en versies gebruikt worden en waar dat is nagelezen.

## KvK Basisprofiel API (rechtsvorm)

- Code: `src/salesagent/compliance/kvk.py` (`KvkApiClient`)
- Endpoint: `GET {KVK_API_BASE_URL}/basisprofielen/{kvkNummer}`, standaard `https://api.kvk.nl/api/v1`
- Authenticatie: header `apikey` met `KVK_API_KEY` uit `.env`
- Gebruikt veld: `_embedded.eigenaar.rechtsvorm`, met `_embedded.eigenaar.uitgebreideRechtsvorm` als terugval
- Foutafhandeling: 404 betekent "niet gevonden"; elke andere fout geeft een `KvkError`. In beide
  gevallen blijft de rechtsvorm onbekend en wordt het bedrijf niet gebeld.

**Status: niet geverifieerd.** De ontwikkelomgeving kon `developers.kvk.nl` en `api.kvk.nl` niet
bereiken (netwerkbeleid), dus endpoint en veldnamen zijn niet tegen de actuele documentatie of de
live API gecontroleerd. De client is alleen getest met nagebootste antwoorden. Controleer dit tegen
de documentatie en de KvK-testomgeving voordat de sleutel in gebruik gaat. Een afwijkende
veldnaam leidt tot "onbekend" (niet bellen), niet tot onterecht bellen.

## Anthropic (research en analyse van opnames)

Nagelezen op 27-11-2026 in de actuele Anthropic-documentatie (Messages API, server tools,
structured outputs). Python SDK `anthropic>=2.14`. Model via `ANTHROPIC_MODEL`, standaard
`claude-opus-5-5`.

**Research** (`src/salesagent/enrichment/research.py`, `ClaudeResearchProvider`)

- `client.messages.stream(...)` met `get_final_message()`, `max_tokens=16000`,
  `output_config={"effort": "medium"}`
- Server tools: `web_search_20260209` (max 6 zoekopdrachten, `user_location` NL) en
  `web_fetch_20260209` (max 4). Het hulpmiddel "HTTP" uit `prompts/research_prompt.md` is web fetch.
- `stop_reason == "pause_turn"`: het gesprek wordt hervat (maximaal 4 keer).
  `stop_reason == "refusal"`: mislukt, netjes gelogd, geen profiel.
- Uitvoer: JSON uit de tekst, gevalideerd met pydantic (`ResearchProfile`). Ongeldige JSON = mislukt.
- Kosten per profiel uit `usage` (tokens en `server_tool_use.web_search_requests`), omgerekend met
  `USD_TO_EUR`. **Controleer de prijzen in `PRICES_USD` tegen de actuele prijslijst** voordat je
  op de kostencijfers stuurt.
- Prompt-versie: eerste 8 tekens van de SHA-256 van de systeemprompt.

**Opnames** (`src/salesagent/recordings/features.py`, `ClaudeExtractor`)

- `client.messages.create(...)` met `output_config={"effort": "low", "format": {"type":
  "json_schema", "schema": SCHEMA}}` (structured outputs).
- Het model krijgt alleen het gepseudonimiseerde transcript, nooit de CATI-uitkomst.

**Status: niet live getest.** Getest met een nagebootste client. Eerste echte run: een handvol
bedrijven, daarna kosten en kwaliteit controleren.

## ElevenLabs Agents (gesprekken)

Nagelezen op 01-12-2026 in de ElevenLabs Agents-documentatie en API-referentie (Twilio en
SIP-trunk outbound call, create agent, get agent, get conversation, dynamic variables,
data collection, post-call webhooks, server tools). Code: `src/salesagent/voice/elevenlabs.py`
en `src/salesagent/voice/providers.py`.

**Agent aanmaken en controleren**

- `POST https://api.elevenlabs.io/v1/convai/agents/create` (header `xi-api-key`) met
  `conversation_config.agent.first_message = "{{eerste_bericht}}"`, `language = "nl"`,
  `prompt.prompt` (onze systeemprompt) en `platform_settings.data_collection` (velden uit
  `voice/prompt.py`, `DATA_COLLECTION`, met `type` en `description`). Antwoord: `agent_id`.
  Opdracht: `salesagent agent aanmaken` of de knop op de pagina Agent en testset.
- `GET /v1/convai/agents/{agent_id}`: vlak voor het eerste gesprek controleert de provider dat
  `first_message` `{{eerste_bericht}}` bevat en de taal `nl` is. Anders wordt er niet gebeld
  (harde regel 4). Opdracht: `salesagent agent controleren`.
- De stem kies je in ElevenLabs zelf. Kies een stem die Nederlands spreekt.

**Gesprek starten** (`ElevenLabsProvider`)

- `ELEVENLABS_TELEPHONY=twilio`: `POST /v1/convai/twilio/outbound-call`.
  `ELEVENLABS_TELEPHONY=sip_trunk`: `POST /v1/convai/sip-trunk/outbound-call`.
- Body: `agent_id`, `agent_phone_number_id`, `to_number`,
  `conversation_initiation_client_data.dynamic_variables` (zie `voice/payload.py`).
  Geen `conversation_config_override`: daarvoor moeten overrides in de agent aan staan. De
  AI-melding komt via de variabele `eerste_bericht` en de controle hierboven.
- Antwoord: `success`, `conversation_id` (en bij Twilio `callSid`). Alles behalve
  `success: true` = niet gestart.
- Volgorde van de veiligheidsstops: `DRY_RUN=true` weigert; nummer op `TEST_BLOCK_NUMBERS`
  weigert; is `TEST_ONLY_NUMBERS` gevuld, dan weigert elk ander nummer (ook in een belronde);
  geen API-sleutel, agent-ID of telefoonnummer-ID weigert; agent zonder AI-melding weigert.
  Daarnaast controleren testgesprek en belronde de beltijden.

**Na het gesprek: ophalen** (`operations/testcall.py`, `fetch_results`)

- `GET /v1/convai/conversations/{conversation_id}`. Gebruikt: `status` (`initiated`,
  `in-progress`, `processing`, `done`, `failed`; verwerkt bij `done` en `failed`), `transcript`
  (`role`, `message`, `time_in_call_secs`), `metadata.call_duration_secs`,
  `analysis.transcript_summary`, `analysis.data_collection_results`,
  `conversation_initiation_client_data.dynamic_variables.attempt_id`.
- Zo hoeft er niets op deze pc vanaf internet bereikbaar te zijn. Opdracht:
  `salesagent gesprekken ophalen`, of de knop Resultaat ophalen bij het gesprek.
- Het gekozen afspraakmoment komt terug als gesproken tekst (`appointment_slot`) en wordt via
  `afspraakmoment_sleutels` aan het juiste moment gekoppeld en daarna ingepland.

**Na het gesprek: webhook (alternatief)** (`POST /webhooks/elevenlabs`, `operations/postcall.py`)

- Type `post_call_transcription`. Handtekening `ElevenLabs-Signature: t=<unix>,v0=<hex>` met
  HMAC-SHA256 over `"{t}." + body`, geheim `ELEVENLABS_WEBHOOK_SECRET`, tolerantie 30 minuten.
- Zelfde verwerking als bij ophalen. Idempotent: twee keer verwerken doet niets dubbel.
- Vereist een publieke URL van deze server; niet nodig voor lokaal gebruik.

**Tools tijdens het gesprek (uit, `ELEVENLABS_TOOLS_ENABLED=false`)** (`api/voice_api.py`)

- `POST /api/tools/afspraakmomenten`, `/api/tools/afspraak-inplannen`,
  `/api/tools/verzet-registreren`, header `X-Tool-Secret`. Vereist een publieke URL. Zonder
  tools stelt de agent de momenten uit de variabelen voor en wordt na het gesprek ingepland;
  verzet wordt na het gesprek geregistreerd (bij twijfel: alles).

**Status: niet live getest.** Getest met nagebootste HTTP-antwoorden en de simulator. Nog te
controleren bij het eerste echte testgesprek: dat de Twilio-route zonder overrides de
`{{eerste_bericht}}` uitspreekt, dat `data_collection_results` de verwachte velden en types
teruggeeft, en de kosten per minuut (`metadata`) voor de kostenregistratie.
