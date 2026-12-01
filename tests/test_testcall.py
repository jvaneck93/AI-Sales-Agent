"""Test call to the owner's own number. Nothing is called for real: HTTP is mocked."""

from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select

from salesagent.compliance.register import register_objection
from salesagent.config import Settings, get_settings
from salesagent.models import (
    TEST_KVK,
    Appointment,
    Brand,
    CallAttempt,
    CampaignLead,
    Company,
    Consent,
    ConsentType,
    LegalForm,
)
from salesagent.operations.campaigns import MockKvkClient, create_campaign, prepare_round
from salesagent.operations.postcall import _resolve_slot
from salesagent.operations.testcall import (
    TestCallError,
    fetch_results,
    place_test_call,
    readiness,
)
from salesagent.voice.elevenlabs import ElevenLabsClient, agent_definition, agent_problems
from salesagent.voice.prompt import DATA_COLLECTION
from salesagent.voice.providers import ElevenLabsProvider

# Monday 10:00 Amsterdam, inside the call window.
NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
NUMBER = "0612345678"  # fictional
E164 = "+31612345678"
AGENT = {
    "conversation_config": {"agent": {"first_message": "{{eerste_bericht}}", "language": "nl"}}
}


def ready_settings(**overrides) -> Settings:
    values = {
        "dry_run": False,
        "elevenlabs_api_key": "secret",
        "elevenlabs_agent_id": "agent_1",
        "elevenlabs_phone_number_id": "phnum_1",
        "elevenlabs_telephony": "twilio",
        "test_only_numbers": NUMBER,
    }
    return Settings(_env_file=None, **(values | overrides))


class FakeElevenLabs:
    """Mock transport: agent, outbound call and conversation endpoints."""

    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.conversation: dict = {"status": "in-progress"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        import json

        path = request.url.path
        if request.method == "GET" and path.endswith("/agents/agent_1"):
            return httpx.Response(200, json=AGENT)
        if request.method == "POST" and path.endswith("/twilio/outbound-call"):
            self.posted.append(json.loads(request.content))
            return httpx.Response(200, json={"success": True, "conversation_id": "conv_1"})
        if request.method == "GET" and path.endswith("/conversations/conv_1"):
            return httpx.Response(200, json=self.conversation)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def test_dry_run_creates_test_company_with_consent(session):
    result = place_test_call(session, NUMBER, now=NOW)
    assert not result.started
    attempt = result.attempt
    assert attempt.outcome == "dry run" and attempt.dry_run
    company = session.scalar(select(Company).where(Company.kvk_number == TEST_KVK))
    assert company.phone == E164 and company.legal_form is LegalForm.UNKNOWN
    consent = session.scalar(select(Consent).where(Consent.type == ConsentType.OPT_IN))
    assert consent.phone == E164 and consent.source.startswith("eigen telefoonnummer")
    assert "Toestemming" in attempt.basis_detail  # hard rule 3: why this call was allowed
    # A brand with an account manager is created when there is none: moments to propose.
    assert session.scalar(select(Brand)).name == "Testmerk"
    request = result.request
    variables = request["conversation_initiation_client_data"]["dynamic_variables"]
    assert request["to_number"] == E164
    assert "conversation_config_override" not in request["conversation_initiation_client_data"]
    assert "AI-assistent" in variables["eerste_bericht"]
    assert variables["afspraakmoment_sleutels"].count("@") == 3
    assert variables["aantal_voertuigen"] == 3

    # A second run reuses the company and consent.
    place_test_call(session, NUMBER, now=NOW)
    assert len(session.scalars(select(Company)).all()) == 1
    assert len(session.scalars(select(Consent)).all()) == 1


def test_real_call_refused_until_everything_is_ready(session):
    fake = FakeElevenLabs()
    with pytest.raises(TestCallError, match="DRY_RUN=false"):
        place_test_call(session, NUMBER, real=True, settings=ready_settings(dry_run=True), now=NOW)
    with pytest.raises(TestCallError, match="TEST_ONLY_NUMBERS"):
        place_test_call(session, "0687654321", real=True, settings=ready_settings(), now=NOW)
    saturday = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    with pytest.raises(TestCallError, match="beltijden"):
        place_test_call(session, NUMBER, real=True, settings=ready_settings(), now=saturday)
    assert fake.posted == []
    assert session.scalars(select(CallAttempt)).all() == []

    labels = {c.label: c.ok for c in readiness(NUMBER, ready_settings(), NOW)}
    assert all(labels.values()), labels


def test_objection_blocks_the_test_call(session):
    place_test_call(session, NUMBER, now=NOW)
    company = session.scalar(select(Company).where(Company.kvk_number == TEST_KVK))
    register_objection(session, source="test", company=company)
    with pytest.raises(TestCallError, match="Verzet"):
        place_test_call(session, NUMBER, now=NOW)


def test_real_call_then_fetch_result_books_the_appointment(session):
    fake = FakeElevenLabs()
    settings = ready_settings()
    provider = ElevenLabsProvider(
        "secret",
        dry_run=False,
        blocked_numbers=frozenset(),
        only_numbers=settings.test_only,
        agent_id="agent_1",
        telephony="twilio",
        http_client=fake.client(),
    )
    result = place_test_call(
        session, NUMBER, real=True, settings=settings, provider=provider, now=NOW
    )
    assert result.started, result.message
    assert fake.posted[0]["to_number"] == E164
    attempt = result.attempt
    assert attempt.external_call_id == "conv_1" and not attempt.dry_run

    client = ElevenLabsClient("secret", fake.client())
    report = fetch_results(session, client, now=NOW)
    assert (report.processed, report.pending) == (0, 1)  # still in progress

    variables = fake.posted[0]["conversation_initiation_client_data"]["dynamic_variables"]
    first_moment = variables["afspraakmomenten"].split(" | ")[0]
    fake.conversation = {
        "conversation_id": "conv_1",
        "status": "done",
        "transcript": [
            {"role": "agent", "message": variables["eerste_bericht"], "time_in_call_secs": 0},
            {"role": "user", "message": "Ja, dat eerste moment past.", "time_in_call_secs": 6},
        ],
        "metadata": {"call_duration_secs": 48},
        "analysis": {
            "transcript_summary": "Afspraak gemaakt.",
            "data_collection_results": {
                "outcome": {"data_collection_id": "outcome", "value": "afspraak"},
                "appointment_slot": {"value": first_moment},
                "decision_maker_reached": {"value": "true"},
                "objections": {"value": ""},
            },
        },
        "conversation_initiation_client_data": {"dynamic_variables": variables},
    }
    report = fetch_results(session, client, now=NOW)
    assert report.processed == 1
    assert attempt.outcome == "afspraak"
    assert attempt.ai_disclosure_given is True
    assert attempt.analysis["decision_maker_reached"] is True
    appointment = session.scalar(select(Appointment))
    assert appointment is not None and appointment.call_attempt_id == attempt.id
    key = variables["afspraakmoment_sleutels"].split(" | ")[0]
    assert appointment.starts_at == datetime.fromisoformat(key.split("@", 1)[1])
    # Fetching again does nothing: the attempt is finished.
    assert fetch_results(session, client, now=NOW).processed == 0


def test_resolve_slot_from_spoken_text():
    attempt = CallAttempt(
        payload={
            "conversation_initiation_client_data": {
                "dynamic_variables": {
                    "afspraakmomenten": "dinsdag 1 december om 10:00 | "
                    "woensdag 2 december om 14:00",
                    "afspraakmoment_sleutels": "1@2026-12-01T09:00:00+00:00 | "
                    "1@2026-12-02T13:00:00+00:00",
                }
            }
        }
    )
    assert _resolve_slot(attempt, "woensdag 2 december om 14:00") == "1@2026-12-02T13:00:00+00:00"
    assert _resolve_slot(attempt, "1@2026-12-01T09:00:00+00:00") == "1@2026-12-01T09:00:00+00:00"
    assert _resolve_slot(attempt, "") is None


def test_test_company_is_never_in_a_round(session, make_company):
    place_test_call(session, NUMBER, now=NOW)
    make_company()
    brand = session.scalar(select(Brand))
    campaign = create_campaign(session, brand, "Ronde 1")
    prepare_round(session, campaign, MockKvkClient(session), now=NOW)
    companies = {lead.company.kvk_number for lead in session.scalars(select(CampaignLead))}
    assert TEST_KVK not in companies and companies


def test_agent_definition_passes_our_own_check():
    body = agent_definition("prompt", DATA_COLLECTION, "Testagent")
    assert agent_problems(body) == []
    assert body["platform_settings"]["data_collection"]["outcome"]["type"] == "string"
    assert agent_problems({"conversation_config": {"agent": {"first_message": "Hoi"}}})


def test_cli_test_call_dry_run(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from salesagent import cli

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "")
    get_settings.cache_clear()
    try:
        runner = CliRunner()
        assert runner.invoke(cli.app, ["db", "init"]).exit_code == 0
        result = runner.invoke(cli.app, ["testgesprek", NUMBER, "--ja"])
        assert result.exit_code == 0, result.output
        assert "ontbreekt" in result.output  # readiness list shows what is missing
        assert "Droge run" in result.output
        assert "/v1/convai/twilio/outbound-call" in result.output
        assert E164 not in result.output  # number masked
        result = runner.invoke(cli.app, ["testgesprek", NUMBER, "--ja", "--echt"])
        assert result.exit_code == 1
        assert "Nog niet klaar" in result.output
    finally:
        get_settings.cache_clear()
