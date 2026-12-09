"""Select newly published papers and obtain traceable public text for Paper Cards."""

from datetime import date
import os
import re
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from sources import clean_doi, normalize


PMC_RE = re.compile(r"PMC[0-9]+")
PMC_OAI_URL = "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/"
EUROPE_PMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
MAX_XML_BYTES = 4_000_000
MAX_TEXT_CHARS = 90_000
MAX_METADATA_CHARS = 6_000
CLIPPED = "\n[本节超出输入长度，后文未提供]"
CC_RE = re.compile(
    r"https?://creativecommons\.org/(?:licenses/(?:by(?:-sa|-nd)?)/[0-9.]+"
    r"|publicdomain/(?:zero|mark)/[0-9.]+)(?=/|$)", re.I
)
NC_RE = re.compile(r"https?://creativecommons\.org/licenses/by-nc(?:-sa|-nd)?/[0-9.]+(?=/|$)", re.I)
EDITORIAL_TYPE = re.compile(r"retract|correction|erratum|editorial|comment|letter|meeting abstract")
REVIEW_TYPE = re.compile(r"review|meta-analysis|bibliometric")
SUPPLEMENT_TITLE = re.compile(r"^(?:abstract supplement|conference abstracts|meeting abstracts)\b")
NEURO_TITLE = re.compile(r"\b(?:parkinson\w*|alzheimer\w*|brain|neuro\w*)\b")
FIGURE = re.compile(r"^(?:fig(?:\.|ure)?\s*)([0-9]+[a-z]?)\b", re.I)
TABLE = re.compile(r"^table\s*([0-9]+[a-z]?)\b", re.I)


def publication_date(record):
    day = record.get("pub_date")
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        return None
    try:
        return date.fromisoformat(day)
    except ValueError:
        return None


def select_candidates(records, start, end, limit=5):
    """Choose papers published within the inclusive window, with primary-topic articles first."""
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if end < start or not 1 <= limit <= 10:
        raise ValueError("无效的发表日期范围或精读数量")

    ranked = []
    for record in records:
        published = publication_date(record)
        if published is None or not start <= published <= end or not record.get("title"):
            continue
        topics = set(record.get("topics") or ())
        types = " ".join(record.get("publication_types") or ()).lower()
        if "preprint" in topics or "preprint" in types or EDITORIAL_TYPE.search(types):
            continue
        plant = "plant_ev" in topics
        disease = bool(topics & {"pd", "ad"})
        axis = "gut_brain" in topics
        gut = "gut" in topics or axis
        title = normalize(record["title"])
        if SUPPLEMENT_TITLE.search(title):
            continue
        if plant and disease and gut:
            relevance = 4
        elif plant and disease:
            relevance = 3 if NEURO_TITLE.search(title) else 2
        elif plant and gut and (axis or NEURO_TITLE.search(title)):
            relevance = 2
        elif disease and axis and "ev" in topics:
            relevance = 1
        else:
            continue
        is_original_candidate = not REVIEW_TYPE.search(types + " " + title)
        priority = (relevance, is_original_candidate, bool(record.get("abstract")), published)
        ranked.append((priority, title, record))

    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    selected, seen = [], set()
    for _, title, record in ranked:
        if title in seen:
            continue
        selected.append(record)
        seen.add(title)
        if len(selected) == limit:
            break
    return selected


def article_url(record):
    pmid = str(record.get("pmid") or "")
    if re.fullmatch(r"[0-9]+", pmid):
        return f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    pmcid = str(record.get("pmcid") or "").upper()
    if PMC_RE.fullmatch(pmcid):
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    doi = clean_doi(record.get("doi"))
    if doi:
        return "https://doi.org/" + quote(doi, safe="/")
    url = str(record.get("url") or "")
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme == "https" and parts.netloc == "europepmc.org" and re.fullmatch(
        r"/article/[A-Z]{3}/[A-Z0-9.-]+/?", parts.path
    ):
        return f"https://europepmc.org{parts.path}"
    return ""


def _fetch_xml(url):
    expected = urlsplit(url)
    request = Request(url, headers={
        "User-Agent": "PlantEV-GutBrain-Watch/2.0 (open article metadata)",
        "Accept": "application/xml",
    })
    with urlopen(request, timeout=14) as response:
        final = urlsplit(response.geturl())
        if final.scheme != "https" or final.netloc.lower() != expected.netloc:
            raise ValueError("全文下载地址未通过验证")
        raw = response.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES or b"<!ENTITY" in raw.upper():
        raise ValueError("全文 XML 超出处理限制")
    return raw


def _download_xml(pmcid):
    query = urlencode({
        "verb": "GetRecord",
        "identifier": f"oai:pubmedcentral.nih.gov:{pmcid.removeprefix('PMC')}",
        "metadataPrefix": "pmc",
    })
    try:
        return _fetch_xml(f"{PMC_OAI_URL}?{query}")
    except HTTPError as error:
        if error.code not in {429, 500, 502, 503, 504}:
            raise
    except OSError:
        pass
    return _fetch_xml(EUROPE_PMC_URL.format(pmcid=pmcid))


def _text(node):
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _license(meta):
    allow_nc = os.environ.get("PLANTEV_PAPER_ALLOW_NONCOMMERCIAL", "").strip().lower() in {"1", "true"}
    patterns = (CC_RE, NC_RE) if allow_nc else (CC_RE,)
    for item in meta.findall("./permissions/license"):
        for entry in item.iter():
            for key, value in entry.attrib.items():
                if (key == "href" or key.endswith("}href")) and any(p.match(value) for p in patterns):
                    return value
        for pattern in patterns:
            match = pattern.search(_text(item))
            if match:
                return match.group(0)
    return ""


def _table_contents(node):
    caption = _text(node.find("caption"))
    rows = [" | ".join(_text(cell) for cell in row if cell.tag in {"th", "td"})
            for row in node.findall(".//tr")]
    foot = _text(node.find("table-wrap-foot"))
    return "\n".join(part for part in (caption, *rows, foot) if part)


def _section_text(node):
    return "\n\n".join(
        value for child in node
        if child.tag in {"p", "list", "def-list", "disp-quote", "boxed-text"}
        and (value := _text(child))
    )


def _article_sections(article):
    blocks = []

    def add(locator, text):
        if text:
            blocks.append({"locator": locator.replace("[", "(").replace("]", ")"), "text": text})

    meta = article.find("front/article-meta")
    for abstract in meta.findall("abstract"):
        if abstract.get("abstract-type", "") not in {"teaser", "graphical"}:
            add("Abstract", _text(abstract))

    def visit(node, chain):
        add(" / ".join(chain), _section_text(node))
        for index, child in enumerate(node.findall("sec"), 1):
            title = _text(child.find("title")) or child.get("id") or str(index)
            visit(child, (*chain, title))

    body = article.find("body")
    visit(body, ("Full text",))
    for index, node in enumerate(body.findall(".//fig"), 1):
        label = _text(node.find("label"))
        match = FIGURE.match(label)
        fallback = f"Figure XML element {index}"
        if node.get("id"):
            fallback = f"Figure XML id {node.get('id')}"
        locator = f"Figure {match.group(1)}" if match else label or fallback
        add(locator, _text(node.find("caption")) or "图版未提供，JATS 无可读取图注。")
    for index, node in enumerate(body.findall(".//table-wrap"), 1):
        label = _text(node.find("label"))
        match = TABLE.match(label)
        fallback = f"Table XML element {index}"
        if node.get("id"):
            fallback = f"Table XML id {node.get('id')}"
        locator = f"Table {match.group(1)}" if match else label or fallback
        add(locator, _table_contents(node) or "表格内容未包含于可读取的 JATS 中。")
    for index, node in enumerate(body.findall(".//disp-formula"), 1):
        identifier = _text(node.find("label")) or node.get("id") or str(index)
        add(f"Equation {identifier}", _text(node))
    return blocks


def _limit_blocks(blocks):
    if sum(len(block["text"]) for block in blocks) <= MAX_TEXT_CHARS:
        return blocks, False
    length = max(1, MAX_TEXT_CHARS // len(blocks) - len(CLIPPED))
    shortened = []
    for block in blocks:
        value = block["text"]
        if len(value) > length:
            value = value[:length].rstrip() + CLIPPED
        shortened.append({"locator": block["locator"], "text": value})
    return shortened, True


def _metadata_text(record):
    labels = ("title", "journal", "pub_date", "pmid", "pmcid", "doi")
    return "\n".join(f"{key} = {record[key]}" for key in labels if record.get(key))


def _xml_source(raw, pmcid, url, record):
    root = ET.fromstring(raw)
    source_name = "Europe PMC"
    if root.tag.endswith("}OAI-PMH"):
        source_name = "PubMed Central"
        article = root.find(".//{*}metadata/{*}article")
    elif root.tag.rsplit("}", 1)[-1] == "article":
        article = root
    else:
        article = root.find("{*}article")
    if article is None:
        raise ValueError("未找到 JATS 正文")
    for node in article.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    if article.find("body") is None:
        raise ValueError("未找到 JATS 正文")
    meta = article.find("front/article-meta")
    if meta is None:
        raise ValueError("JATS 缺少文章元数据")
    ids = {f"PMC{item.removeprefix('PMC')}" for node in meta.findall("article-id")
           if node.get("pub-id-type") in {"pmc", "pmcid"} and (item := _text(node).upper())}
    if pmcid not in ids:
        raise ValueError("无法确认 JATS 正文对应选中文献")
    license_url = _license(meta)
    if not license_url:
        raise ValueError("未确认可用于此工作流的开放许可")
    sections = _article_sections(article)
    if not any(item["locator"].startswith("Full text") for item in sections):
        raise ValueError("JATS 正文未提供可读取的段落")
    contributors = meta.findall("./contrib-group/contrib[@contrib-type='author']")
    authors = []
    for entry in contributors:
        name = " ".join(filter(None, (_text(entry.find("name/given-names")), _text(entry.find("name/surname")))))
        if not name:
            name = _text(entry.find("collab"))
        if name:
            authors.append(name)
    metadata = _metadata_text(record)
    if authors:
        metadata += "\nauthors = " + ", ".join(authors)
    sections.insert(0, {"locator": "Metadata", "text": metadata[:MAX_METADATA_CHARS]})
    sections, clipped = _limit_blocks(sections)
    limitations = []
    if article.find(".//fig") is not None:
        limitations.append("按正文和图注分析，未读取图像")
    if article.find(".//supplementary-material") is not None or article.find(".//app-group") is not None:
        limitations.append("未读取补充附件或附录")
    if clipped:
        limitations.append("部分段落受输入长度限制")
    scope = f"{source_name} 开放获取 JATS 正文、可用图注与表格"
    if clipped:
        scope += "（长段落截取）"
    return {
        "mode": "structure-grounded",
        "scope": scope,
        "coverage": "Partial paper" if limitations else "Full paper",
        "url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/",
        "article_url": url,
        "license": license_url,
        "limitations": "、".join(limitations),
        "sections": sections,
    }


def get_source(record):
    """Return JATS structural locators or reliable abstract and metadata locators."""
    url = article_url(record)
    pmcid = str(record.get("pmcid") or "").upper()
    reason = "书目未提供 PMCID"
    if PMC_RE.fullmatch(pmcid):
        try:
            return _xml_source(_download_xml(pmcid), pmcid, url, record)
        except HTTPError as error:
            reason = f"开放全文服务返回 HTTP {error.code}"
        except (OSError, ValueError, ET.ParseError) as error:
            reason = str(error) if isinstance(error, ValueError) else "开放全文下载或解析未完成"

    blocks = [{"locator": "Metadata", "text": _metadata_text(record)[:MAX_METADATA_CHARS]}]
    abstract = (record.get("abstract") or "").strip()
    if abstract:
        blocks.append({"locator": "Abstract", "text": abstract[:MAX_TEXT_CHARS]})
    return {
        "mode": "source-limited",
        "scope": "数据库摘要及书目信息" if abstract else "仅书目信息",
        "coverage": "Abstract only" if abstract else "Metadata only",
        "url": url,
        "article_url": url,
        "limitations": reason,
        "sections": blocks,
    }
