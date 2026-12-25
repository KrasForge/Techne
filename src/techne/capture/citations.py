"""Upstream primary-source identifier extraction and citation-chasing helpers (Domain III v2.2 / TECHNE-106).

Secondary articles (Wikipedia, news aggregators, wire rewrites, blog posts) are pointers, never
terminal evidence. This module provides pure, offline, deterministic helpers to:

1. Extract canonical primary-source identifiers from arbitrary text or URLs:
   - DOI (bare ``10.xxxx/...``, ``doi:...``, ``https://doi.org/...``) with Crossref & OpenAlex URLs
   - EU ELI (``data.europa.eu/eli/...``, ``eur-lex.europa.eu/eli/...``) and CELEX numbers
   - ECLI (``ECLI:EU:...``, ``ECLI:DE:...``, ``ECLI:AT:...``, and other member-state courts)
   - RFC, arXiv, PubMed (PMID), pinned GitHub commits, and official statutory/statistical URLs
2. Resolve any primary reference or URL to its canonical upstream primary or metadata resolver URL.
3. Classify source URLs as ``primary``, ``secondary_pointer``, or ``unknown``, with multilingual
   jurisdiction routing metadata (``DE``, ``AT``, ``EU``, ``CN``, ``JP``) and native primary registries.
4. Build an ordered, egress-allowlist-aware ``ChasePlan`` for ``r1_acquire`` upstream chasing.
"""

from dataclasses import dataclass
import re
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from techne.contract import ContractError

SourceTier = Literal["primary", "secondary_pointer", "unknown"]
ResolverKind = Literal["canonical", "crossref", "openalex", "eurlex"]

JURISDICTION_REGISTRIES: dict[str, tuple[str, ...]] = {
    "DE": (
        "www.gesetze-im-internet.de",
        "www.rechtsprechung-im-internet.de",
        "www.bundesverfassungsgericht.de",
        "www.destatis.de",
        "www.bundesbank.de",
    ),
    "AT": (
        "www.ris.bka.gv.at",
        "www.statistik.at",
        "www.oenb.at",
        "www.vfgh.gv.at",
    ),
    "EU": (
        "eur-lex.europa.eu",
        "data.europa.eu",
        "curia.europa.eu",
        "e-justice.europa.eu",
        "ec.europa.eu",
        "sdw-wsrest.ecb.europa.eu",
    ),
    "CN": (
        "flk.npc.gov.cn",
        "www.stats.gov.cn",
        "www.gov.cn",
        "www.pbc.gov.cn",
    ),
    "JP": (
        "laws.e-gov.go.jp",
        "www.e-stat.go.jp",
        "www.courts.go.jp",
        "www.boj.or.jp",
    ),
    "US": (
        "www.federalregister.gov",
        "www.congress.gov",
        "www.sec.gov",
        "www.supremecourt.gov",
        "www.nist.gov",
    ),
}

JURISDICTION_LANGUAGES: dict[str, str] = {
    "DE": "de",
    "AT": "de",
    "EU": "mul",
    "CN": "zh",
    "JP": "ja",
    "US": "en",
}

# Host suffix -> (category, jurisdiction, language_hint)
PRIMARY_HOSTS: dict[str, tuple[str, str | None, str | None]] = {
    "doi.org": ("doi_registry", None, None),
    "dx.doi.org": ("doi_registry", None, None),
    "api.crossref.org": ("doi_registry", None, None),
    "api.openalex.org": ("doi_registry", None, None),
    "data.europa.eu": ("eu_legislation", "EU", "mul"),
    "eur-lex.europa.eu": ("eu_legislation", "EU", "mul"),
    "curia.europa.eu": ("court_registry", "EU", "mul"),
    "e-justice.europa.eu": ("court_registry", "EU", "mul"),
    "ec.europa.eu": ("official_statistics", "EU", "mul"),
    "sdw-wsrest.ecb.europa.eu": ("official_statistics", "EU", "mul"),
    "ecb.europa.eu": ("official_statistics", "EU", "mul"),
    "gesetze-im-internet.de": ("national_statute", "DE", "de"),
    "rechtsprechung-im-internet.de": ("court_registry", "DE", "de"),
    "bundesverfassungsgericht.de": ("court_registry", "DE", "de"),
    "bundesgerichtshof.de": ("court_registry", "DE", "de"),
    "destatis.de": ("official_statistics", "DE", "de"),
    "bundesbank.de": ("official_statistics", "DE", "de"),
    "bafin.de": ("official_statistics", "DE", "de"),
    "ris.bka.gv.at": ("national_statute", "AT", "de"),
    "statistik.at": ("official_statistics", "AT", "de"),
    "oenb.at": ("official_statistics", "AT", "de"),
    "vfgh.gv.at": ("court_registry", "AT", "de"),
    "flk.npc.gov.cn": ("national_statute", "CN", "zh"),
    "stats.gov.cn": ("official_statistics", "CN", "zh"),
    "gov.cn": ("national_statute", "CN", "zh"),
    "pbc.gov.cn": ("official_statistics", "CN", "zh"),
    "court.gov.cn": ("court_registry", "CN", "zh"),
    "laws.e-gov.go.jp": ("national_statute", "JP", "ja"),
    "e-stat.go.jp": ("official_statistics", "JP", "ja"),
    "courts.go.jp": ("court_registry", "JP", "ja"),
    "boj.or.jp": ("official_statistics", "JP", "ja"),
    "rfc-editor.org": ("standards_rfc", None, "en"),
    "datatracker.ietf.org": ("standards_rfc", None, "en"),
    "w3.org": ("standards_rfc", None, "en"),
    "arxiv.org": ("preprint_archive", None, "en"),
    "pubmed.ncbi.nlm.nih.gov": ("biomedical_index", None, "en"),
    "ncbi.nlm.nih.gov": ("biomedical_index", None, "en"),
    "sec.gov": ("official_statistics", "US", "en"),
    "federalregister.gov": ("national_statute", "US", "en"),
    "congress.gov": ("national_statute", "US", "en"),
    "supremecourt.gov": ("court_registry", "US", "en"),
    "nist.gov": ("standards_rfc", "US", "en"),
}

STATUTE_CATEGORIES = frozenset({"eu_legislation", "national_statute", "court_registry"})

# Secondary pointer host suffix -> (category, inferred_jurisdiction, language_hint)
SECONDARY_POINTER_HOSTS: dict[str, tuple[str, str | None, str | None]] = {
    "wikipedia.org": ("encyclopedia_wiki", None, None),
    "wikidata.org": ("encyclopedia_wiki", None, None),
    "wikimedia.org": ("encyclopedia_wiki", None, None),
    "britannica.com": ("encyclopedia_wiki", None, "en"),
    "fandom.com": ("encyclopedia_wiki", None, None),
    "news.ycombinator.com": ("news_aggregator", None, "en"),
    "reddit.com": ("news_aggregator", None, None),
    "news.google.com": ("news_aggregator", None, None),
    "msn.com": ("news_aggregator", None, None),
    "yahoo.com": ("news_aggregator", None, None),
    "reuters.com": ("news_aggregator", None, "en"),
    "apnews.com": ("news_aggregator", None, "en"),
    "bloomberg.com": ("news_aggregator", None, "en"),
    "techcrunch.com": ("news_aggregator", None, "en"),
    "theverge.com": ("news_aggregator", None, "en"),
    "arstechnica.com": ("news_aggregator", None, "en"),
    "bbc.com": ("news_aggregator", None, "en"),
    "bbc.co.uk": ("news_aggregator", None, "en"),
    "nytimes.com": ("news_aggregator", "US", "en"),
    "theguardian.com": ("news_aggregator", None, "en"),
    "ft.com": ("news_aggregator", None, "en"),
    "spiegel.de": ("news_aggregator", "DE", "de"),
    "faz.net": ("news_aggregator", "DE", "de"),
    "handelsblatt.com": ("news_aggregator", "DE", "de"),
    "tagesschau.de": ("news_aggregator", "DE", "de"),
    "derstandard.at": ("news_aggregator", "AT", "de"),
    "orf.at": ("news_aggregator", "AT", "de"),
    "caixin.com": ("news_aggregator", "CN", "zh"),
    "scmp.com": ("news_aggregator", "CN", "en"),
    "nikkei.com": ("news_aggregator", "JP", "ja"),
    "medium.com": ("blog_or_commentary", None, None),
    "substack.com": ("blog_or_commentary", None, None),
    "blogspot.com": ("blog_or_commentary", None, None),
    "wordpress.com": ("blog_or_commentary", None, None),
    "dev.to": ("blog_or_commentary", None, "en"),
    "hashnode.dev": ("blog_or_commentary", None, "en"),
    "mirror.xyz": ("blog_or_commentary", None, "en"),
    "x.com": ("blog_or_commentary", None, None),
    "twitter.com": ("blog_or_commentary", None, None),
    "linkedin.com": ("blog_or_commentary", None, None),
    "quora.com": ("blog_or_commentary", None, None),
    "stackoverflow.com": ("blog_or_commentary", None, "en"),
}

WIKI_SUBDOMAIN_ROUTING: dict[str, tuple[str | None, str]] = {
    "de": ("DE", "de"),
    "zh": ("CN", "zh"),
    "ja": ("JP", "ja"),
    "en": (None, "en"),
    "fr": ("EU", "fr"),
}

TLD_JURISDICTION: dict[str, str] = {
    ".de": "DE",
    ".at": "AT",
    ".eu": "EU",
    ".cn": "CN",
    ".jp": "JP",
}

KIND_PRIORITY: dict[str, int] = {
    "eli": 1,
    "celex": 1,
    "ecli": 1,
    "statute_url": 1,
    "doi": 2,
    "rfc": 2,
    "pmid": 2,
    "arxiv": 2,
    "github_commit": 2,
    "primary_url": 3,
}

# Compiled extraction patterns
_DOI_URL_RE = re.compile(r"https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s\"'`]+)", re.IGNORECASE)
_DOI_BARE_RE = re.compile(
    r"(?:(?<=doi:)|(?<=doi:\s)|(?<=DOI:)|(?<=DOI:\s)|\b)(10\.\d{4,9}/[^\s\"'`]+)"
)
_ELI_RE = re.compile(
    r"https?://(?:data\.europa\.eu|eur-lex\.europa\.eu)/(eli/[^\s<>\"'`?#]+)", re.IGNORECASE
)
_CELEX_RE = re.compile(
    r"\bCELEX[:=\s]+([0-9CE][0-9]{4}[A-Z]{1,2}[0-9]{4}(?:\([0-9]+\))?)", re.IGNORECASE
)
_ECLI_RE = re.compile(r"\b(ECLI:([A-Z]{2}):([A-Za-z0-9]+):(\d{4}):([A-Za-z0-9._-]+))")
_RFC_URL_RE = re.compile(
    r"https?://(?:www\.rfc-editor\.org/rfc/rfc|datatracker\.ietf\.org/doc/html/rfc)(\d{3,5})(?:\.(?:html|txt))?",
    re.IGNORECASE,
)
_RFC_TEXT_RE = re.compile(r"\bRFC[\s-]?(\d{3,5})\b", re.IGNORECASE)
_ARXIV_URL_RE = re.compile(
    r"https?://arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)(?:\.pdf)?",
    re.IGNORECASE,
)
_ARXIV_TEXT_RE = re.compile(
    r"\barXiv:(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)\b", re.IGNORECASE
)
_PMID_URL_RE = re.compile(r"https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d{5,9})/?", re.IGNORECASE)
_PMID_TEXT_RE = re.compile(r"\bPMID[:\s]+(\d{5,9})\b", re.IGNORECASE)
_GITHUB_COMMIT_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/commit/([0-9a-fA-F]{7,40})\b"
)
_GITHUB_COMMIT_PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(?:commit|blob)/([0-9a-fA-F]{7,40})(?:/.*)?$")
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_BLOG_PATH_RE = re.compile(r"/(?:blog|posts|news|opinion|commentary|articles?)/", re.IGNORECASE)

_DE_TEXT_RE = re.compile(r"\b(?:BGB|StGB|HGB|GG|BVerfG|Destatis|Bundesgesetzblatt|Gesetze-im-Internet)\b")
_AT_TEXT_RE = re.compile(r"\b(?:ABGB|OGH|VfGH|BGBl\.?\s*(?:I|II|III)|RIS\s+Austria|Statistik\s+Austria)\b")
_EU_TEXT_RE = re.compile(r"\b(?:EUR-Lex|CELEX|GDPR|DSGVO|Regulation\s*\(EU\)|Directive\s*\(EU\)|CJEU|ECLI:EU)\b")
_CN_TEXT_RE = re.compile(r"(?:全国人大|国务院|国家统计局|中国人民银行|中华人民共和国)")
_JP_TEXT_RE = re.compile(r"(?:e-Gov|最高裁判所|総務省統計局|日本銀行|[\u3040-\u309f\u30a0-\u30ff]{2,})")


@dataclass(frozen=True)
class PrimaryReference:
    """One extracted canonical primary-source reference."""

    kind: str
    identifier: str
    raw: str
    canonical_url: str
    jurisdiction: str | None = None
    resolver_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identifier": self.identifier,
            "raw": self.raw,
            "canonical_url": self.canonical_url,
            "jurisdiction": self.jurisdiction,
            "resolver_urls": list(self.resolver_urls),
        }


@dataclass(frozen=True)
class SourceClassification:
    """Tier classification and multilingual jurisdiction routing for a source URL."""

    url: str
    host: str
    tier: SourceTier
    requires_upstream_chase: bool
    category: str
    jurisdiction: str | None = None
    language_hint: str | None = None
    preferred_registries: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "tier": self.tier,
            "requires_upstream_chase": self.requires_upstream_chase,
            "category": self.category,
            "jurisdiction": self.jurisdiction,
            "language_hint": self.language_hint,
            "preferred_registries": list(self.preferred_registries),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ChaseStep:
    """One ordered upstream primary-source acquisition step."""

    reference: PrimaryReference
    primary_url: str
    fallback_urls: tuple[str, ...]
    egress_fqdns: tuple[str, ...]
    jurisdiction: str | None
    preferred_registries: tuple[str, ...]
    priority: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference.to_dict(),
            "primary_url": self.primary_url,
            "fallback_urls": list(self.fallback_urls),
            "egress_fqdns": list(self.egress_fqdns),
            "jurisdiction": self.jurisdiction,
            "preferred_registries": list(self.preferred_registries),
            "priority": self.priority,
        }


@dataclass(frozen=True)
class ChasePlan:
    """Structured plan for chasing a source to primary origins."""

    source: SourceClassification
    requires_chase: bool
    steps: tuple[ChaseStep, ...]
    unresolved_reason: str | None = None
    recommended_registries: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.to_dict(),
            "requires_chase": self.requires_chase,
            "steps": [step.to_dict() for step in self.steps],
            "unresolved_reason": self.unresolved_reason,
            "recommended_registries": list(self.recommended_registries),
        }


def _strip_trailing_punctuation(token: str) -> str:
    """Remove trailing sentence punctuation while preserving balanced parentheses/brackets."""
    result = token.strip()
    while result:
        last = result[-1]
        if last in ".,;:!?'\"":
            result = result[:-1]
            continue
        if last == ")" and result.count(")") > result.count("("):
            result = result[:-1]
            continue
        if last == "]" and result.count("]") > result.count("["):
            result = result[:-1]
            continue
        if last == "}" and result.count("}") > result.count("{"):
            result = result[:-1]
            continue
        if last == ">" and result.count(">") > result.count("<"):
            result = result[:-1]
            continue
        break
    return result


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _match_host_table(
    host: str, table: dict[str, tuple[str, str | None, str | None]]
) -> tuple[str, str | None, str | None] | None:
    if not host:
        return None
    for suffix, info in table.items():
        if host == suffix or host.endswith("." + suffix):
            return info
    return None


def _normalize_jurisdiction(value: str | None) -> str | None:
    if not value:
        return None
    code = value.strip().upper()
    return code if code else None


def _infer_jurisdiction_from_text(text: str) -> str | None:
    if not text:
        return None
    if _EU_TEXT_RE.search(text):
        return "EU"
    if _AT_TEXT_RE.search(text):
        return "AT"
    if _DE_TEXT_RE.search(text):
        return "DE"
    if _CN_TEXT_RE.search(text):
        return "CN"
    if _JP_TEXT_RE.search(text):
        return "JP"
    return None


def _doi_reference(doi: str, raw: str) -> PrimaryReference:
    clean = _strip_trailing_punctuation(doi)
    canonical = f"https://doi.org/{clean}"
    crossref = f"https://api.crossref.org/works/{quote(clean, safe='')}"
    openalex = f"https://api.openalex.org/works/https://doi.org/{clean}"
    return PrimaryReference(
        kind="doi",
        identifier=clean,
        raw=raw,
        canonical_url=canonical,
        jurisdiction=None,
        resolver_urls=(canonical, crossref, openalex),
    )


def _eli_reference(eli_path: str, raw: str) -> PrimaryReference:
    clean = _strip_trailing_punctuation(eli_path).rstrip("/")
    canonical = f"https://data.europa.eu/{clean}"
    eurlex = f"https://eur-lex.europa.eu/{clean}"
    return PrimaryReference(
        kind="eli",
        identifier=clean,
        raw=raw,
        canonical_url=canonical,
        jurisdiction="EU",
        resolver_urls=(canonical, eurlex),
    )


def _celex_reference(celex: str, raw: str) -> PrimaryReference:
    clean = _strip_trailing_punctuation(celex).upper()
    canonical = f"https://eur-lex.europa.eu/legal-content/AUTO/?uri=CELEX:{clean}"
    en_url = f"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{clean}"
    return PrimaryReference(
        kind="celex",
        identifier=clean,
        raw=raw,
        canonical_url=canonical,
        jurisdiction="EU",
        resolver_urls=(canonical, en_url),
    )


def _ecli_reference(ecli: str, country: str, raw: str) -> PrimaryReference:
    clean = _strip_trailing_punctuation(ecli)
    jurisdiction = country.upper()
    canonical = f"https://e-justice.europa.eu/ecli/{clean}"
    resolvers: list[str] = [canonical]
    if jurisdiction == "EU":
        resolvers.append(f"https://curia.europa.eu/juris/liste.jsf?num={quote(clean, safe=':')}")
    elif jurisdiction == "DE":
        resolvers.append(f"https://www.rechtsprechung-im-internet.de/jportal/?quelle=jlink&query={quote(clean, safe=':')}")
    elif jurisdiction == "AT":
        resolvers.append(f"https://www.ris.bka.gv.at/Ergebnis.wxe?Abfrage=Justiz&Ecli={quote(clean, safe=':')}")
    return PrimaryReference(
        kind="ecli",
        identifier=clean,
        raw=raw,
        canonical_url=canonical,
        jurisdiction=jurisdiction,
        resolver_urls=tuple(resolvers),
    )


def _rfc_reference(number: str, raw: str) -> PrimaryReference:
    normalized = str(int(number))
    canonical = f"https://www.rfc-editor.org/rfc/rfc{normalized}.html"
    txt_url = f"https://www.rfc-editor.org/rfc/rfc{normalized}.txt"
    ietf_url = f"https://datatracker.ietf.org/doc/html/rfc{normalized}"
    return PrimaryReference(
        kind="rfc",
        identifier=f"RFC {normalized}",
        raw=raw,
        canonical_url=canonical,
        jurisdiction=None,
        resolver_urls=(canonical, txt_url, ietf_url),
    )


def _arxiv_reference(arxiv_id: str, raw: str) -> PrimaryReference:
    clean = _strip_trailing_punctuation(arxiv_id)
    canonical = f"https://arxiv.org/abs/{clean}"
    pdf_url = f"https://arxiv.org/pdf/{clean}.pdf"
    return PrimaryReference(
        kind="arxiv",
        identifier=f"arXiv:{clean}",
        raw=raw,
        canonical_url=canonical,
        jurisdiction=None,
        resolver_urls=(canonical, pdf_url),
    )


def _pmid_reference(pmid: str, raw: str) -> PrimaryReference:
    normalized = str(int(pmid))
    canonical = f"https://pubmed.ncbi.nlm.nih.gov/{normalized}/"
    api_url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&id={normalized}&retmode=json"
    return PrimaryReference(
        kind="pmid",
        identifier=f"PMID:{normalized}",
        raw=raw,
        canonical_url=canonical,
        jurisdiction=None,
        resolver_urls=(canonical, api_url),
    )


def _github_commit_reference(owner: str, repo: str, sha: str, raw: str) -> PrimaryReference:
    sha_lower = sha.lower()
    canonical = f"https://github.com/{owner}/{repo}/commit/{sha_lower}"
    api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{sha_lower}"
    return PrimaryReference(
        kind="github_commit",
        identifier=f"{owner}/{repo}@{sha_lower}",
        raw=raw,
        canonical_url=canonical,
        jurisdiction=None,
        resolver_urls=(canonical, api_url),
    )


def extract_primary_references(text: str) -> list[PrimaryReference]:
    """Extract deduplicated primary-source references from ``text`` in appearance order."""
    if not text:
        return []

    found: list[tuple[int, PrimaryReference]] = []
    consumed_spans: list[tuple[int, int]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in consumed_spans)

    def add(start: int, end: int, ref: PrimaryReference) -> None:
        found.append((start, ref))
        consumed_spans.append((start, end))

    # 1. URL-anchored structured identifiers first so bare regexes do not double-match them.
    for match in _DOI_URL_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(match.start(), match.start() + len(raw), _doi_reference(match.group(1), raw))

    for match in _ELI_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(match.start(), match.start() + len(raw), _eli_reference(match.group(1), raw))

    for match in _GITHUB_COMMIT_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(
            match.start(),
            match.start() + len(raw),
            _github_commit_reference(match.group(1), match.group(2), match.group(3), raw),
        )

    for match in _RFC_URL_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(match.start(), match.start() + len(raw), _rfc_reference(match.group(1), raw))

    for match in _ARXIV_URL_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(match.start(), match.start() + len(raw), _arxiv_reference(match.group(1), raw))

    for match in _PMID_URL_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        add(match.start(), match.start() + len(raw), _pmid_reference(match.group(1), raw))

    # 2. Textual / URI-embedded identifiers (CELEX, ECLI, bare DOI, RFC, arXiv, PMID).
    for match in _CELEX_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            raw = _strip_trailing_punctuation(match.group(0))
            add(match.start(), match.start() + len(raw), _celex_reference(match.group(1), raw))

    for match in _ECLI_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            raw = _strip_trailing_punctuation(match.group(1))
            add(match.start(), match.start() + len(raw), _ecli_reference(raw, match.group(2), raw))

    for match in _DOI_BARE_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            raw = _strip_trailing_punctuation(match.group(1))
            if "/" in raw and len(raw.split("/", 1)[1]) >= 1:
                add(match.start(), match.start() + len(raw), _doi_reference(raw, raw))

    for match in _RFC_TEXT_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            add(match.start(), match.end(), _rfc_reference(match.group(1), match.group(0)))

    for match in _ARXIV_TEXT_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            raw = _strip_trailing_punctuation(match.group(0))
            add(match.start(), match.start() + len(raw), _arxiv_reference(match.group(1), raw))

    for match in _PMID_TEXT_RE.finditer(text):
        if not overlaps(match.start(), match.end()):
            add(match.start(), match.end(), _pmid_reference(match.group(1), match.group(0)))

    # 3. Remaining statutory / official primary registry URLs not already captured above.
    for match in _URL_RE.finditer(text):
        raw = _strip_trailing_punctuation(match.group(0))
        end = match.start() + len(raw)
        if overlaps(match.start(), end):
            continue
        host = _host_of(raw)
        info = _match_host_table(host, PRIMARY_HOSTS)
        if info is None:
            continue
        category, jurisdiction, _ = info
        kind = "statute_url" if category in STATUTE_CATEGORIES else "primary_url"
        add(
            match.start(),
            end,
            PrimaryReference(
                kind=kind,
                identifier=raw,
                raw=raw,
                canonical_url=raw,
                jurisdiction=jurisdiction,
                resolver_urls=(raw,),
            ),
        )

    found.sort(key=lambda item: item[0])
    deduped: list[PrimaryReference] = []
    seen: set[tuple[str, str]] = set()
    for _, ref in found:
        key = (ref.kind, ref.identifier.lower())
        if key not in seen:
            seen.add(key)
            deduped.append(ref)
    return deduped


def resolve_upstream_url(ref: PrimaryReference | str, *, resolver: ResolverKind = "canonical") -> str:
    """Resolve a ``PrimaryReference`` or raw reference string to its canonical or metadata resolver URL."""
    if isinstance(ref, str):
        stripped = ref.strip()
        if not stripped:
            raise ContractError("unresolvable_reference", "empty reference")
        extracted = extract_primary_references(stripped)
        if extracted:
            target = extracted[0]
        else:
            parsed = urlsplit(stripped)
            if parsed.scheme in ("http", "https") and parsed.hostname:
                if resolver != "canonical":
                    raise ContractError("unsupported_resolver", f"{resolver} is not valid for generic url")
                return stripped
            raise ContractError("unresolvable_reference", stripped[:120])
    else:
        target = ref

    if resolver == "canonical":
        return target.canonical_url
    if resolver == "crossref":
        if target.kind != "doi":
            raise ContractError("unsupported_resolver", f"crossref requires kind='doi', got {target.kind!r}")
        return f"https://api.crossref.org/works/{quote(target.identifier, safe='')}"
    if resolver == "openalex":
        if target.kind != "doi":
            raise ContractError("unsupported_resolver", f"openalex requires kind='doi', got {target.kind!r}")
        return f"https://api.openalex.org/works/https://doi.org/{target.identifier}"
    if resolver == "eurlex":
        if target.kind == "eli":
            return f"https://eur-lex.europa.eu/{target.identifier}"
        if target.kind == "celex":
            return f"https://eur-lex.europa.eu/legal-content/AUTO/?uri=CELEX:{target.identifier}"
        raise ContractError("unsupported_resolver", f"eurlex requires kind='eli' or 'celex', got {target.kind!r}")
    raise ContractError("unsupported_resolver", f"unknown resolver {resolver!r}")


def classify_source_tier(
    url: str, *, text: str = "", jurisdiction_hint: str | None = None
) -> SourceClassification:
    """Classify a source URL as ``primary``, ``secondary_pointer``, or ``unknown`` with jurisdiction routing."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    explicit_jurisdiction = _normalize_jurisdiction(jurisdiction_hint)

    # Pinned GitHub commit or commit-SHA blob URLs are immutable primary artifacts.
    if host in ("github.com", "www.github.com") and _GITHUB_COMMIT_PATH_RE.match(parsed.path):
        jurisdiction = explicit_jurisdiction
        return SourceClassification(
            url=url,
            host=host,
            tier="primary",
            requires_upstream_chase=False,
            category="code_commit",
            jurisdiction=jurisdiction,
            language_hint=JURISDICTION_LANGUAGES.get(jurisdiction) if jurisdiction else "en",
            preferred_registries=JURISDICTION_REGISTRIES.get(jurisdiction, ()) if jurisdiction else (),
            reason="pinned git commit or SHA-addressed file blob",
        )

    primary_info = _match_host_table(host, PRIMARY_HOSTS)
    if primary_info is not None:
        category, host_jurisdiction, host_lang = primary_info
        jurisdiction = explicit_jurisdiction or host_jurisdiction or _infer_jurisdiction_from_text(text)
        language = host_lang or (JURISDICTION_LANGUAGES.get(jurisdiction) if jurisdiction else None)
        return SourceClassification(
            url=url,
            host=host,
            tier="primary",
            requires_upstream_chase=False,
            category=category,
            jurisdiction=jurisdiction,
            language_hint=language,
            preferred_registries=JURISDICTION_REGISTRIES.get(jurisdiction, ()) if jurisdiction else (),
            reason=f"recognized primary registry ({category})",
        )

    secondary_info = _match_host_table(host, SECONDARY_POINTER_HOSTS)
    if secondary_info is not None:
        category, host_jurisdiction, host_lang = secondary_info
        wiki_jurisdiction: str | None = None
        wiki_lang: str | None = None
        if host.endswith(".wikipedia.org"):
            subdomain = host.split(".", 1)[0]
            wiki_jurisdiction, wiki_lang = WIKI_SUBDOMAIN_ROUTING.get(subdomain, (None, subdomain))
        tld_jurisdiction = next((j for tld, j in TLD_JURISDICTION.items() if host.endswith(tld)), None)
        jurisdiction = (
            explicit_jurisdiction
            or host_jurisdiction
            or wiki_jurisdiction
            or _infer_jurisdiction_from_text(text)
            or tld_jurisdiction
        )
        language = host_lang or wiki_lang or (JURISDICTION_LANGUAGES.get(jurisdiction) if jurisdiction else None)
        return SourceClassification(
            url=url,
            host=host,
            tier="secondary_pointer",
            requires_upstream_chase=True,
            category=category,
            jurisdiction=jurisdiction,
            language_hint=language,
            preferred_registries=JURISDICTION_REGISTRIES.get(jurisdiction, ()) if jurisdiction else (),
            reason=f"secondary pointer ({category}) requires upstream primary-source chasing",
        )

    if _BLOG_PATH_RE.search(parsed.path):
        tld_jurisdiction = next((j for tld, j in TLD_JURISDICTION.items() if host.endswith(tld)), None)
        jurisdiction = explicit_jurisdiction or _infer_jurisdiction_from_text(text) or tld_jurisdiction
        language = JURISDICTION_LANGUAGES.get(jurisdiction) if jurisdiction else None
        return SourceClassification(
            url=url,
            host=host,
            tier="secondary_pointer",
            requires_upstream_chase=True,
            category="blog_or_commentary",
            jurisdiction=jurisdiction,
            language_hint=language,
            preferred_registries=JURISDICTION_REGISTRIES.get(jurisdiction, ()) if jurisdiction else (),
            reason="blog/commentary path heuristic requires upstream primary-source chasing",
        )

    tld_jurisdiction = next((j for tld, j in TLD_JURISDICTION.items() if host.endswith(tld)), None)
    jurisdiction = explicit_jurisdiction or _infer_jurisdiction_from_text(text) or tld_jurisdiction
    language = JURISDICTION_LANGUAGES.get(jurisdiction) if jurisdiction else None
    return SourceClassification(
        url=url,
        host=host,
        tier="unknown",
        requires_upstream_chase=True,
        category="unknown",
        jurisdiction=jurisdiction,
        language_hint=language,
        preferred_registries=JURISDICTION_REGISTRIES.get(jurisdiction, ()) if jurisdiction else (),
        reason="unverified host cannot serve as terminal primary evidence without upstream verification",
    )


def build_chase_plan(
    url: str,
    text: str = "",
    *,
    jurisdiction_hint: str | None = None,
    max_steps: int = 16,
) -> ChasePlan:
    """Build a prioritized, egress-aware plan to chase a source to primary origins."""
    if max_steps < 1:
        raise ContractError("invalid_chase_plan", "max_steps must be >= 1")

    source = classify_source_tier(url, text=text, jurisdiction_hint=jurisdiction_hint)
    refs = extract_primary_references(f"{url}\n{text}" if text else url)

    steps: list[ChaseStep] = []
    seen_urls: set[str] = set()
    registries: list[str] = list(source.preferred_registries)

    ordered_refs = sorted(refs, key=lambda r: KIND_PRIORITY.get(r.kind, 9))
    for ref in ordered_refs:
        primary_url = ref.canonical_url
        if primary_url in seen_urls:
            continue
        seen_urls.add(primary_url)
        fallbacks = tuple(u for u in ref.resolver_urls if u != primary_url)
        fqdns = tuple(dict.fromkeys(h for h in (_host_of(u) for u in (primary_url, *fallbacks)) if h))
        ref_jurisdiction = ref.jurisdiction or source.jurisdiction
        ref_registries = JURISDICTION_REGISTRIES.get(ref_jurisdiction, ()) if ref_jurisdiction else ()
        for reg in ref_registries:
            if reg not in registries:
                registries.append(reg)
        steps.append(
            ChaseStep(
                reference=ref,
                primary_url=primary_url,
                fallback_urls=fallbacks,
                egress_fqdns=fqdns,
                jurisdiction=ref_jurisdiction,
                preferred_registries=ref_registries,
                priority=KIND_PRIORITY.get(ref.kind, 9),
            )
        )
        if len(steps) >= max_steps:
            break

    requires_chase = source.requires_upstream_chase
    unresolved_reason: str | None = None
    if requires_chase and not steps:
        unresolved_reason = (
            "secondary_pointer_without_primary_refs"
            if source.tier == "secondary_pointer"
            else "unknown_source_without_primary_refs"
        )

    return ChasePlan(
        source=source,
        requires_chase=requires_chase,
        steps=tuple(steps),
        unresolved_reason=unresolved_reason,
        recommended_registries=tuple(registries),
    )
