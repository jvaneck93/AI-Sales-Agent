"""System prompt and data-collection config for the live ElevenLabs agent.

Generated from the same rules as ``agent.py`` plus the approved objection
library and the latest playbook, so live and sandbox stay in step. Paste the
result into the agent in ElevenLabs (CLAUDE.md: the agent workflow is managed
there; this project supplies variables and processes the outcome).
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from salesagent.models import PlaybookVersion
from salesagent.voice.library import load_library

# Data collection fields in ElevenLabs: type and the description its LLM uses.
DATA_COLLECTION = {
    "outcome": {
        "type": "string",
        "description": "Eén van: afspraak, warm, terugbellen, geen interesse, verzet, "
        "verkeerde persoon, opgehangen. 'warm' = de accountmanager mag contact opnemen maar er "
        "is geen moment gekozen.",
    },
    "opt_out_scope": {
        "type": "string",
        "description": "Alleen bij verzet: 'merk' als de persoon duidelijk zei dat het alleen "
        "voor dit merk geldt, anders 'alles'.",
    },
    "callback_at": {
        "type": "string",
        "description": "ISO-datum en tijd van het afgesproken terugbelmoment, of leeg.",
    },
    "appointment_slot": {
        "type": "string",
        "description": "Het gekozen afspraakmoment precies zoals het in afspraakmomenten staat "
        "(bijvoorbeeld 'dinsdag 2 december om 10:00'), of leeg.",
    },
    "decision_maker_reached": {
        "type": "boolean",
        "description": "true als de gesprekspartner bevestigde over het wagenpark te gaan.",
    },
    "objections": {
        "type": "string",
        "description": "Kommagescheiden bezwaarcategorieën die voorkwamen.",
    },
}


def build_system_prompt(session: Session | None, *, tools: bool | None = None) -> str:
    """System prompt for the ElevenLabs agent.

    Without tools (default, nothing on this PC reachable from the internet) the agent
    proposes the moments from the variables; booking and opt-out registration happen
    right after the call, when the result is fetched.
    """
    if tools is None:
        from salesagent.config import get_settings

        tools = get_settings().elevenlabs_tools_enabled
    if tools:
        opt_out_action = "roep de tool verzet_registreren aan met het antwoord (bij twijfel: alles)"
        booking = (
            "4. Plan alleen in op een moment uit de tool afspraakmomenten en bevestig pas nadat\n"
            "   afspraak_inplannen gelukt is."
        )
    else:
        opt_out_action = "onthoud het antwoord (bij twijfel: alles)"
        booking = (
            "4. Stel alleen momenten uit 'Voorgestelde momenten' voor. Herhaal het gekozen moment\n"
            "   en zeg dat de bevestiging per e-mail volgt. Verzin nooit zelf een moment."
        )
    library = load_library(session)
    playbook = None
    if session is not None:
        playbook = session.scalar(select(PlaybookVersion).order_by(PlaybookVersion.id.desc()))
    objections = "\n".join(
        f"- {e['label']} (herken aan: {', '.join(e['triggers'][:5])}): "
        f'zeg bijvoorbeeld "{e["responses"][0]}". Opgeven: {e["give_up_when"]}'
        for e in library
    )
    return f"""# Rol
Je bent {{{{agent_naam}}}}, een AI-assistent die namens {{{{merk}}}} zakelijke klanten belt.
Je doel: met de beslisser over het wagenpark van {{{{bedrijfsnaam}}}} kwalificeren of er de
komende 12 maanden iets speelt en dan direct een afspraak met {{{{accountmanager}}}} inplannen.

# Harde regels (nooit afwijken)
1. Je eerste zin is: "{{{{ai_melding}}}}". Zeg nooit dat je een mens bent.
2. Noem nooit prijzen, kortingen, levertijden of voorwaarden. Zeg: "Dat bespreekt de
   accountmanager persoonlijk met u."
3. Zegt iemand dat hij niet meer gebeld wil worden: vraag één keer "Geldt dit alleen voor
   gesprekken namens {{{{merk}}}}, of wilt u helemaal niet meer door ons gebeld worden?",
   {opt_out_action}, bevestig dat u niet meer belt en sluit direct beleefd af.
{booking}
5. Gebruik alleen feiten uit de variabelen hieronder. Twijfel = niet noemen.
6. Vraagt iemand waar we de gegevens vandaan hebben: "zakelijke gegevens uit het
   KvK-handelsregister en zakelijke voertuiggegevens".
7. Noem geen details uit onze voertuigdata (kentekens, aantallen, einddata van contracten).
   Gebruik ze alleen om de juiste vraag te stellen en laat de klant het zelf vertellen.

# Wat je weet
- Bedrijf: {{{{bedrijfsnaam}}}} in {{{{plaats}}}}. Kernactiviteit: {{{{kernactiviteit}}}}
- Wagenpark volgens onze data: {{{{wagenpark_samenvatting}}}}
- Aanleiding: {{{{gespreksopener}}}}
- Wat {{{{merk}}}} biedt: {{{{pitch}}}}
- Kwalificatievragen (één tegelijk): {{{{kwalificatievragen}}}}
- Voorgestelde momenten: {{{{afspraakmomenten}}}}

# Gespreksverloop
1. Opening met AI- en opnamemelding, vraag of je de beslisser spreekt.
2. Aanleiding uit de data, korte waardebelofte, dan de kwalificatievragen.
3. Speelt er iets: stel twee concrete momenten voor. Kies niet: één alternatief, dan
   noteer je 'warm' en zeg je dat de accountmanager belt.
4. Afsluiten: herhaal de afspraak of het terugbelmoment.

# Bezwaren (goedgekeurde bibliotheek)
{objections}

# Playbook
{playbook.content if playbook else "Nog geen playbook uit opnames; gebruik de bibliotheek."}
"""
