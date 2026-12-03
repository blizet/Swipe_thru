"""
Zep graph ontology for the trading assistant (user worldview memory).

This graph represents the user's belief, perspective, and reasoning about the
real world — not a market catalog. There is deliberately no "Thesis" or
"Market" entity: a thesis IS the connection the user draws between real-world
entities (who/what/where/when) via a typed, attributed edge. Extract the
entities the user talks about (people, places, events, priced things) and let
the edge between them (STANCE, INFLUENCES, CO_RELATES, INVALIDATES, MONITORS)
carry the belief itself: direction, confidence, horizon, mechanism, and what
would invalidate it.

This module is the single source of truth for the shape of the graph:
- Entity types: the kinds of "nodes" Zep will extract from conversation.
- Edge types: the kinds of typed, attributed relationships between those
  nodes (and the User node, which Zep provides by default).

Run `python -m scripts.setup_ontology` (from app/) after changing anything in
this file to push the new ontology to your Zep project. `set_ontology`
REPLACES the existing ontology wholesale, so this file should always reflect
the full, current schema -- not a diff.

Zep caps custom types at 10 entity types and 10 edge types per project.
Class/field descriptions must stay under 500 characters (Zep hard limit).
Current budget: 9 entities, 7 edges.
"""
from __future__ import annotations

from pydantic import Field
from zep_cloud import EntityEdgeSourceTarget
from zep_cloud.external_clients.ontology import (
    EdgeModel,
    EntityFloat,
    EntityModel,
    EntityText,
)


# ---------------------------------------------------------------------------
# Entity types
# ---------------------------------------------------------------------------


class User(EntityModel):
    """
    Represents the human using the assistant.

    Zep provides built-in fields on every entity (including User): name, summary,
    uuid, group_id, created_at. Use the built-in ``name`` for the user's display
    name — do not redeclare reserved attribute names in the ontology.
    Extract identity / channel handles only when the user explicitly states them.
    """

    discord_id: EntityText = Field(
        description="Discord user id if the user states it.",
        default=None,
    )
    telegram_id: EntityText = Field(
        description="Telegram user id if the user states it.",
        default=None,
    )


class GeoFactors(EntityModel):
    """
    Represents a geographic or geopolitical region, chokepoint, bloc, or
    strategic location the user's reasoning refers to: Iran, Taiwan, Strait
    of Hormuz, Red Sea, EU, BRICS, Middle East, a country, a city.

    Use ONLY for places and blocs. People/institutions acting there are Person;
    happenings there are Event; priced things affected by them are EconomicActor.
    """

    region_kind: EntityText = Field(
        description="Kind of place: country, region, chokepoint, bloc, city, theater",
        default=None,
    )


class Person(EntityModel):
    """
    Represents an individual, institution, government body, political party,
    sports team, or an office, position, or class of such actors whose actions
    or performance matter. This includes presidents, ministers, cabinets,
    quarterbacks, athletes, coaches, and team categories.

    DO use for actors and actor groups. DO NOT use for assets (EconomicActor),
    places (GeoFactors), events (Event), or competitions (Competition).
    """

    role: EntityText = Field(
        description=(
            "Role or actor class when known: president, minister, cabinet, party, "
            "regulator, CEO, team, quarterback, athlete, coach"
        ),
        default=None,
    )


class Event(EntityModel):
    """
    Represents a real-world occurrence, milestone, decision, or result: meeting,
    election, filing, judgment, settlement, appeal withdrawal, remedy order,
    game, match, award result, or decisive stage. Use for a dated or realized
    event or named outcome. DO NOT use actors (Person), places (GeoFactors),
    measured states or prices (Observable), rules/outcome definitions
    (ResolutionCriterion), or recurring competitive structures (Competition).
    """

    timing: EntityText = Field(
        description=(
            "When it occurs, resolves, or becomes binding: date, window, "
            "deadline, or stage (e.g. 'Iowa caucus', 'signing day')"
        ),
        default=None,
    )


class Competition(EntityModel):
    """
    Represents a named league, tournament, season, or bracket: Premier
    League, NBA, World Cup, League of Legends Championship, MLS Cup
    playoffs, Dota 2 The International, F1 drivers' championship, Stanley
    Cup.

    Use for the recurring competitive structure itself — standings,
    seeding, bracket, season. DO NOT use for one occurrence within it (a
    game, match, or race — Event) or a team/athlete competing in it (Person).
    """

    competition_kind: EntityText = Field(
        description="Kind when known: league, tournament, season, bracket, series, championship, playoff_format",
        default=None,
    )


class EconomicActor(EntityModel):
    """
    Represents an underlying asset, company, protocol, bridge, rollup,
    issuer, currency, commodity, index, or treasury the user's reasoning
    refers to.

    Use for the named thing itself: BTC, Ethereum, a bridge, a rollup,
    USDC, Apple, oil, the S&P 500. DO NOT use for a measured state or
    evidence about it — TVL, holdings, liquidity, dilution, financing
    capacity, adoption, rhetoric, or satellite evidence belong to Observable.
    """

    symbol: EntityText = Field(
        description="Ticker, symbol, or short code when known (BTC, AAPL, CL)",
        default=None,
    )
    asset_class: EntityText = Field(
        description="Category when known: crypto, equity, commodity, FX, rates, index, protocol, issuer, treasury",
        default=None,
    )


class Observable(EntityModel):
    """
    Represents evidence, a measured/current condition, or an operational input
    used in reasoning. This includes records, sentiment, comparison samples,
    resource composition, institutional control, and infrastructure.

    DO use for signals, states, capacities, or inputs. DO NOT use actors
    (Person), assets (EconomicActor), places (GeoFactors), dated events (Event),
    or rules/criteria (ResolutionCriterion).
    """

    observable_kind: EntityText = Field(
        description="Kind when known: metric, poll, report, statement, declaration, rumor, weather, transit, roster, anomaly, price move, or operational state",
        default=None,
    )


class ResolutionCriterion(EntityModel):
    """
    Represents a rule or evaluation criterion used to judge an outcome:
    threshold, definition, count/window, procedural gate, verification
    source, methodology, bracket/seeding format, or named heuristic.

    Use for how an outcome is defined, measured, counted, timed, verified,
    or allowed to proceed. DO NOT use for the resulting value (Observable),
    an occurrence (Event), a league/tournament (Competition), or an actor,
    asset, or place.
    """

    criterion_kind: EntityText = Field(
        description="Kind when known: deadline, window, threshold, definition, eligibility, count_rule, verification, procedural_path, resolution_source, methodology, heuristic, aggregate_field, bottleneck, enforcement, readiness, bracket_format, seeding_rule, tiebreaker",
        default=None,
    )


class LegalMatter(EntityModel):
    """
    Represents a named legal matter or legal material used in reasoning: a case,
    claim, issue, argument, brief, opinion, hearing, or question presented.

    DO use for merits, standing, jurisdiction, remedy, holdings, and case material.
    DO NOT use for a time-bound court action or ruling (Event), an operative rule
    or threshold (ResolutionCriterion), or a court or other institution (Person).
    """

    legal_kind: EntityText = Field(
        description="Legal category when stated: case, claim, issue, brief, argument, opinion, hearing, standing, jurisdiction, merits, remedy, question_presented",
        default=None,
    )


ENTITIES: dict[str, type[EntityModel]] = {
    "User": User,
    "GeoFactors": GeoFactors,
    "Person": Person,
    "Event": Event,
    "Competition": Competition,
    "EconomicActor": EconomicActor,
    "Observable": Observable,
    "ResolutionCriterion": ResolutionCriterion,
    "LegalMatter": LegalMatter,
}


# ---------------------------------------------------------------------------
# Edge types
# ---------------------------------------------------------------------------
#
# There is no Thesis node. The user's belief IS the edge below: STANCE and
# INFLUENCES carry the directional call, confidence, horizon, mechanism, and
# invalidation condition directly as attributes on the connection between the
# real-world entities the user is reasoning about.


class Influences(EdgeModel):
    """
    Directed belief connection: source has a causal, evidentiary, or evaluative
    effect on target. DO use when it supports, prices, checks, weights, discounts,
    selects, or shows that an input fits or transfers poorly to target. DO NOT use
    symmetric co-movement (CO_RELATES), prerequisites (REQUIRES), classification
    or scope alone (DEFINES), explicit falsifiers (INVALIDATES), or a User's
    standalone posture (STANCE).
    """

    stance: EntityText = Field(
        description="Directional effect of source on target: causes, enables, delays, blocks, lifts above, pushes below, satisfies, prevents",
        default=None,
    )
    proximity: EntityFloat = Field(
        description="Strength/direction from -1 (opposing) to 1 (reinforcing)",
        default=None,
    )
    confidence: EntityFloat = Field(
        description="Explicit confidence or probability in this causal or evidentiary link as 0-1; capture stated high, medium, or low conviction.",
        default=None,
    )
    mechanism: EntityText = Field(
        description="Short why/how or procedural path: vote, enactment, verification, custody, release, settlement rule",
        default=None,
    )
    invalidation: EntityText = Field(
        description="Explicit break condition when stated, including 'invalidate when/if ...'",
        default=None,
    )
    horizon: EntityText = Field(
        description="Deadline, event window, or lag when stated: by Sep 30, at release, before launch, weeks",
        default=None,
    )


class CoRelates(EdgeModel):
    """
    Co-movement or linked relation between two entities the user treats as
    moving together or inversely (e.g. BTC ↔ ETH, oil ↔ Hormuz risk, russia ↔
    ukraine) — not one-way causation (use INFLUENCES).
    """

    proximity: EntityFloat = Field(
        description=(
            "Correlation from -1 (strong inverse) to 1 (strong positive). "
            "Omit if the user only said they are 'related' without direction."
        ),
        default=None,
    )


class Stance(EdgeModel):
    """
    User's directional belief or evaluation of a target. Source must be User.
    Use for calls and rules of thumb: confidence in an assumption, widening or
    narrowing assumptions, discounting evidence/comparisons, or not relying on a
    condition. Extract title-style statements as well as "I think"; record stated
    stance, confidence, horizon, mechanism, and invalidation. DO NOT use for
    relations between non-user entities (INFLUENCES/CO_RELATES) or passive
    watching (MONITORS).
    """

    stance: EntityText = Field(
        description="User posture toward target: bullish, bearish, trust, avoid, likely, unlikely, discount, rely on, widen, or narrow.",
        default=None,
    )
    proximity: EntityFloat = Field(
        description="Strength from -1 (strongly against/avoid) to 1 (strongly for/trust)",
        default=None,
    )
    confidence: EntityFloat = Field(
        description="Explicit confidence or probability as 0-1; capture stated high, medium, or low conviction when clearly expressed.",
        default=None,
    )
    horizon: EntityText = Field(
        description="Time horizon or validity window when stated: intraday, event-window, weeks, months, structural, before or until a condition.",
        default=None,
    )
    mechanism: EntityText = Field(
        description="Short reason, evidence, or assumption supporting the user's posture.",
        default=None,
    )
    invalidation: EntityText = Field(
        description="Condition that would kill, reverse, or remove reliance on this posture.",
        default=None,
    )
    # Read by the orchestrator: the smallest cap on a trade's path lowers its
    # Kelly stake (never raises it), and a precondition is checked before entry.
    size_cap_fraction: EntityFloat = Field(
        description=(
            "Largest stake the user allows on this, as a fraction of bankroll 0-1, when "
            "stated: 'size 1% max' -> 0.01, 'never more than 5%' -> 0.05. Leave empty "
            "when no size is stated; never infer one."
        ),
        default=None,
    )
    precondition: EntityText = Field(
        description=(
            "What must already have happened before the user would act on this, when "
            "stated: 'act only on a signed executive order', 'only after the vote'. "
            "Not the invalidation (what kills the view) and not the mechanism."
        ),
        default=None,
    )


class Monitors(EdgeModel):
    """
    User is actively watching an entity (Event, Competition, EconomicActor,
    Person, or GeoFactors) for updates — without a directional STANCE yet.

    Prefer MONITORS for "watch X" / "alert me on Y"; prefer STANCE when they
    express bullish/bearish/trust/avoid.
    """

    focus: EntityText = Field(
        description="What the user is watching for, in their words (price move, announcement, filing)",
        default=None,
    )


class Invalidates(EdgeModel):
    """
    Source is an explicit falsifier of the user's belief about the target
    entity: if source happens/changes, the user's stance or causal view on
    target no longer holds.

    Typical: Event|Person|EconomicActor|GeoFactors → EconomicActor|Event.
    Use this when the invalidator is itself a distinct named entity; when the
    invalidator is just a condition on the belief itself, put it in the
    STANCE/INFLUENCES ``invalidation`` attribute instead.
    """

    condition: EntityText = Field(
        description="The specific observable condition that triggers invalidation",
        default=None,
    )


class Requires(EdgeModel):
    """
    Source is a structural or procedural prerequisite for target: target is only
    satisfied, counted, defined, or able to proceed if source is present or
    met. Use for "requires", "turns on", verification, entry, legal-claim,
    unit/source/window, or filing-language conditions. NOT for causal pressure
    (INFLUENCES) or explicit falsifiers (INVALIDATES).
    """

    requirement_kind: EntityText = Field(
        description="Kind of prerequisite when stated: definition, verification, approval, entry, unit, source, window, legal_claim",
        default=None,
    )


class Defines(EdgeModel):
    """
    Source defines, classifies, scopes, includes, or excludes target in an
    interpretation, framework, category, count, or resolution method. Use for
    "includes", "applies to", "is a", category membership, source scope, and
    separation/distinction facts. DO NOT use when source must be present before
    target proceeds (REQUIRES), causes target (INFLUENCES), or falsifies it
    (INVALIDATES).
    """

    definition_kind: EntityText = Field(
        description="Kind of structural link when stated: category, inclusion, exclusion, counting_rule, measurement_rule, distinction, verification_basis, source_scope",
        default=None,
    )


# Edge type values may be either a bare EdgeModel (unconstrained) or a tuple of
# (EdgeModel, [EntityEdgeSourceTarget, ...]) to constrain valid source/target
# entity types. INFLUENCES, CO_RELATES, INVALIDATES, REQUIRES, and DEFINES stay
# unconstrained because they legitimately span most entity types.
EDGES: dict[
    str,
    type[EdgeModel] | tuple[type[EdgeModel], list[EntityEdgeSourceTarget]],
] = {
    "INFLUENCES": Influences,
    "CO_RELATES": CoRelates,
    "STANCE": (
        Stance,
        [EntityEdgeSourceTarget(source="User")],
    ),
    "MONITORS": (
        Monitors,
        [EntityEdgeSourceTarget(source="User")],
    ),
    "INVALIDATES": Invalidates,
    "REQUIRES": Requires,
    "DEFINES": Defines,
}
