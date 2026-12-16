"""Collect SEC filing metadata for offline event research."""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timezone

import requests

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/"


class SecEvents:
    def __init__(self, user_agent):
        if not user_agent or not user_agent.strip():
            raise ValueError("SEC_USER_AGENT must identify the requester and provide contact information")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
        self._last_request = 0.0
        self._tickers = None

    def _get(self, url):
        wait = 0.2 - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()
        response = self.session.get(url, timeout=30)
        response.raise_for_status()
        return response.json()

    def filings(self, symbol, since):
        """Return 8-K metadata with acceptance times; include older SEC submission files."""
        if self._tickers is None:
            self._tickers = self._get(TICKERS_URL)
        ticker = symbol.upper()
        matches = [row for row in self._tickers.values() if row.get("ticker", "").upper() == ticker]
        if len(matches) != 1:
            raise ValueError(f"{ticker}: SEC ticker-to-CIK mapping is missing or ambiguous")
        cik = str(matches[0]["cik_str"]).zfill(10)
        data = self._get(f"{SUBMISSIONS_URL}CIK{cik}.json")
        filings = data["filings"]
        chunks = [filings["recent"]]
        for entry in filings.get("files", []):
            if date.fromisoformat(entry["filingTo"]) < since:
                continue
            name = entry["name"]
            if not re.fullmatch(r"CIK\d{10}-submissions-\d+\.json", name):
                raise ValueError(f"Unexpected SEC submissions file name: {name!r}")
            chunks.append(self._get(SUBMISSIONS_URL + name))

        events = {}
        for chunk in chunks:
            fields = ("form", "accessionNumber", "acceptanceDateTime", "filingDate", "items")
            columns = [chunk[field] for field in fields]
            if len({len(column) for column in columns}) != 1:
                raise ValueError(f"{ticker}: inconsistent SEC submission columns")
            for form, accession, accepted, filed, items in zip(*columns):
                if form not in ("8-K", "8-K/A") or date.fromisoformat(filed) < since:
                    continue
                timestamp = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    raise ValueError(f"{ticker}: SEC acceptance timestamp lacks a timezone")
                events[accession] = {
                    "accession": accession, "form": form,
                    "accepted_at": timestamp.astimezone(timezone.utc).isoformat(),
                    "filing_date": filed,
                    "items": [x.strip() for x in items.split(",") if x.strip()],
                }
        return {"symbol": ticker, "cik": cik, "since": since.isoformat(),
                "events": sorted(events.values(), key=lambda event: event["accepted_at"])}
