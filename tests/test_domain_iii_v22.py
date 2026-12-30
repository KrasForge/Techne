"""Domain III v2.2 tests (TECHNE-106 / #108):
- epistemic-researcher v2.2.0 profile, 4-phase gating, and playbook SHA-256 verification
- 12 Domain III slash workflows (+ existing /onboard-pack, /backfill, /sentinel)
- techne.capture upstream primary-source citation-chasing helpers
"""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from praxis_harness.prefix import PrefixGuard
from praxis_harness.profiles import ProfileError, ProfileLibrary, load_profile
from praxis_harness.routing import Price
from techne.capture import (
    JURISDICTION_REGISTRIES,
    build_chase_plan,
    classify_source_tier,
    extract_primary_references,
    resolve_upstream_url,
)
from techne.contract import ContractError

from conftest import requires_bwrap
from test_router import execute

ROOT = Path(__file__).parents[1]
PROFILES = ProfileLibrary.load(ROOT / "profiles")

DOMAIN_III_WORKFLOWS = frozenset({
    "/intake",
    "/brief",
    "/survey",
    "/research",
    "/decide",
    "/resolve",
    "/reconcile-claim",
    "/compose-dossier",
    "/publish-release",
    "/internalize",
    "/audit-drift",
    "/curate-kb",
    "/onboard-pack",
    "/backfill",
    "/sentinel",
})


# -- 1. epistemic-researcher v2.2.0 profile, playbook SHA-256, and phase gates

def test_epistemic_researcher_v22_spec_and_playbook_sha256(tmp_path):
    profile = PROFILES.profiles["epistemic-researcher"]
    assert profile.version == "2.2.0"
    assert profile.task_class == "epistemic_research"
    assert profile.command == "/research"
    assert profile.first_phase == "scope"

    expected_phases = {
        "scope": (
            "noesis/route_intake_mode",
            "noesis/preflight_intake_mode",
            "noesis/start_intake_mode",
            "noesis/coverage",
            "metron/list_assets_and_lineage",
            "metron/get_contract_and_schema",
        ),
        "acquire_and_falsify": (
            "noesis/search",
            "noesis/inspect_source",
            "metron/query_published_vintage",
            "capture/search_captures",
            "capture/get_span",
        ),
        "triangulate": (
            "noesis/verify",
            "noesis/export",
            "metron/query_published_vintage",
            "sim/define_experiment",
            "sim/run_sweep",
            "sim/export_figure",
            "chora/layout_graph",
        ),
        "synthesize": (
            "compose/inspect_outline",
            "compose/patch_block",
            "compose/audit_citations",
            "compose/render_preview",
            "compose/stage_publication",
            "noesis/command_intake_mode",
            "modulo/stage_draft",
        ),
    }
    assert dict(profile.phases) == expected_phases

    # Zero search/acquisition in synthesize; zero composition in scope/acquire_and_falsify/triangulate.
    synth_tools = set(profile.phases["synthesize"])
    assert not (synth_tools & {"noesis/search", "noesis/inspect_source", "capture/search_captures", "capture/get_span"})
    for pre_synth in ("scope", "acquire_and_falsify", "triangulate"):
        assert not any(tool.startswith("compose/") for tool in profile.phases[pre_synth])

    # Hard limits match §5.1.
    assert profile.limits.wall_seconds == 5400
    assert profile.limits.output_tokens == 240000
    assert profile.limits.input_tokens == 900000
    assert profile.limits.unproductive_turns == 4

    # Playbook SHA-256 matches actual file bytes on disk and tampering fails closed.
    playbook_path = ROOT / "profiles" / "playbooks" / "epistemic_researcher_v2.md"
    raw = playbook_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    assert profile.playbook.sha256 == actual_sha
    text = raw.decode("utf-8")
    for mode in (
        "Awareness", "Exploration", "Deep Research", "Decision Support", "Problem-Solving",
        "Creation", "Externalization", "Internalization", "Iteration", "Maintenance",
    ):
        assert mode in text
    for concept in ("r0", "r1", "r2b", "r3", "r4", "r5", "DOI", "ELI", "ECLI", "ABSTAIN", "INV-03", "INV-04", "INV-05"):
        assert concept in text

    # Tampering with playbook bytes triggers fail-closed digest_mismatch.
    copied = Path(shutil.copytree(ROOT / "profiles", tmp_path / "profiles"))
    (copied / "playbooks" / "epistemic_researcher_v2.md").write_text(text + "\n# tampered\n")
    with pytest.raises(ProfileError) as exc:
        load_profile(copied / "epistemic-researcher.toml")
    assert (exc.value.code, exc.value.reason) == ("invalid_profile", "digest_mismatch")


@requires_bwrap
def test_epistemic_researcher_v22_live_phase_gating_and_prefix_invariance(tmp_path):
    profile = PROFILES.profiles["epistemic-researcher"]
    prices = {"Model": Price(input=1.0, output=1.0)}
    steps = [
        # Phase 1: scope
        ("noesis", "route_intake_mode"),
        ("noesis", "preflight_intake_mode"),
        ("noesis", "start_intake_mode"),
        ("noesis", "search"),            # refused in scope
        ("compose", "patch_block"),      # refused in scope
        # Phase 2: acquire_and_falsify
        "acquire_and_falsify",
        ("noesis", "search"),
        ("capture", "get_span"),
        ("compose", "patch_block"),      # refused in acquire_and_falsify
        ("noesis", "verify"),            # refused in acquire_and_falsify
        # Phase 3: triangulate
        "triangulate",
        ("noesis", "verify"),
        ("sim", "run_sweep"),
        ("chora", "layout_graph"),
        ("noesis", "search"),            # refused in triangulate
        ("compose", "audit_citations"),  # refused in triangulate
        # Phase 4: synthesize (zero search/acquisition)
        "synthesize",
        ("compose", "patch_block"),
        ("compose", "audit_citations"),
        ("noesis", "command_intake_mode"),
        ("modulo", "stage_draft"),
        ("noesis", "search"),            # refused in synthesize
        ("capture", "get_span"),         # refused in synthesize
        ("metron", "query_published_vintage"),  # refused in synthesize
    ]
    control, results, calls, model = execute(tmp_path, profile, steps, profile.capabilities(), prices=prices)
    assert control.applied

    expected = [
        {"ok": "route_intake_mode"},
        {"ok": "preflight_intake_mode"},
        {"ok": "start_intake_mode"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
        {"ok": "search"},
        {"ok": "get_span"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
        {"ok": "verify"},
        {"ok": "run_sweep"},
        {"ok": "layout_graph"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
        {"ok": "patch_block"},
        {"ok": "audit_citations"},
        {"ok": "command_intake_mode"},
        {"ok": "stage_draft"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
    ]
    assert results == expected
    assert ("noesis", "search") in calls
    assert ("compose", "audit_citations") in calls
    assert len(model.heads) == 1  # frozen system prompt head across all 4 phases

    guard = PrefixGuard()
    head = {"system": next(iter(model.heads)), "tools": []}
    for msgs in model.calls:
        guard.check(head, msgs)
    assert guard.prefix_sha256 is not None


# -- 2. Domain III 12 slash workflows (+ existing /onboard-pack, /backfill, /sentinel)

def test_all_domain_iii_slash_workflows_registered_and_valid():
    catalogue = PROFILES.catalogue()
    by_command = {entry["command"]: entry for entry in catalogue["playbooks"] if entry["command"]}
    assert DOMAIN_III_WORKFLOWS <= set(by_command)

    for cmd in DOMAIN_III_WORKFLOWS:
        entry = by_command[cmd]
        assert entry["result"] is not None
        assert set(entry["depths"]) == {"recon", "deep", "campaign"}
        assert entry["depths"]["recon"]["subagents"] == 0
        assert entry["capabilities"]

    # Mode 1 Awareness (/brief) enforces the 15-minute (900s) hard cap.
    brief = PROFILES.profiles["brief"]
    assert brief.limits.wall_seconds == 900
    assert all(d.limits.wall_seconds is not None and d.limits.wall_seconds <= 900 for d in brief.depths.values())


@requires_bwrap
def test_publish_release_enforces_audit_before_stage_phase_gate(tmp_path):
    profile = PROFILES.profiles["publish-release"]
    assert profile.first_phase == "audit"
    steps = [
        ("compose", "audit_citations"),
        ("compose", "stage_publication"),  # refused in audit
        ("modulo", "post_inbox_card"),     # refused in audit
        "stage",
        ("compose", "stage_publication"),
        ("modulo", "post_inbox_card"),
        ("compose", "audit_citations"),    # refused in stage
    ]
    control, results, calls, _ = execute(tmp_path, profile, steps, profile.capabilities())
    assert control.applied
    assert results == [
        {"ok": "audit_citations"},
        {"error": "capability_not_in_phase"},
        {"error": "capability_not_in_phase"},
        {"ok": "stage_publication"},
        {"ok": "post_inbox_card"},
        {"error": "capability_not_in_phase"},
    ]
    assert calls == [
        ("compose", "audit_citations"),
        ("compose", "stage_publication"),
        ("modulo", "post_inbox_card"),
    ]


# -- 3. techne.capture upstream primary-source citation-chasing helpers

def test_extract_primary_references_all_supported_kinds_and_deduplication():
    sample = """
    See the paper at https://doi.org/10.1038/s41586-024-07421-0. Also bare doi:10.1002/(SICI)1097-0258(19980815)17:15<1661::AID-SIM968>3.0.CO;2-2,
    and duplicate 10.1038/s41586-024-07421-0.
    GDPR is https://data.europa.eu/eli/reg/2016/679/oj (CELEX:32016R0679) and Schrems II is ECLI:EU:C:2020:559.
    German ruling ECLI:DE:BVerfG:2021:rs20210324.1bvr265618 and Austrian ECLI:AT:OGH0002:2020:0040OB00012.20K.0319.000.
    HTTP semantics live in RFC 9110 (duplicate https://www.rfc-editor.org/rfc/rfc9110.html).
    Preprint arXiv:2401.12345v2 and PubMed PMID:12345678.
    Implementation commit https://github.com/KrasForge/Techne/commit/93653df1234567890abcdef.
    Statutes: https://www.gesetze-im-internet.de/bgb/__433.html and https://eur-lex.europa.eu/legal-content/DE/TXT/?qid=12345.
    """
    refs = extract_primary_references(sample)
    by_kind = {(r.kind, r.identifier): r for r in refs}

    assert ("doi", "10.1038/s41586-024-07421-0") in by_kind
    assert ("doi", "10.1002/(SICI)1097-0258(19980815)17:15<1661::AID-SIM968>3.0.CO;2-2") in by_kind
    assert sum(1 for r in refs if r.identifier == "10.1038/s41586-024-07421-0") == 1  # deduped

    eli = by_kind[("eli", "eli/reg/2016/679/oj")]
    assert eli.canonical_url == "https://data.europa.eu/eli/reg/2016/679/oj"
    assert eli.jurisdiction == "EU"
    assert "https://eur-lex.europa.eu/eli/reg/2016/679/oj" in eli.resolver_urls

    celex = by_kind[("celex", "32016R0679")]
    assert celex.canonical_url == "https://eur-lex.europa.eu/legal-content/AUTO/?uri=CELEX:32016R0679"
    assert celex.jurisdiction == "EU"

    ecli_eu = by_kind[("ecli", "ECLI:EU:C:2020:559")]
    assert ecli_eu.jurisdiction == "EU"
    assert any("curia.europa.eu" in u for u in ecli_eu.resolver_urls)

    ecli_de = by_kind[("ecli", "ECLI:DE:BVerfG:2021:rs20210324.1bvr265618")]
    assert ecli_de.jurisdiction == "DE"
    assert any("rechtsprechung-im-internet.de" in u for u in ecli_de.resolver_urls)

    ecli_at = by_kind[("ecli", "ECLI:AT:OGH0002:2020:0040OB00012.20K.0319.000")]
    assert ecli_at.jurisdiction == "AT"
    assert any("ris.bka.gv.at" in u for u in ecli_at.resolver_urls)

    rfc = by_kind[("rfc", "RFC 9110")]
    assert rfc.canonical_url == "https://www.rfc-editor.org/rfc/rfc9110.html"
    assert sum(1 for r in refs if r.kind == "rfc") == 1  # deduped prose + URL

    arxiv = by_kind[("arxiv", "arXiv:2401.12345v2")]
    assert arxiv.canonical_url == "https://arxiv.org/abs/2401.12345v2"
    assert "https://arxiv.org/pdf/2401.12345v2.pdf" in arxiv.resolver_urls

    pmid = by_kind[("pmid", "PMID:12345678")]
    assert pmid.canonical_url == "https://pubmed.ncbi.nlm.nih.gov/12345678/"

    gh = by_kind[("github_commit", "KrasForge/Techne@93653df1234567890abcdef")]
    assert gh.canonical_url == "https://github.com/KrasForge/Techne/commit/93653df1234567890abcdef"
    assert "https://api.github.com/repos/KrasForge/Techne/commits/93653df1234567890abcdef" in gh.resolver_urls

    bgb = by_kind[("statute_url", "https://www.gesetze-im-internet.de/bgb/__433.html")]
    assert bgb.jurisdiction == "DE"

    eurlex = by_kind[("statute_url", "https://eur-lex.europa.eu/legal-content/DE/TXT/?qid=12345")]
    assert eurlex.jurisdiction == "EU"


def test_resolve_upstream_url_resolvers_and_fail_closed_errors():
    doi = "10.1038/s41586-024-07421-0"
    assert resolve_upstream_url(doi) == f"https://doi.org/{doi}"
    assert resolve_upstream_url(doi, resolver="crossref") == "https://api.crossref.org/works/10.1038%2Fs41586-024-07421-0"
    assert resolve_upstream_url(doi, resolver="openalex") == f"https://api.openalex.org/works/https://doi.org/{doi}"

    assert resolve_upstream_url("https://data.europa.eu/eli/reg/2016/679/oj", resolver="eurlex") == (
        "https://eur-lex.europa.eu/eli/reg/2016/679/oj"
    )
    assert resolve_upstream_url("CELEX:32016R0679", resolver="eurlex") == (
        "https://eur-lex.europa.eu/legal-content/AUTO/?uri=CELEX:32016R0679"
    )
    assert resolve_upstream_url("RFC 9110") == "https://www.rfc-editor.org/rfc/rfc9110.html"
    assert resolve_upstream_url("arXiv:2401.12345") == "https://arxiv.org/abs/2401.12345"
    assert resolve_upstream_url("PMID:12345678") == "https://pubmed.ncbi.nlm.nih.gov/12345678/"
    assert resolve_upstream_url("ECLI:EU:C:2020:559") == "https://e-justice.europa.eu/ecli/ECLI:EU:C:2020:559"

    # Fail closed on unsupported resolver or unresolvable text.
    with pytest.raises(ContractError) as err1:
        resolve_upstream_url("RFC 9110", resolver="crossref")
    assert err1.value.code == "unsupported_resolver"

    with pytest.raises(ContractError) as err2:
        resolve_upstream_url("not a reference at all")
    assert err2.value.code == "unresolvable_reference"

    with pytest.raises(ContractError) as err3:
        resolve_upstream_url("   ")
    assert err3.value.code == "unresolvable_reference"


@pytest.mark.parametrize("url,expected_tier,expected_chase,expected_jurisdiction,expected_lang", [
    ("https://doi.org/10.1038/s41586-024-07421-0", "primary", False, None, None),
    ("https://www.gesetze-im-internet.de/bgb/__433.html", "primary", False, "DE", "de"),
    ("https://www.ris.bka.gv.at/GeltendeFassung.wxe?Abfrage=Bundesnormen", "primary", False, "AT", "de"),
    ("https://eur-lex.europa.eu/eli/reg/2016/679/oj", "primary", False, "EU", "mul"),
    ("https://flk.npc.gov.cn/detail2.html?ZmY4MDgxODE3OTZhNjM2YTAxNzk4MjJhMTk2NDBjOTI", "primary", False, "CN", "zh"),
    ("https://laws.e-gov.go.jp/law/129AC0000000089", "primary", False, "JP", "ja"),
    ("https://github.com/KrasForge/Techne/commit/93653df", "primary", False, None, "en"),
    ("https://en.wikipedia.org/wiki/General_Data_Protection_Regulation", "secondary_pointer", True, None, "en"),
    ("https://de.wikipedia.org/wiki/B%C3%BCrgerliches_Gesetzbuch", "secondary_pointer", True, "DE", "de"),
    ("https://zh.wikipedia.org/wiki/%E4%B8%AD%E5%8D%8E%E4%BA%BA%E6%B0%91%E5%85%B1%E5%92%8C%E5%9B%BD%E6%B0%91%E6%B3%95%E5%85%B8",
     "secondary_pointer", True, "CN", "zh"),
    ("https://ja.wikipedia.org/wiki/%E6%B0%91%E6%B3%95", "secondary_pointer", True, "JP", "ja"),
    ("https://news.ycombinator.com/item?id=12345", "secondary_pointer", True, None, "en"),
    ("https://www.spiegel.de/wirtschaft/inflation-destatis-a-123.html", "secondary_pointer", True, "DE", "de"),
    ("https://www.derstandard.at/story/1234/ogh-urteil", "secondary_pointer", True, "AT", "de"),
    ("https://www.nikkei.com/article/DGXZQO123456/", "secondary_pointer", True, "JP", "ja"),
    ("https://some-author.substack.com/p/summary-of-study", "secondary_pointer", True, None, None),
    ("https://example.org/blog/my-take-on-rfc9110", "secondary_pointer", True, None, None),
    ("https://unverified-site.example/report", "unknown", True, None, None),
])
def test_classify_source_tier_and_multilingual_jurisdiction_routing(
    url, expected_tier, expected_chase, expected_jurisdiction, expected_lang
):
    classified = classify_source_tier(url)
    assert classified.tier == expected_tier
    assert classified.requires_upstream_chase is expected_chase
    assert classified.jurisdiction == expected_jurisdiction
    assert classified.language_hint == expected_lang
    if expected_jurisdiction:
        assert classified.preferred_registries == JURISDICTION_REGISTRIES[expected_jurisdiction]


def test_build_chase_plan_prioritizes_primary_origins_and_flags_unresolved_pointers():
    # 1. Secondary pointer (Wikipedia DE) citing both a DOI and a German statute + EU ELI.
    wiki_url = "https://de.wikipedia.org/wiki/Datenschutz-Grundverordnung"
    excerpt = (
        "Die DSGVO (https://data.europa.eu/eli/reg/2016/679/oj) und eine Studie (doi:10.1038/s41586-024-07421-0) "
        "sowie https://www.gesetze-im-internet.de/bdsg_2018/index.html."
    )
    plan = build_chase_plan(wiki_url, excerpt)
    assert plan.requires_chase is True
    assert plan.unresolved_reason is None
    assert plan.source.tier == "secondary_pointer"
    assert plan.source.jurisdiction == "DE"
    assert len(plan.steps) == 3
    # Statutory/ELI references (priority 1) come before DOI (priority 2).
    assert [s.priority for s in plan.steps] == [1, 1, 2]
    assert {s.reference.kind for s in plan.steps[:2]} == {"eli", "statute_url"}
    assert plan.steps[2].reference.kind == "doi"
    assert "api.crossref.org" in plan.steps[2].egress_fqdns
    assert "api.openalex.org" in plan.steps[2].egress_fqdns
    assert "www.gesetze-im-internet.de" in plan.recommended_registries
    assert "eur-lex.europa.eu" in plan.recommended_registries
    # JSON-serializable for Praxis/MCP tool payloads.
    serialized = json.loads(json.dumps(plan.to_dict()))
    assert serialized["requires_chase"] is True and len(serialized["steps"]) == 3

    # 2. Secondary pointer with NO primary references flags unresolved_reason + native registries.
    empty_plan = build_chase_plan("https://www.derstandard.at/story/999/analysis", "Kommentar zum OGH-Urteil.")
    assert empty_plan.requires_chase is True
    assert empty_plan.steps == ()
    assert empty_plan.unresolved_reason == "secondary_pointer_without_primary_refs"
    assert "www.ris.bka.gv.at" in empty_plan.recommended_registries

    # 3. Primary source requires no chasing.
    primary_plan = build_chase_plan("https://eur-lex.europa.eu/eli/reg/2016/679/oj")
    assert primary_plan.requires_chase is False
    assert primary_plan.unresolved_reason is None
    assert primary_plan.source.tier == "primary"

    # 4. Invalid max_steps fails closed.
    with pytest.raises(ContractError) as exc:
        build_chase_plan(wiki_url, excerpt, max_steps=0)
    assert exc.value.code == "invalid_chase_plan"
