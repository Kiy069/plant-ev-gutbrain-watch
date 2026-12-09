"""Render source-grounded, Chinese-language reports for the literature watch."""

from __future__ import annotations

import calendar
from collections import Counter
from datetime import date, datetime, timedelta
import html
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit


TIER_LABELS = {
    "direct": "直接候选",
    "bridge": "机制桥接",
    "context": "背景进展",
}
TIER_DESCRIPTIONS = {
    "direct": "优先核对是否同时涉及植物囊泡、所关注疾病及其肠脑轴机制。",
    "bridge": "可用于梳理疾病、囊泡和肠道机制之间有待验证的联系。",
    "context": "用于跟踪相关疾病的肠脑轴研究背景。",
}
TOPIC_LABELS = {
    "pd": "帕金森病",
    "ad": "阿尔茨海默病",
    "plant_ev": "植物来源细胞外囊泡",
    "gut_brain": "肠脑轴",
    "gut": "肠道相关",
    "preprint": "预印本",
}
QUERY_LABELS = {
    "direct": "直接候选",
    "bridge": "机制桥接",
    "context": "背景进展",
    "plant_ev": "植物囊泡与肠道",
    "pd": "帕金森病",
    "ad": "阿尔茨海默病",
}

TIER_ORDER = {key: index for index, key in enumerate(TIER_LABELS)}
DATE_LABELS = {
    "recent": "近期发表",
    "older": "较早发表",
    "uncertain": "发表时间待核",
}
DATE_ORDER = {key: index for index, key in enumerate(("recent", "uncertain", "older"))}
EXCERPT_MAX_CHARS = 420
SECTION_HEADING = re.compile(
    r"\b(BACKGROUND|INTRODUCTION|AIMS?|OBJECTIVES?|PURPOSE|DESIGN|SETTINGS?|"
    r"METHODS?|MATERIALS AND METHODS|MAIN OUTCOME MEASURES?|RESULTS?|"
    r"FINDINGS?|INTERPRETATION|CONCLUSIONS?|DISCUSSION|FUNDING|"
    r"TRIAL REGISTRATION|REGISTRATION|KEYWORDS)\s*[:：]",
    re.IGNORECASE,
)
RESULT_SECTIONS = {"RESULT", "RESULTS", "FINDING", "FINDINGS"}
RESULT_WORDING = re.compile(
    r"\b(we (?:found|observed|showed)|(?:our )?(?:results|findings) "
    r"(?:showed?|indicat(?:e|ed)|suggest(?:ed)?|demonstrat(?:e|ed))|"
    r"compared with|compared to|(?:significantly|independently) "
    r"(?:increased|reduced|decreased|improved|associated))\b",
    re.IGNORECASE,
)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


def _plain(value: object) -> str:
    return " ".join(str(value or "").split())


def _markdown(value: object) -> str:
    text = html.escape(_plain(value), quote=False)
    return re.sub(r"([\\\x60*_\[\]|])", r"\\\1", text)


def _date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _publication_bounds(value: object) -> tuple[date, date] | None:
    exact = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", _plain(value))
    if not exact:
        return None

    year, month, day = (int(part) if part else None for part in exact.groups())
    try:
        if day is not None:
            published = date(year, month, day)
            return published, published
        if month is not None:
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, 1), date(year, month, last_day)
        return date(year, 1, 1), date(year, 12, 31)
    except ValueError:
        return None


def _date_group(bounds: tuple[date, date] | None, cutoff: date, end: date) -> str:
    if bounds is None:
        return "uncertain"
    start, latest = bounds
    if latest < cutoff:
        return "older"
    if start >= cutoff and latest <= end:
        return "recent"
    return "uncertain"


def _article_types(record: dict) -> list[str]:
    codes = {_plain(value).casefold() for value in record.get("publication_types") or []}
    topics = set(record.get("topics") or [])
    recognized = []
    if "preprint" in topics or any("preprint" in value for value in codes):
        recognized.append("预印本")
    if "meta-analysis" in codes:
        recognized.append("荟萃分析")
    if "systematic review" in codes:
        recognized.append("系统综述")
    elif any("review" in value for value in codes):
        recognized.append("综述")
    if "randomized controlled trial" in codes:
        recognized.append("随机对照试验")
    elif any(
        value.startswith("clinical trial") and value != "clinical trial protocol"
        for value in codes
    ):
        recognized.append("临床试验")
    elif "observational study" in codes:
        recognized.append("观察研究")
    if any("protocol" in value for value in codes):
        recognized.append("研究方案")
    if _plain(record.get("title")).casefold().startswith("abstract supplement") or "meeting abstract" in codes:
        recognized.append("会议摘要或增刊")
    if any("retract" in value or "expression of concern" in value for value in codes):
        recognized.append("撤稿相关记录或期刊关注声明")
    if any(
        any(term in value for term in ("editorial", "comment", "letter"))
        for value in codes
    ):
        recognized.append("评论或通信")
    return recognized


def _article_url(record: dict) -> str | None:
    url = _plain(record.get("url"))
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and not re.search(r"[\s<>]", url)
        ):
            return url
    except ValueError:
        pass
    pmid = _plain(record.get("pmid"))
    if pmid.isdigit():
        return f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    pmcid = _plain(record.get("pmcid"))
    if re.fullmatch(r"PMC\d+", pmcid, re.IGNORECASE):
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid.upper()}/"
    doi = _plain(record.get("doi"))
    if re.fullmatch(r"10\.\d{4,9}/[^\s<>]+", doi):
        return f"https://doi.org/{doi}"
    return None


def _link(label: str, url: str | None) -> str:
    label = _markdown(label)
    return f"[{label}](<{url}>)" if url else label


def _excerpt(abstract: object) -> tuple[str, str]:
    text = _plain(abstract)
    if not text:
        return "", ""
    sections = list(SECTION_HEADING.finditer(text))
    candidates = []
    for index, section in enumerate(sections):
        if section.group(1).upper() not in RESULT_SECTIONS:
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        result_text = text[section.end():end].strip()
        if result_text:
            candidates.append(result_text)
    if candidates:
        label = "摘要结果段原文节录"
        excerpt = next((part for part in candidates if len(part) >= 25), candidates[0])
    else:
        sentences = SENTENCE_END.split(text)
        result_sentence = next(
            (sentence for sentence in sentences if RESULT_WORDING.search(sentence)), ""
        )
        if result_sentence:
            label, excerpt = "摘要中带有结果措辞的原文节录", result_sentence
        else:
            label, excerpt = "摘要原文节录", text
    if len(excerpt) > EXCERPT_MAX_CHARS:
        head = excerpt[:EXCERPT_MAX_CHARS]
        full_stop = SENTENCE_END.search(head)
        if full_stop and full_stop.start() >= 65:
            excerpt = head[:full_stop.start()]
        else:
            last_space = head.rfind(" ")
            excerpt = head[:last_space] if last_space > 0 else head
        excerpt = f"{excerpt} […]"
    return label, excerpt


def _intro(
    rows: list[dict],
    *,
    counts: Counter,
    dates: Counter,
    start: date,
    end: date,
    cutoff: date,
    generated_at: datetime | str,
    period_label: str,
    new_publication_days: int,
    by_publication: bool,
) -> list[str]:
    generated = generated_at.isoformat(timespec="seconds") if isinstance(
        generated_at, datetime
    ) else generated_at
    topic_counts = Counter(
        topic for row in rows for topic in row["topics"] if topic in {"pd", "ad"}
    )
    type_counts = Counter(kind for row in rows for kind in row["types"])
    review_types = {"综述", "系统综述", "荟萃分析"}
    review_count = sum(bool(review_types.intersection(row["types"])) for row in rows)
    window_label = "发表日期窗口" if by_publication else "首次入库时段"
    summary = [
        "# 植物来源细胞外囊泡、帕金森病与阿尔茨海默病文献进展",
        "",
        f"**{_markdown(period_label)}** ｜ {window_label} {start:%Y-%m-%d} 至 {end:%Y-%m-%d}",
        f"生成时间 {_markdown(generated)}",
        "",
        f"本期去重后共 **{len(rows)} 篇**，其中帕金森病 **{topic_counts['pd']} 篇**、"
        f"阿尔茨海默病 **{topic_counts['ad']} 篇**。同篇论文可以命中两个疾病标签。",
    ]
    if not by_publication:
        summary.append(
            f"近 {new_publication_days} 天发表 **{dates['recent']} 篇**（{cutoff:%Y-%m-%d}"
            f" 起），较早发表 **{dates['older']} 篇**，发表时间待核 **{dates['uncertain']} 篇**。"
        )
    summary += [
        f"来源标记为预印本 **{type_counts['预印本']} 篇**，"
        f"标记为综述或荟萃分析 **{review_count} 篇**。",
        "",
    ]
    if by_publication:
        summary += ["| 相关性层级 | 发表篇数 |", "| --- | ---: |"]
        summary.extend(f"| {title} | {counts[tier]} |" for tier, title in TIER_LABELS.items())
        date_note = "发表日期取自来源元数据，仅统计可核对到具体日期的记录。"
    else:
        summary += ["| 相关性层级 | 本期 | 近期发表 | 较早发表 | 发表时间待核 |",
                    "| --- | ---: | ---: | ---: | ---: |"]
        for tier, title in TIER_LABELS.items():
            dates_in_tier = Counter(row["date_group"] for row in rows if row["tier"] == tier)
            summary.append(
                f"| {title} | {counts[tier]} | {dates_in_tier['recent']} | "
                f"{dates_in_tier['older']} | {dates_in_tier['uncertain']} |"
            )
        date_note = ("日期按来源元数据判断。较早发表的记录可能在本期入库或首次被工具收录。"
                     "日期精度不足、日期缺失或日期落在统计窗口边界的记录标为待核。")
    summary += [
        "",
        date_note,
        "相关性分层来自关键词匹配。研究类型沿用数据库标签。"
        "核对全文中的囊泡来源、疾病模型及肠脑轴机制证据后，再判断研究对课题的支持程度。",
    ]
    return summary


def _result_highlights(rows: list[dict]) -> list[str]:
    lines = ["", "## 近期发表的摘要结果线索", ""]
    for disease in ("pd", "ad"):
        lines += [f"### {TOPIC_LABELS[disease]}", ""]
        selected = [
            row for row in rows
            if disease in row["topics"]
            and row["tier"] in {"direct", "bridge"}
            and row["date_group"] == "recent"
            and row["excerpt_label"] in {"摘要结果段原文节录", "摘要中带有结果措辞的原文节录"}
            and "会议摘要或增刊" not in row["types"]
        ][:2]
        if not selected:
            lines += ["本期无符合条件的摘要结果线索。", ""]
            continue
        for row in selected:
            roles = "、".join([TIER_LABELS[row["tier"]], *row["types"]])
            lines += [
                f"- {roles} ｜ {row['excerpt_label']} ｜ {_link(row['title'], row['url'])}",
                f"  > {_markdown(row['excerpt'])}",
                "",
            ]
    return lines


def render_report(
    records: list[dict],
    *,
    data_start: date | str,
    data_end: date | str,
    generated_at: datetime | str,
    source_statuses: list[dict],
    period_label: str,
    new_publication_days: int = 90,
    max_items_per_tier: int = 20,
    by_publication: bool = False,
) -> str:
    """Build a Markdown report from records already deduplicated by the caller."""
    start, end = _date(data_start), _date(data_end)
    if start > end or new_publication_days < 1 or max_items_per_tier < 1:
        raise ValueError("Invalid report window or item limit")
    cutoff = end - timedelta(days=new_publication_days - 1)
    rows = []
    for record in records:
        bounds = _publication_bounds(record.get("pub_date"))
        excerpt_label, excerpt = _excerpt(record.get("abstract"))
        rows.append(
            {
                "date_group": _date_group(bounds, cutoff, end),
                "date_sort": bounds[1].toordinal() if bounds else 0,
                "excerpt": excerpt,
                "excerpt_label": excerpt_label,
                "record": record,
                "tier": record.get("tier") or "context",
                "title": _plain(record.get("title")) or "题名缺失",
                "topics": set(record.get("topics") or []),
                "types": _article_types(record),
                "url": _article_url(record),
            }
        )
    rows.sort(
        key=lambda row: (
            TIER_ORDER[row["tier"]],
            DATE_ORDER[row["date_group"]],
            not ("plant_ev" in row["topics"] and {"pd", "ad"}.intersection(row["topics"])),
            -row["date_sort"],
            row["title"].casefold(),
        )
    )
    counts = Counter(row["tier"] for row in rows)
    dates = Counter(row["date_group"] for row in rows)
    lines = _intro(
        rows, counts=counts, dates=dates, start=start, end=end, cutoff=cutoff,
        generated_at=generated_at, period_label=period_label,
        new_publication_days=new_publication_days, by_publication=by_publication,
    )
    lines.extend(
        [
            "",
            "## 检索覆盖与状态",
            "",
            "| 数据源 | 检索分组 | 最近执行的查找范围 | 返回条数 | 状态 |",
            "| --- | --- | --- | ---: | --- |",
        ]
    )
    for status in source_statuses:
        source = _markdown(status.get("source") or "未注明")
        lane = _plain(status.get("query")) or "未注明"
        lane = _markdown(QUERY_LABELS.get(lane, lane))
        count = status.get("count")
        shown = "—" if count is None else str(count)
        error = _markdown(status.get("error"))
        note = f"失败（{error}）" if error else "成功"
        interval = "—"
        if status.get("search_from") and status.get("run_date"):
            interval = f"{_markdown(status['search_from'])} 至 {_markdown(status['run_date'])}"
        lines.append(f"| {source} | {lane} | {interval} | {shown} | {note} |")
    if not source_statuses:
        lines.append("| — | — | — | — | 无运行记录 |")
    elif any(status.get("error") for status in source_statuses):
        lines += ["", "本期存在检索缺口。请结合上方失败分组解读篇数。"]
    lines += ["", "来源返回条数包含跨库或分组的重复记录。"]
    lines.extend(_result_highlights(rows))

    for tier, title in TIER_LABELS.items():
        lines += ["", f"## {title}（{counts[tier]} 篇）", "", TIER_DESCRIPTIONS[tier], ""]
        if not counts[tier]:
            lines.append("本期无此层级记录。")
            continue
        tier_rows = [row for row in rows if row["tier"] == tier]
        if len(tier_rows) > max_items_per_tier:
            lines += [
                f"以下展示 {max_items_per_tier} 篇。"
                f"本层其余 {len(tier_rows) - max_items_per_tier} 篇可在结构化归档中查看。",
                "",
            ]
        for row in tier_rows[:max_items_per_tier]:
            rec = row["record"]
            labels = [
                DATE_LABELS[row["date_group"]],
                *row["types"],
                *[TOPIC_LABELS[k] for k in TOPIC_LABELS if k in row["topics"] and k != "preprint"],
            ]
            identifiers = [
                f"{label} {_markdown(rec[key])}"
                for key, label in (("pmid", "PMID"), ("doi", "DOI"))
                if rec.get(key)
            ]
            details = [
                _markdown(rec.get("journal") or "载体未注明"),
                f"发表 {_markdown(rec.get('pub_date') or '待核')}",
                f"首次入库 {_markdown(rec.get('first_seen') or '待核')}",
            ]
            if rec.get("providers"):
                details.append(f"来源 {_markdown('、'.join(rec['providers']))}")
            lines += [
                f"### {_markdown(row['title'])}",
                "",
                " · ".join(labels),
                "",
                " ｜ ".join(details),
                "",
            ]
            if row["excerpt"]:
                lines += [
                    f"**{row['excerpt_label']}**",
                    "",
                    f"> {_markdown(row['excerpt'])}",
                    "",
                ]
            else:
                lines += ["摘要未获取。此条的线索来自题名与数据库元数据。", ""]
            if row["url"]:
                identifiers.append(_link("查看来源", row["url"]))
            if identifiers:
                lines += [" ｜ ".join(identifiers), ""]

    return "\n".join(lines).rstrip() + "\n"


def write_report(path: str | Path, text: str) -> None:
    """Replace a report only after UTF-8 writing has completed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=target.parent,
            prefix=f".{target.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
