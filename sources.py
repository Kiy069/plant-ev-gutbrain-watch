"""Queries and metadata adapters for PubMed and Europe PMC."""

from datetime import timedelta
from html import unescape
from html.parser import HTMLParser
import json
import os
import re
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EUROPE_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
LANES = {
    "plant_disease": "植物囊泡 × 帕金森病／阿尔茨海默病",
    "plant_gut": "植物囊泡 × 肠脑轴／肠道",
    "disease_gut": "帕金森病／阿尔茨海默病 × 肠脑轴／肠道机制",
}
TERM_GROUPS = ("plant_ev", "plant_origin", "ev", "pd", "ad", "gut_brain", "gut", "context_mechanism")
MONTHS = {name: idx for idx, name in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1
)}


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "sec", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "sec", "li"}:
            self.parts.append(" ")


def plain(value):
    parser = TextExtractor()
    parser.feed(value or "")
    return " ".join("".join(parser.parts).split())


def normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold().replace("α", "alpha ")
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def clean_doi(value):
    value = unescape(value or "").strip().lower()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    return value if re.fullmatch(r"10\.\d{4,9}/[^\s]+", value) else ""


def detect_terms(record, terms):
    text = record["title"] + "\n" + record["abstract"]
    haystack = " " + normalize(text) + " "
    hits = {
        group: any(" " + normalize(phrase) + " " in haystack for phrase in phrases)
        for group, phrases in terms.items()
    }
    plant_ev = hits["plant_ev"] or (
        hits["plant_origin"] and hits["ev"] and has_plant_origin(text, terms)
    )
    disease = hits["pd"] or hits["ad"]
    gut = hits["gut_brain"] or hits["gut"]
    topics = [group for group in ("pd", "ad", "ev", "gut_brain", "gut") if hits[group]]
    if plant_ev:
        topics.append("plant_ev")
    if "preprint" in record["publication_types"] or record.get("europe_source") == "PPR":
        topics.append("preprint")

    if plant_ev and disease and gut:
        return "direct", topics
    if (plant_ev and (disease or gut)) or (disease and gut and hits["ev"]):
        return "bridge", topics
    if disease and gut and hits["context_mechanism"]:
        return "context", topics
    return "", topics


def has_plant_origin(text, terms):
    plants = "(?:" + "|".join(map(re.escape, terms["plant_origin"])) + ")"
    vesicles = "(?:" + "|".join(map(re.escape, terms["ev"])) + ")"
    before_ev = rf"\b{plants} (?:derived |origin |based |leaf |seed |root |fruit |juice |like ){{0,3}}{vesicles}\b"
    after_ev = (
        rf"\b{vesicles} (?:evs? )?(?:derived|isolated|obtained|purified|extracted|secreted) "
        rf"(?:from|by) (?:the |fresh |edible )?{plants}\b"
    )
    pattern = re.compile(f"{before_ev}|{after_ev}")
    return any(pattern.search(normalize(part)) for part in re.split(r"(?<=[.!?])\s+|\n", text))


def build_query(provider, lane, terms, start, end):
    def group(name):
        phrases = []
        for phrase in terms[name]:
            if phrase in {"alzheimer", "parkinson"} and name in {"pd", "ad"}:
                field = f"{phrase}*[tiab]" if provider == "PubMed" else f"TITLE_ABS:{phrase}*"
                phrases.append(field)
                continue
            if provider == "PubMed":
                if " " in phrase:
                    phrases.append(f'"{phrase}"[Title/Abstract:~0]')
                else:
                    phrases.append(f"{phrase}[tiab]")
            else:
                phrases.append(f'TITLE_ABS:"{phrase}"')
        return "(" + " OR ".join(phrases) + ")"

    plant = f"({group('plant_ev')} OR ({group('plant_origin')} AND {group('ev')}))"
    disease = f"({group('pd')} OR {group('ad')})"
    gut = f"({group('gut_brain')} OR {group('gut')})"

    if lane == "plant_disease":
        topic = f"{plant} AND {disease}"
    elif lane == "plant_gut":
        topic = f"{plant} AND {gut}"
    elif lane == "disease_gut":
        topic = f"{disease} AND {gut} AND ({group('ev')} OR {group('context_mechanism')})"
    else:
        raise ValueError(f"未知检索主题 {lane}")

    if provider == "PubMed":
        start_text, end_text = (item.strftime("%Y/%m/%d") for item in (start, end))
        dates = (
            f'("{start_text}"[dp] : "{end_text}"[dp] OR '
            f'"{start_text}"[edat] : "{end_text}"[edat])'
        )
    else:
        date_range = f"[{start.isoformat()} TO {end.isoformat()}]"
        dates = f"(FIRST_PDATE:{date_range} OR FIRST_IDATE:{date_range})"
    return f"({topic}) AND {dates}"


def build_queries(provider, lane, terms, start, end):
    query = build_query(provider, lane, terms, start, end)
    if provider != "PubMed" or len(urlencode({"term": query})) <= 3650:
        return [query]
    groups = {
        "plant_disease": ("plant_ev", "plant_origin", "ev", "pd", "ad"),
        "plant_gut": ("plant_ev", "plant_origin", "ev", "gut_brain", "gut"),
        "disease_gut": ("pd", "ad", "gut_brain", "gut", "ev", "context_mechanism"),
    }
    candidates = [name for name in groups[lane] if len(terms[name]) > 1]
    if not candidates:
        raise ValueError("检索式过长，请缩短配置中的检索词")
    group = max(candidates, key=lambda name: sum(len(term) + 30 for term in terms[name]))
    phrases = terms[group]
    midpoint = len(phrases) // 2
    return [part for subset in (phrases[:midpoint], phrases[midpoint:])
            for part in build_queries(provider, lane, {**terms, group: subset}, start, end)]


class HttpClient:
    def __init__(self, min_interval=0):
        self.min_interval = min_interval
        self.next_request = 0.0

    def get(self, url, params, accept, *, allow_post=False):
        query = urlencode(params)
        request_url = url + "?" + query
        post_body = None
        if allow_post and len(request_url) > 7000:
            request_url, post_body = url, query.encode("ascii")
        headers = {"User-Agent": "PlantEV-GutBrain-Watch/1.0 (literature monitor)", "Accept": accept}
        request = Request(request_url, data=post_body, headers=headers)
        for attempt in range(3):
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.min_interval
            try:
                with urlopen(request, timeout=28) as response:
                    return response.read()
            except HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise RuntimeError(f"{url} 请求失败（HTTP {error.code}）") from error
                retry_after = error.headers.get("Retry-After", "")
                time.sleep(min(30, int(retry_after)) if retry_after.isdecimal() else 2 ** (attempt + 1))
            except (URLError, TimeoutError, ConnectionError) as error:
                if attempt == 2:
                    reason = str(getattr(error, "reason", type(error).__name__))
                    raise RuntimeError(f"{url} 请求失败（{reason}）") from error
                time.sleep(2 ** (attempt + 1))
        raise RuntimeError("请求重试结束")


def xml_text(node):
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def pubmed_date(article):
    node = article.find("ArticleDate")
    if node is None:
        node = article.find("Journal/JournalIssue/PubDate")
    if node is None:
        return ""
    year = node.findtext("Year", "")
    if not year:
        match = re.search(r"\b\d{4}\b", node.findtext("MedlineDate", ""))
        return match.group(0) if match else ""
    month = node.findtext("Month", "")
    if not month.isdecimal():
        month = str(MONTHS.get(month[:3].lower(), ""))
    day = node.findtext("Day", "")
    if month and 1 <= int(month) <= 12:
        if day.isdecimal() and 1 <= int(day) <= 31:
            return f"{year}-{int(month):02d}-{int(day):02d}"
        return f"{year}-{int(month):02d}"
    return year


def parse_pubmed_article(node):
    article = node.find("MedlineCitation/Article")
    pmid = node.findtext("MedlineCitation/PMID", "")
    if article is None or not pmid:
        return None
    ids = {item.get("IdType"): item.text for item in node.findall("PubmedData/ArticleIdList/ArticleId")}
    doi = ids.get("doi") or next((
        item.text for item in article.findall("ELocationID") if item.get("EIdType") == "doi"
    ), "")
    abstract_parts = []
    for part in article.findall("Abstract/AbstractText"):
        label = part.get("Label")
        abstract_parts.append(f"{label}: {xml_text(part)}" if label else xml_text(part))
    return {
        "provider": "PubMed",
        "source_id": pmid,
        "pmid": pmid,
        "pmcid": (ids.get("pmc") or "").upper(),
        "doi": clean_doi(doi),
        "title": xml_text(article.find("ArticleTitle")),
        "abstract": "\n".join(abstract_parts),
        "journal": xml_text(article.find("Journal/Title")),
        "pub_date": pubmed_date(article),
        "publication_types": sorted({xml_text(item).lower() for item in article.findall(
            "PublicationTypeList/PublicationType"
        ) if xml_text(item)}),
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
    }


def parse_europe_article(item):
    source = item.get("source") or ""
    source_key = item.get("id") or ""
    if not source or not source_key:
        return None
    pmid = str(item.get("pmid") or (source_key if source == "MED" else ""))
    pmcid = str(item.get("pmcid") or (source_key if source == "PMC" else "")).upper()
    doi = clean_doi(item.get("doi"))
    source_id = f"{source}:{source_key}"
    pub_date = item.get("firstPublicationDate") or item.get("pubYear") or ""
    url = f"https://europepmc.org/article/{source}/{source_key}"
    types = (item.get("pubTypeList") or {}).get("pubType") or []
    if source == "PPR":
        types = [*types, "preprint"]
    return {
        "provider": "Europe PMC",
        "source_id": source_id,
        "europe_source": source,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi,
        "title": plain(item.get("title")),
        "abstract": plain(item.get("abstractText")),
        "journal": plain((item.get("journalInfo") or {}).get("journal", {}).get("title")
                         or item.get("journalTitle") or item.get("bookOrReportDetails", {}).get("publisher")),
        "pub_date": pub_date,
        "publication_types": sorted({item.lower() for item in types if isinstance(item, str)}),
        "url": url,
    }


class PubMed:
    name = "PubMed"
    page_limit = 450

    def __init__(self):
        api_key = os.environ.get("NCBI_API_KEY")
        email = os.environ.get("NCBI_EMAIL")
        self.params = {"db": "pubmed", "tool": "plant_ev_gutbrain_watch"}
        if email:
            self.params["email"] = email
        if api_key:
            self.params["api_key"] = api_key
        self.http = HttpClient(0.12 if api_key else 0.37)

    def search(self, query):
        params = {**self.params, "term": query, "retmode": "json", "retmax": self.page_limit}
        raw = json.loads(self.http.get(PUBMED + "/esearch.fcgi", params, "application/json", allow_post=True))
        if "esearchresult" not in raw:
            raise RuntimeError("PubMed 返回的结果缺少 esearchresult")
        result = raw["esearchresult"]
        if "count" not in result:
            raise RuntimeError("PubMed 返回的结果缺少 count")
        return int(result["count"]), result.get("idlist", [])

    def records(self, identifiers):
        for start in range(0, len(identifiers), 100):
            batch = identifiers[start:start+100]
            params = {**self.params, "id": ",".join(batch), "retmode": "xml"}
            data = self.http.get(PUBMED + "/efetch.fcgi", params, "application/xml")
            root = ET.fromstring(data)
            if root.tag != "PubmedArticleSet" or root.find("ERROR") is not None:
                raise RuntimeError("PubMed 返回的文献详情无效")
            found = []
            for node in root.findall("PubmedArticle"):
                parsed = parse_pubmed_article(node)
                if parsed:
                    found.append(parsed)
            represented = {item["pmid"] for item in found}
            represented.update(node.findtext("BookDocument/PMID", "")
                               for node in root.findall("PubmedBookArticle"))
            if set(batch) - represented:
                raise RuntimeError("PubMed 返回的文献详情缺少部分已命中的记录")
            yield from found

    def fetch(self, terms, lane, start, end):
        identifiers = set()
        for query in build_queries(self.name, lane, terms, start, end):
            count, ids = self.search(query)
            if count > self.page_limit:
                return split_fetch(self, terms, lane, start, end)
            if len(ids) != count:
                raise RuntimeError("PubMed 返回的文献 ID 数目与命中数不符")
            identifiers.update(ids)
        return list(self.records(sorted(identifiers)))


class EuropePMC:
    name = "Europe PMC"
    page_limit = 600

    def __init__(self):
        self.http = HttpClient(0.15)

    def fetch(self, terms, lane, start, end):
        query = build_query(self.name, lane, terms, start, end)
        params = {"query": query, "format": "json", "resultType": "core", "pageSize": 200}
        cursor = "*"
        consumed = 0
        records = []
        expected = None
        while expected is None or consumed < expected:
            raw = json.loads(self.http.get(EUROPE_PMC, {**params, "cursorMark": cursor}, "application/json"))
            items = raw.get("resultList", {}).get("result")
            if "hitCount" not in raw or items is None:
                raise RuntimeError("Europe PMC 返回的文献列表无效")
            if expected is None:
                expected = int(raw["hitCount"])
                if expected > self.page_limit:
                    return split_fetch(self, terms, lane, start, end)
            consumed += len(items)
            records.extend(item for record in items if (item := parse_europe_article(record)))
            if consumed >= expected:
                break
            next_cursor = raw.get("nextCursorMark")
            if not next_cursor or next_cursor == cursor or not items:
                raise RuntimeError("Europe PMC 分页在返回全部命中前结束")
            cursor = next_cursor
        return records


def split_fetch(provider, terms, lane, start, end):
    if end <= start:
        raise RuntimeError(f"{start} 单日命中数超过保护上限，请收窄检索式")
    midpoint = start + (end - start) // 2
    return (provider.fetch(terms, lane, start, midpoint)
            + provider.fetch(terms, lane, midpoint + timedelta(days=1), end))


PROVIDERS = {provider.name: provider for provider in (PubMed, EuropePMC)}

