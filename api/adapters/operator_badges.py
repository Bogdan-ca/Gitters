"""Operator-badges adapter — static lookup of voluntary commitments and
mandatory disclosures applicable to data-centre operators per region.

This adapter is a *pure-static* synthesis: it makes no HTTP calls, hits no
cache, and never fails. It populates four fields on every CandidateSlot
with a per-region dictionary baked into this module:

    - operator_targets         : list[str]  voluntary commitments
    - regulatory_disclosures   : list[str]  mandatory disclosure regimes
    - eu_coc_participant       : bool       EU CoC for Data Centres
    - cndcp_signatory          : bool       Climate Neutral Data Centre Pact

Sources synthesised (all public, no scraping required):

  Voluntary commitments
    - RE100                              https://www.there100.org
    - SBTi (Science Based Targets)       https://sciencebasedtargets.org
    - 24/7 CFE Compact                   UN-hosted compact
    - Climate Neutral Data Centre Pact   https://www.climateneutraldatacentre.net
    - EU Code of Conduct for Data        JRC voluntary scheme
      Centres (JRC, voluntary)
    - techUK Climate Change Agreement    https://www.techuk.org

  Mandatory disclosure regimes
    - EU Regulation 2024/1364            data-centre energy/water reporting
    - EnEfG (Germany Energy Eff. Act)    BGBl. I Nr. 309 (2023)
    - Ireland CRU large-energy-user      https://www.cru.ie
    - IFRS S2 (climate disclosures)      mandatory in UK 2024+
    - California SB 253 / SB 261         Scope 1/2/3 + climate-risk
    - EPA GHGRP                          40 CFR Part 98
    - SECR (UK)                          Streamlined Energy & Carbon Rep.
    - ADEME Base Empreinte (FR)          base-empreinte.ademe.fr
    - NY CLCPA                           Climate Leadership & Comm. Prot. Act
    - Virginia DEQ / OR DEQ              state environmental reporting
    - EEA / Norway Energy Act            EEA-aligned reporting

Licensing notes
---------------
All facts encoded in this module are public-record statements of policy
membership and statutory regimes. No proprietary or licensed data is
embedded. The labels themselves (RE100, SBTi, CNDCP, etc.) are trademarks
of their respective owners and are used here in nominative-fair-use
descriptive form only — this adapter makes no claim to endorsement.

The static dictionary reflects the state of public commitments as of
GreenShift's spec freeze. Operators join and leave these initiatives on
their own cadence; the dict is an *aggregate regional signal* — "in
region X, multiple operators participate in Y" — not a per-operator
assertion. Update by editing the module and shipping a new build.
"""
from __future__ import annotations

from api.contracts import CandidateSlot

# ---------------------------------------------------------------------------
# Per-region badges. Keys are region codes; values carry the four fields.
# ---------------------------------------------------------------------------
_BADGES: dict[str, dict] = {
    "DE": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100 (multiple operators)", "SBTi 1.5°C aligned (multiple)"],
        "regulatory_disclosures": ["EU Reg 2024/1364", "EnEfG (Energy Efficiency Act)"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "DK1": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100", "24/7 CFE (Google Fredericia)"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "ES": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "RO": {
        "operator_targets": [],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "FR": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100 (OVHcloud, Scaleway, Equinix)", "SBTi (multiple)"],
        "regulatory_disclosures": ["EU Reg 2024/1364", "ADEME Base Empreinte"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "GB": {
        "operator_targets": ["RE100 (multiple)", "SBTi (multiple)", "techUK CCA"],
        "regulatory_disclosures": ["UK Climate Change Agreement", "IFRS S2 (mandatory 2024+)", "Streamlined Energy & Carbon Reporting"],
        "eu_coc_participant": True,
        "cndcp_signatory": False,
    },
    "NL": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100"],
        "regulatory_disclosures": ["EU Reg 2024/1364", "Dutch Datacenter Association"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "BE": {
        "operator_targets": ["Climate Neutral Data Centre Pact"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "AT": {
        "operator_targets": ["Climate Neutral Data Centre Pact"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "PT": {
        "operator_targets": ["Climate Neutral Data Centre Pact"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "IT-NORD": {
        "operator_targets": ["Climate Neutral Data Centre Pact"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "PL": {
        "operator_targets": ["Climate Neutral Data Centre Pact (limited)"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "SE3": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100 (Meta Luleå)", "24/7 CFE-aligned"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "FI": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100", "Heat reuse mandate"],
        "regulatory_disclosures": ["EU Reg 2024/1364"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "NO2": {
        "operator_targets": ["Climate Neutral Data Centre Pact", "RE100"],
        "regulatory_disclosures": ["EEA / Norway Energy Act"],
        "eu_coc_participant": True,
        "cndcp_signatory": True,
    },
    "US-CAL": {
        "operator_targets": ["RE100 (Google, Apple, Meta)", "SBTi (multiple)", "24/7 CFE Compact"],
        "regulatory_disclosures": ["California SB 253 (mandatory Scope 1/2/3)", "California SB 261 (climate risk)"],
        "eu_coc_participant": False,
        "cndcp_signatory": False,
    },
    "US-TEX": {
        "operator_targets": ["RE100 (multiple)", "SBTi (multiple)"],
        "regulatory_disclosures": ["EPA GHGRP", "ERCOT large-load interconnection"],
        "eu_coc_participant": False,
        "cndcp_signatory": False,
    },
    "US-NY": {
        "operator_targets": ["RE100", "SBTi"],
        "regulatory_disclosures": ["EPA GHGRP", "NY CLCPA"],
        "eu_coc_participant": False,
        "cndcp_signatory": False,
    },
    "US-MIDA": {
        "operator_targets": ["RE100 (Amazon, Microsoft, Google in VA/PA)", "SBTi", "24/7 CFE (Google)"],
        "regulatory_disclosures": ["EPA GHGRP", "Virginia DEQ (Loudoun)"],
        "eu_coc_participant": False,
        "cndcp_signatory": False,
    },
    "US-NW": {
        "operator_targets": ["RE100 (Amazon, Microsoft, Meta, Google)", "SBTi", "24/7 CFE (Google The Dalles)"],
        "regulatory_disclosures": ["EPA GHGRP", "OR DEQ"],
        "eu_coc_participant": False,
        "cndcp_signatory": False,
    },
}


class OperatorBadgesAdapter:
    """Static-lookup adapter for operator commitments + disclosure regimes."""

    name = "operator_badges"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        # Pure dict assignment — no HTTP, no cache, no failure mode.
        # Regions absent from the table are silently skipped so the
        # CandidateSlot defaults (empty list / False) remain in place.
        for s in slots:
            badges = _BADGES.get(s.region)
            if badges is None:
                continue
            s.operator_targets = list(badges["operator_targets"])
            s.regulatory_disclosures = list(badges["regulatory_disclosures"])
            s.eu_coc_participant = bool(badges["eu_coc_participant"])
            s.cndcp_signatory = bool(badges["cndcp_signatory"])
        return slots
