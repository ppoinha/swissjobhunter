"""
Scraper registry — add new scrapers here to make them auto-discoverable.
"""
from .base import BaseScraper, ScrapedJob
from .efinancialcareers import EFinancialCareersScraper
from .indeed_ch import IndeedChScraper
from .jobs_ch import JobsChScraper
from .jobscout24 import JobScout24Scraper
from .jobup_ch import JobupChScraper
from .linkedin_rss import LinkedInRssScraper
from .michael_page import MichaelPageScraper
from .swissdevjobs import SwissDevJobsScraper
from .zuri_jobs import ZuriJobsScraper

# Map source name → scraper class
SCRAPER_REGISTRY: dict[str, type[BaseScraper]] = {
    "jobs.ch": JobsChScraper,
    "jobscout24.ch": JobScout24Scraper,
    "swissdevjobs.ch": SwissDevJobsScraper,
    "indeed.ch": IndeedChScraper,
    "jobup.ch": JobupChScraper,
    "züri.jobs": ZuriJobsScraper,
    "efinancialcareers.ch": EFinancialCareersScraper,
    "linkedin.com": LinkedInRssScraper,
    "michael-page.ch": MichaelPageScraper,
}

ALL_SOURCES = list(SCRAPER_REGISTRY.keys())

# Sources searched when the caller names none. indeed.ch is left out: its RSS
# feed is gone (HTTP 404), so including it only adds a failure to every search.
# It can still be asked for by name.
RETIRED_SOURCES = frozenset({"indeed.ch"})
DEFAULT_SOURCES = [s for s in ALL_SOURCES if s not in RETIRED_SOURCES]

__all__ = [
    "BaseScraper", "ScrapedJob", "SCRAPER_REGISTRY", "ALL_SOURCES",
    "DEFAULT_SOURCES", "RETIRED_SOURCES",
    "JobsChScraper", "JobScout24Scraper", "SwissDevJobsScraper", "IndeedChScraper",
    "JobupChScraper", "ZuriJobsScraper", "EFinancialCareersScraper",
    "LinkedInRssScraper", "MichaelPageScraper",
]
