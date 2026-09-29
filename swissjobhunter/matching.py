"""
CV ↔ job description keyword matching.

A fast, deterministic pre-filter: no LLM involved. Both texts are scanned for
the same skill vocabulary, and the score is the weighted share of the job's
skills that the CV also mentions:

    score = sum(weight of JD skills found in the CV) / sum(weight of all JD skills)

The built-in vocabulary is deliberately broad (software, data/ML, cloud,
engineering, finance, business, languages). The caller — normally Claude, after
reading the CV — can pass extra CV-specific skills with weights, which join the
vocabulary for that call:

    2.0 core expertise · 1.5 solid secondary skill · 1.0 supporting skill

The keyword score is only a ranking signal. Claude does the real alignment on
the top matches by reading the full job description against the CV.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

# label → alternative spellings (matched as literals, case-insensitive, on word
# boundaries; spaces and hyphens inside a term match either separator or none).
_VOCABULARY: dict[str, tuple[str, ...]] = {
    # ── programming languages ────────────────────────────────────────────────
    "python": ("python",),
    "java": ("java",),
    "javascript": ("javascript",),
    "typescript": ("typescript",),
    "c++": ("c++", "cpp"),
    "c#": ("c#", "csharp"),
    "go": ("golang", "go developer", "go engineer"),
    "rust": ("rust",),
    "scala": ("scala",),
    "kotlin": ("kotlin",),
    "swift": ("swift",),
    "ruby": ("ruby",),
    "php": ("php",),
    "matlab": ("matlab",),
    "sql": ("sql",),
    "bash": ("bash", "shell scripting"),
    # ── web & backend ────────────────────────────────────────────────────────
    "react": ("react", "react.js", "reactjs"),
    "angular": ("angular",),
    "vue": ("vue", "vue.js", "vuejs"),
    "node.js": ("node.js", "nodejs"),
    "html/css": ("html", "css"),
    "graphql": ("graphql",),
    "rest api": ("rest api", "restful", "rest apis"),
    "spring": ("spring boot", "spring framework"),
    "django": ("django",),
    "flask": ("flask",),
    "fastapi": ("fastapi",),
    ".net": (".net", "dotnet", "asp.net"),
    "microservices": ("microservices", "microservice"),
    # ── data ─────────────────────────────────────────────────────────────────
    "spark": ("spark", "pyspark"),
    "hadoop": ("hadoop",),
    "kafka": ("kafka",),
    "airflow": ("airflow",),
    "dbt": ("dbt",),
    "snowflake": ("snowflake",),
    "databricks": ("databricks",),
    "bigquery": ("bigquery",),
    "etl": ("etl", "elt"),
    "data warehouse": ("data warehouse", "data warehousing", "data lake", "lakehouse"),
    "data pipelines": ("data pipeline", "data pipelines"),
    "data engineering": ("data engineering", "data engineer"),
    "data science": ("data science", "data scientist"),
    "data analysis": ("data analysis", "data analytics", "data analyst"),
    "statistics": ("statistics", "statistical"),
    "pandas": ("pandas",),
    "tableau": ("tableau",),
    "power bi": ("power bi", "powerbi"),
    "ms office/excel": ("ms excel", "microsoft excel", "ms office", "microsoft office"),
    "postgresql": ("postgresql", "postgres"),
    "mysql": ("mysql",),
    "oracle": ("oracle",),
    "mongodb": ("mongodb",),
    "redis": ("redis",),
    "elasticsearch": ("elasticsearch", "opensearch"),
    "nosql": ("nosql",),
    # ── AI / ML ──────────────────────────────────────────────────────────────
    "machine learning": ("machine learning",),
    "deep learning": ("deep learning", "neural network", "neural networks"),
    "computer vision": ("computer vision",),
    "nlp": ("nlp", "natural language processing"),
    "llm": ("llm", "llms", "large language model", "large language models"),
    "generative ai": ("generative ai", "genai", "gen ai"),
    "rag": ("rag", "retrieval augmented generation", "retrieval-augmented generation"),
    "ai agents": ("ai agents", "agentic", "multi-agent"),
    "pytorch": ("pytorch",),
    "tensorflow": ("tensorflow", "keras"),
    "scikit-learn": ("scikit-learn", "sklearn"),
    "mlops": ("mlops",),
    "reinforcement learning": ("reinforcement learning",),
    "transformers": ("transformer", "transformers"),
    "time series": ("time series", "time-series", "forecasting"),
    "recommender systems": ("recommender system", "recommender systems", "recommendation system"),
    "opencv": ("opencv",),
    "cuda": ("cuda",),
    "tensorrt": ("tensorrt",),
    "onnx": ("onnx",),
    "model optimization": ("quantization", "model optimization", "pruning"),
    "robotics": ("robotics", "robot"),
    "ros": ("ros", "ros2"),
    "slam": ("slam",),
    "sensor fusion": ("sensor fusion",),
    "autonomous driving": ("autonomous driving", "self-driving", "adas"),
    "lidar": ("lidar",),
    "object detection": ("object detection",),
    # ── cloud / devops / infrastructure ──────────────────────────────────────
    "aws": ("aws", "amazon web services"),
    "azure": ("azure",),
    "gcp": ("gcp", "google cloud"),
    "docker": ("docker", "containers"),
    "kubernetes": ("kubernetes", "k8s", "openshift"),
    "terraform": ("terraform",),
    "ansible": ("ansible",),
    "helm": ("helm chart", "helm charts"),
    "ci/cd": ("ci/cd", "continuous integration", "continuous delivery", "continuous deployment"),
    "jenkins": ("jenkins",),
    "gitlab": ("gitlab",),
    "github actions": ("github actions",),
    "git": ("git",),
    "linux": ("linux", "unix"),
    "devops": ("devops",),
    "sre": ("sre", "site reliability"),
    "observability": ("observability", "prometheus", "grafana", "datadog"),
    "networking": ("tcp/ip", "networking", "network engineering"),
    # ── security ─────────────────────────────────────────────────────────────
    "cybersecurity": ("cybersecurity", "cyber security", "information security", "infosec"),
    "iam": ("iam", "identity and access management"),
    "penetration testing": ("penetration testing", "pentesting", "pentest"),
    "iso 27001": ("iso 27001", "iso27001"),
    "siem": ("siem",),
    # ── engineering / industry ───────────────────────────────────────────────
    "embedded": ("embedded", "firmware", "microcontroller"),
    "rtos": ("rtos",),
    "fpga": ("fpga", "vhdl", "verilog"),
    "autosar": ("autosar",),
    "plc": ("plc",),
    "cad": ("cad", "solidworks", "catia", "autocad"),
    "simulink": ("simulink",),
    "test automation": ("test automation", "automated testing"),
    "unit testing": ("unit testing", "unit tests", "tdd", "test-driven"),
    "system design": ("system design", "software architecture", "distributed systems"),
    "gmp": ("gmp", "gxp"),
    "iso 13485": ("iso 13485", "medical device", "medical devices"),
    "regulatory affairs": ("regulatory affairs",),
    # ── enterprise tools ─────────────────────────────────────────────────────
    "sap": ("sap", "s/4hana"),
    "salesforce": ("salesforce",),
    "servicenow": ("servicenow",),
    "jira": ("jira", "confluence"),
    # ── finance ──────────────────────────────────────────────────────────────
    "risk management": ("risk management", "risk modelling", "risk modeling"),
    "compliance": ("compliance",),
    "aml/kyc": ("aml", "kyc", "anti-money laundering"),
    "trading": ("trading",),
    "derivatives": ("derivatives",),
    "portfolio management": ("portfolio management",),
    "asset management": ("asset management",),
    "wealth management": ("wealth management", "private banking"),
    "accounting": ("accounting", "bookkeeping"),
    "ifrs": ("ifrs", "us gaap", "swiss gaap"),
    "audit": ("audit", "auditing"),
    "controlling": ("controlling", "fp&a"),
    "financial modelling": ("financial modelling", "financial modeling", "valuation"),
    "treasury": ("treasury",),
    "fintech": ("fintech",),
    # ── business / management ────────────────────────────────────────────────
    "project management": ("project management", "project manager", "pmp", "prince2"),
    "product management": ("product management", "product manager", "product owner"),
    "stakeholder management": ("stakeholder management", "stakeholders"),
    "leadership": ("leadership", "people management", "team lead", "line management"),
    "business analysis": ("business analysis", "business analyst", "requirements engineering"),
    "consulting": ("consulting", "consultant"),
    "change management": ("change management",),
    "agile": ("agile", "scrum", "kanban", "scaled agile"),
    "itil": ("itil",),
    "sales": ("sales", "business development", "account management"),
    "marketing": ("marketing", "seo"),
    "crm": ("crm",),
    "supply chain": ("supply chain", "procurement", "logistics"),
    "lean / six sigma": ("lean management", "lean manufacturing", "six sigma", "continuous improvement"),
    # ── education ────────────────────────────────────────────────────────────
    "phd": ("phd", "ph.d", "doctorate", "doctoral"),
    "master's degree": ("master's degree", "masters degree", "master degree", "msc", "m.sc"),
    "bachelor's degree": ("bachelor's degree", "bachelors degree", "bachelor degree", "bsc", "b.sc"),
    # ── languages (routinely required in Switzerland) ────────────────────────
    "german": ("german", "deutsch", "allemand"),
    "french": ("french", "französisch", "franzoesisch", "français", "francais"),
    "italian": ("italian", "italienisch", "italiano"),
    "english": ("english", "englisch", "anglais"),
}

LANGUAGE_SKILLS = ("german", "french", "italian", "english")

# Minimum description length for a meaningful score. Shorter "descriptions"
# are search-card stubs; score the title instead and say so.
_MIN_JD_CHARS = 200


def _literal(term: str) -> str:
    escaped = re.escape(term.lower())
    # Treat spaces and hyphens inside a term as interchangeable/optional.
    return re.sub(r"(\\ |\\-)", r"[\\s\\-]?", escaped)


def _compile(alternatives: Iterable[str]) -> re.Pattern[str]:
    body = "|".join(_literal(a) for a in alternatives)
    return re.compile(rf"(?<![\w+#]){'(?:' + body + ')'}(?![\w+#])", re.IGNORECASE)


@dataclass(frozen=True)
class Skill:
    label: str
    pattern: re.Pattern[str]
    weight: float = 1.0


DEFAULT_SKILLS: tuple[Skill, ...] = tuple(
    Skill(label, _compile(alts)) for label, alts in _VOCABULARY.items()
)


def build_skills(extra: Optional[Iterable[dict]] = None) -> list[Skill]:
    """
    The built-in vocabulary plus caller-supplied skills.

    `extra` items look like {"keyword": "kubernetes", "weight": 2.0}. A keyword
    that names a built-in label re-weights it (keeping its synonyms); anything
    else is added as a new literal term.
    """
    skills = {s.label: s for s in DEFAULT_SKILLS}
    for item in extra or []:
        keyword = str(item.get("keyword", "")).strip().lower()
        if not keyword:
            continue
        try:
            weight = min(max(float(item.get("weight", 1.0)), 0.1), 3.0)
        except (TypeError, ValueError):
            weight = 1.0
        if keyword in skills:
            skills[keyword] = Skill(keyword, skills[keyword].pattern, weight)
        else:
            skills[keyword] = Skill(keyword, _compile([keyword]), weight)
    return list(skills.values())


def find_skills(text: str, skills: Iterable[Skill]) -> dict[str, float]:
    """Return {label: weight} for every skill mentioned in `text`."""
    return {s.label: s.weight for s in skills if s.pattern.search(text or "")}


@dataclass
class MatchResult:
    score: float
    matched_skills: list[str]
    missing_skills: list[str]
    explanation: str
    basis: str = "description"   # "description" | "title"
    languages_required: list[str] = field(default_factory=list)


def score_job(
    cv_skills: dict[str, float],
    title: str,
    description: str,
    skills: Iterable[Skill],
) -> MatchResult:
    """
    Weighted keyword-overlap score of one job against a CV's skills.

    Uses the description when there is one worth scoring, else the title
    (flagged via `basis="title"` — a much weaker signal).
    """
    skills = list(skills)
    basis = "description"
    jd_text = f"{title}\n{description or ''}"
    if len((description or "").strip()) < _MIN_JD_CHARS:
        basis = "title"
        jd_text = title

    jd_skills = find_skills(jd_text, skills)
    languages = [lang for lang in LANGUAGE_SKILLS if lang in jd_skills]

    if not jd_skills:
        note = (
            "No description yet — fetch it with get_job_details for a real score."
            if basis == "title"
            else "No recognizable skills found in the job description."
        )
        return MatchResult(0.0, [], [], note, basis, languages)

    matched = {k: w for k, w in jd_skills.items() if k in cv_skills}
    missing = {k: w for k, w in jd_skills.items() if k not in cv_skills}
    score = min(sum(matched.values()) / sum(jd_skills.values()), 1.0)

    matched_list = sorted(matched, key=lambda k: -matched[k])
    missing_list = sorted(missing, key=lambda k: -missing[k])
    explanation = (
        f"Matched {len(matched)}/{len(jd_skills)} skills (weighted score {score:.0%}). "
        + (f"Key matches: {', '.join(matched_list[:5])}. " if matched_list else "")
        + (f"Missing: {', '.join(missing_list[:5])}." if missing_list else "All listed skills covered.")
        + (" Scored on the title only." if basis == "title" else "")
    )
    return MatchResult(round(score, 3), matched_list, missing_list, explanation, basis, languages)


# ── job description trimming ──────────────────────────────────────────────────

# Section headers that signal the start of requirements content
_REQ_START = re.compile(
    r"^[ \t]*("
    r"requirement|qualification|what you('ll| will)? (need|bring)|"
    r"your (profile|background|experience|skills)|"
    r"who you are|what we('re| are) looking for|"
    r"must.have|nice.to.have|preferred|"
    r"responsibilities|what you('ll| will)? do|role overview|about the role|"
    r"ihr profil|anforderung|aufgaben|was (wir suchen|sie mitbringen)|"
    r"votre profil|compétences requises"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

# Section headers that signal boilerplate we want to drop
_NOISE_START = re.compile(
    r"^[ \t]*("
    r"about (us|the company|the team)|who we are|our (company|mission|values|culture)|"
    r"we offer|what we offer|benefits|perks|compensation|salary|"
    r"how to apply|application process|equal opportunity|diversity|"
    r"über uns|wir bieten|unser angebot|"
    r"à propos|nous offrons"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def extract_jd_requirements(jd: str) -> str:
    """
    Extract only the requirements/responsibilities sections from a JD.
    Falls back to the full text if no known headers are found.
    """
    lines = jd.splitlines()
    total = len(lines)
    if total < 10:
        return jd

    # Find all candidate section boundaries
    req_positions = [m.start() for m in _REQ_START.finditer(jd)]
    noise_positions = [m.start() for m in _NOISE_START.finditer(jd)]

    if not req_positions:
        return jd  # no recognisable structure — return full text

    # Build character-offset ranges to keep
    keep_ranges: list[tuple[int, int]] = []
    for start_char in req_positions:
        # A header inside the range already kept would repeat that text.
        if keep_ranges and start_char < keep_ranges[-1][1]:
            continue
        # End at the next noise section, or the end of the text
        end_candidates = [p for p in noise_positions if p > start_char]
        end_char = end_candidates[0] if end_candidates else len(jd)
        keep_ranges.append((start_char, end_char))

    if not keep_ranges:
        return jd

    extracted = "\n\n".join(jd[s:e].strip() for s, e in keep_ranges)
    # Sanity check: if extraction is tiny, the headers probably didn't match well
    if len(extracted) < 200:
        return jd
    return extracted
