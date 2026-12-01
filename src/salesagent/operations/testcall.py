"""Test call to the owner's own number, before going live.

A fixed test company (KvK ``TEST_KVK``) holds the number. The basis for calling is
consent recorded when the owner confirms the number is their own (hard rule 3). The
test company is never part of a call round. A real call needs every safety stop:
DRY_RUN=false, the number on TEST_ONLY_NUMBERS, an agent whose first message is our
AI disclosure, and the call window.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from salesagent.compliance.gate import CallNotAllowedError, start_call_attempt
from salesagent.compliance.register import register_opt_in
from salesagent.config import Settings, get_settings
from salesagent.enrichment.research import latest_profile
from salesagent.models import (
    TEST_KVK,
    AccountManager,
    Brand,
    CallAttempt,
    Campaign,
    CampaignStatus,
    Company,
    Consent,
    ConsentType,
    Contact,
    LegalForm,
    Vehicle,
    utcnow,
)
from salesagent.normalize import normalize_phone
from salesagent.operations.dialer import within_call_window
from salesagent.operations.postcall import process_post_call
from salesagent.operations.tools import SessionCallTools
from salesagent.scheduling.calendar import LocalCalendar, pick_account_manager
from salesagent.voice.elevenlabs import (
    OUTBOUND_PATHS,
    ElevenLabsClient,
    ElevenLabsError,
    as_post_call_payload,
)
from salesagent.voice.payload import AgentConfigError, build_variables, elevenlabs_request
from salesagent.voice.providers import RealCallBlockedError, elevenlabs_provider_from_settings

TEST_COMPANY_NAME = "Testbedrijf"
TEST_CAMPAIGN_NAME = "Testgesprekken (eigen nummer)"
TEST_BRAND_NAME = "Testmerk"
CONSENT_SOURCE = "eigen telefoonnummer (testgesprek)"
FINISHED_STATUSES = ("done", "failed")


class TestCallError(Exception):
    """The test call cannot start. Message is Dutch and holds no phone number."""

    __test__ = False  # not a pytest test class


@dataclass
class Check:
    ok: bool
    label: str
    hint: str = ""


@dataclass
class TestCallResult:
    __test__ = False  # not a pytest test class
    attempt: CallAttempt
    request: dict
    started: bool
    message: str


def readiness(number: str, settings: Settings | None = None, now: datetime | None = None):
    """Everything a real test call needs, without contacting any service."""
    settings = settings or get_settings()
    normalized = normalize_phone(number or "")
    in_window, window_reason = within_call_window(now or utcnow(), settings)
    return [
        Check(
            bool(normalized), "Geldig telefoonnummer", "Bijvoorbeeld 0612345678 of +31612345678."
        ),
        Check(
            bool(normalized) and normalized in settings.test_only,
            "Nummer staat in TEST_ONLY_NUMBERS",
            "Zet in .env: TEST_ONLY_NUMBERS= gevolgd door je eigen nummer.",
        ),
        Check(
            not normalized or normalized not in settings.blocked_numbers,
            "Nummer staat niet op TEST_BLOCK_NUMBERS",
            "Haal het nummer van de testblokkade af.",
        ),
        Check(
            not settings.dry_run,
            "DRY_RUN=false",
            "Zet in .env: DRY_RUN=false (zet hem na het testen weer op true).",
        ),
        Check(
            bool(settings.elevenlabs_api_key),
            "ELEVENLABS_API_KEY ingevuld",
            "Maak een API-sleutel aan in ElevenLabs (Developers, API Keys).",
        ),
        Check(
            bool(settings.elevenlabs_agent_id),
            "ELEVENLABS_AGENT_ID ingevuld",
            "Knop Agent aanmaken in ElevenLabs, of: salesagent agent aanmaken",
        ),
        Check(
            bool(settings.elevenlabs_phone_number_id),
            "ELEVENLABS_PHONE_NUMBER_ID ingevuld",
            "Het ID van je nummer in ElevenLabs (Phone Numbers).",
        ),
        Check(
            settings.elevenlabs_telephony in OUTBOUND_PATHS,
            "ELEVENLABS_TELEPHONY is twilio of sip_trunk",
            "Zet in .env: ELEVENLABS_TELEPHONY=twilio",
        ),
        Check(in_window, "Binnen beltijden", window_reason),
    ]


def ensure_test_company(
    session: Session, number: str, *, name: str = TEST_COMPANY_NAME, today: date | None = None
) -> Company:
    """The test company with this number and the owner's consent for it."""
    today = today or date.today()
    company = session.scalar(select(Company).where(Company.kvk_number == TEST_KVK))
    if company is None:
        company = Company(
            name=name,
            kvk_number=TEST_KVK,
            legal_form=LegalForm.UNKNOWN,
            city="Utrecht",
            sector="Test",
            phone=number,
        )
        session.add(company)
        session.flush()
        session.add(Contact(company_id=company.id, role="Wagenparkbeheerder"))
        # Fictional fleet, so the agent has something to talk about.
        for make, model, year, ownership, months in (
            ("Volkswagen", "Caddy", 2020, "lease", 5),
            ("Volkswagen", "Caddy", 2020, "lease", 5),
            ("Ford", "Transit", 2017, "koop", None),
        ):
            session.add(
                Vehicle(
                    company_id=company.id,
                    make=make,
                    model=model,
                    build_year=year,
                    ownership=ownership,
                    lease_company="Voorbeeldlease" if ownership == "lease" else None,
                    contract_end_date=today + timedelta(days=30 * months) if months else None,
                )
            )
    company.name = name
    company.phone = number
    has_consent = session.scalar(
        select(Consent.id).where(
            Consent.type == ConsentType.OPT_IN,
            Consent.kvk_number == TEST_KVK,
            Consent.phone == number,
        )
    )
    if not has_consent:
        register_opt_in(
            session,
            company,
            source=CONSENT_SOURCE,
            consent_date=today,
            evidence=f"Gebruiker bevestigde op {today.isoformat()} dat dit het eigen nummer is.",
        )
    session.flush()
    session.refresh(company)
    return company


def _test_brand(session: Session, brand_name: str | None) -> Brand:
    if brand_name:
        brand = session.scalar(select(Brand).where(Brand.name == brand_name))
        if brand is None:
            raise TestCallError(f"Merk '{brand_name}' bestaat niet.")
        return brand
    brand = session.scalar(select(Brand).where(Brand.active.is_(True)).order_by(Brand.id))
    if brand is not None:
        return brand
    brand = Brand(
        name=TEST_BRAND_NAME,
        pitch="We denken graag mee over het vervangen van bedrijfswagens.",
        qualification_questions=[
            "Hoeveel bedrijfswagens heeft u?",
            "Staat er de komende tijd vervanging gepland?",
        ],
    )
    session.add(brand)
    session.flush()
    session.add(
        AccountManager(brand_id=brand.id, name="Accountmanager Test", email="test@example.invalid")
    )
    session.flush()
    return brand


def _test_campaign(session: Session, brand: Brand) -> Campaign:
    campaign = session.scalar(
        select(Campaign).where(Campaign.brand_id == brand.id, Campaign.name == TEST_CAMPAIGN_NAME)
    )
    if campaign is None:
        campaign = Campaign(
            brand_id=brand.id, name=TEST_CAMPAIGN_NAME, status=CampaignStatus.PREPARED
        )
        session.add(campaign)
        session.flush()
    return campaign


def place_test_call(
    session: Session,
    number: str,
    *,
    real: bool = False,
    brand_name: str | None = None,
    company_name: str = TEST_COMPANY_NAME,
    provider=None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> TestCallResult:
    """Prepare the test call and, with ``real``, place it. Without ``real`` nothing is sent."""
    settings = settings or get_settings()
    now = now or utcnow()
    normalized = normalize_phone(number or "")
    if not normalized:
        raise TestCallError("Ongeldig telefoonnummer. Bijvoorbeeld 0612345678 of +31612345678.")
    if real:
        missing = [c for c in readiness(normalized, settings, now) if not c.ok]
        if missing:
            raise TestCallError(
                "Nog niet klaar om echt te bellen: "
                + "; ".join(f"{c.label} ({c.hint})" for c in missing)
            )
    today = min(now.date(), date.today())
    company = ensure_test_company(session, normalized, name=company_name, today=today)
    brand = _test_brand(session, brand_name)
    campaign = _test_campaign(session, brand)
    try:
        # No campaign here: the basis is the owner's consent, not a round's legal-form check.
        attempt = start_call_attempt(session, company, now=now)
    except CallNotAllowedError as exc:
        raise TestCallError(f"De compliance-poort weigert: {exc.decision.reason}") from exc
    attempt.campaign_id, attempt.brand_id = campaign.id, brand.id
    session.flush()

    am = pick_account_manager(session, brand, company)
    tools = SessionCallTools(
        session,
        attempt=attempt,
        company=company,
        campaign=campaign,
        calendar=LocalCalendar(session),
        account_manager=am,
        now=now,
    )
    variables = build_variables(
        company=company,
        brand=brand,
        campaign=campaign,
        attempt=attempt,
        profile=latest_profile(session, company),
        slots=tools.slot_options(),
        account_manager=am.name if am else None,
        agent_name=settings.agent_name,
        company_name=settings.company_name,
        now=now,
    )
    request = elevenlabs_request(
        variables,
        agent_id=settings.elevenlabs_agent_id,
        phone_number_id=settings.elevenlabs_phone_number_id,
        to_number=normalized,
    )
    attempt.payload = request
    attempt.dry_run = not real
    if not real:
        attempt.outcome = "dry run"
        attempt.summary = "Droge run (testgesprek): niets verstuurd. Zie payload."
        session.flush()
        return TestCallResult(attempt, request, False, "Droge run: er is niets verstuurd.")

    provider = provider or elevenlabs_provider_from_settings(settings)
    try:
        start = provider.place_call(request, tools=tools, library=[], variables=variables, now=now)
    except (AgentConfigError, RealCallBlockedError) as exc:
        attempt.outcome = "niet gestart"
        attempt.summary = str(exc)
        session.flush()
        return TestCallResult(attempt, request, False, f"Niet gebeld: {exc}")
    attempt.external_call_id = start.conversation_id
    session.flush()
    return TestCallResult(attempt, request, True, "Gesprek gestart. Je telefoon gaat zo over.")


def pending_live_attempts(session: Session) -> list[CallAttempt]:
    return list(
        session.scalars(
            select(CallAttempt)
            .where(
                CallAttempt.dry_run.is_(False),
                CallAttempt.external_call_id.is_not(None),
                CallAttempt.outcome.is_(None),
            )
            .order_by(CallAttempt.id)
        )
    )


def fetch_result(
    session: Session, client: ElevenLabsClient, attempt: CallAttempt, *, now=None
) -> bool:
    """Fetch one conversation; process it when finished. True when processed."""
    conversation = client.get_conversation(attempt.external_call_id)
    if conversation.get("status") not in FINISHED_STATUSES:
        return False
    conversation.setdefault("conversation_id", attempt.external_call_id)
    process_post_call(
        session, as_post_call_payload(conversation), now=now, calendar=LocalCalendar(session)
    )
    return True


@dataclass
class FetchReport:
    processed: int = 0
    pending: int = 0
    errors: int = 0
    last_error: str = ""

    def render(self) -> str:
        lines = [f"Verwerkt: {self.processed}", f"Nog bezig: {self.pending}"]
        if self.errors:
            lines.append(f"Fouten: {self.errors} (laatste: {self.last_error})")
        return "\n".join(lines)


def fetch_results(session: Session, client: ElevenLabsClient, *, now=None) -> FetchReport:
    """Fetch the results of live calls without a webhook: nothing on this PC is exposed."""
    report = FetchReport()
    for attempt in pending_live_attempts(session):
        try:
            if fetch_result(session, client, attempt, now=now):
                report.processed += 1
            else:
                report.pending += 1
        except ElevenLabsError as exc:
            report.errors += 1
            report.last_error = str(exc)
    session.flush()
    return report
