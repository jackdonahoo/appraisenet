"""Read evidence from a shortlist's public listing pages."""
from __future__ import annotations

import json
from html.parser import HTMLParser
from math import isfinite
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


class ListingPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links = []
        self.structured = []
        self._script = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        values = dict(attrs)
        if tag == "a" and values.get("href"):
            self.links.append(values["href"])
        if tag == "script" and values.get("type") == "application/ld+json":
            self._script = []

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._script is not None:
            try:
                self.structured.append(json.loads("".join(self._script)))
            except ValueError:
                pass
            self._script = None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_host(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password or parts.port is not None:
        return ""
    return parts.hostname or ""


def read_page(url: str) -> ListingPage:
    parser = ListingPage()
    with build_opener(NoRedirect).open(url, timeout=8) as response:
        parser.feed(response.read(2_000_000).decode("utf-8", errors="replace"))
    return parser


def dealer_link(url: str, vin: str) -> str:
    host = https_host(url)
    if host != "autos-xchange.com" or not urlsplit(url).path.startswith("/cars/"):
        return ""
    try:
        page = read_page(url)
        for link in page.links:
            if (https_host(link) not in {"", host} and vin.casefold() in urlsplit(link).path.casefold()
                    and not any(character.isspace() for character in link)):
                return link
    except (OSError, ValueError):
        pass
    return ""


def objects(value):
    if isinstance(value, list):
        for element in value:
            yield from objects(element)
    if isinstance(value, dict):
        yield value
        for element in value.values():
            yield from objects(element)


def check_dealer_page(url: str, vin: str, price: float, approved_hosts: set[str]) -> dict:
    if not url:
        return {"dealer_page_status": "dealer listing link unavailable"}
    result = {"dealer_url": url}
    if https_host(url) not in approved_hosts:
        return {**result, "dealer_page_status": "dealer listing linked for manual check"}
    try:
        page = read_page(url)
    except (OSError, ValueError):
        return {**result, "dealer_page_status": "dealer page unavailable"}
    offers = []
    for item in objects(page.structured):
        if str(item.get("vehicleIdentificationNumber", "")).strip().upper() != vin:
            continue
        for offer in objects(item.get("offers")):
            if offer.get("priceCurrency") != "USD" or "price" not in offer:
                continue
            try:
                amount = float(offer["price"])
            except (TypeError, ValueError):
                continue
            if amount > 0 and isfinite(amount):
                availability = str(offer.get("availability") or "").rsplit("/", 1)[-1]
                offers.append((amount, availability))
    if len(set(offers)) != 1:
        return {**result, "dealer_page_status": "exact VIN and advertised offer could not be confirmed"}
    amount, availability = offers[0]
    return {**result, "dealer_page_status": ("dealer VIN and advertised price match" if amount == price
                                            else "dealer advertised price differs"),
            "dealer_price": amount, "dealer_reported_availability": availability or None}
