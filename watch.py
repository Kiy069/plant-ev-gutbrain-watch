"""Collect and report recent plant EV and gut-brain-axis literature."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

from paper_sources import publication_date
from reporting import render_report, write_report
from sources import LANES, PROVIDERS, TERM_GROUPS, build_queries, detect_terms, normalize


ROOT = Path(__file__).resolve().parent
CST = timezone(timedelta(hours=8), "UTC+08:00")
SEARCH_VERSION = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    first_seen TEXT NOT NULL,
    metadata TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_discovery_date ON papers(first_seen);
CREATE TABLE IF NOT EXISTS aliases (
    ident TEXT PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id)
);
CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY,
    run_date TEXT NOT NULL,
    source TEXT NOT NULL,
    lane TEXT NOT NULL,
    signature TEXT NOT NULL,
    search_from TEXT NOT NULL,
    count INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS search_run_date ON searches(run_date);
CREATE INDEX IF NOT EXISTS search_checkpoint ON searches(source, lane, signature, run_date);
CREATE TABLE IF NOT EXISTS weekly_reports (
    week_end TEXT PRIMARY KEY
);
"""


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError("配置顶层必须是对象")
    config.setdefault("publication_window_days", 30)
    for key in ("initial_days", "overlap_days", "max_items_per_tier", "publication_window_days"):
        if type(config.get(key)) is not int or not 1 <= config[key] <= 730:
            raise ValueError(f"{key} 必须是 1 至 730 的整数")
    providers = config.get("providers")
    if not isinstance(providers, list) or not providers or any(
        not isinstance(name, str) or name not in PROVIDERS for name in providers
    ) or len(set(providers)) != len(providers):
        raise ValueError("providers 应包括 PubMed 或 Europe PMC，且名称不得重复")
    terms = config.get("terms")
    if not isinstance(terms, dict) or set(terms) != set(TERM_GROUPS):
        raise ValueError("terms 必须包含随附配置中的全部检索词组")
    for group, phrases in terms.items():
        if not isinstance(phrases, list) or not phrases or any(
            not isinstance(phrase, str) or not normalize(phrase) or re.search(r'["\\:\[\]{}()]', phrase)
            for phrase in phrases
        ):
            raise ValueError(f"{group} 必须包含有效检索短语，禁止查询语法字符")
        terms[group] = list(dict.fromkeys(normalize(phrase) for phrase in phrases))
    return config


def connect(data):
    data.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data / "literature.sqlite3", timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


def identifiers(record):
    keys = [f"{record['provider']}:{record['source_id']}"]
    keys.extend(f"{name}:{record[name]}" for name in ("pmid", "pmcid", "doi") if record.get(name))
    return keys


def update_metadata(current, new):
    combined = dict(current)
    for field in ("title", "doi", "pmid", "pmcid", "journal", "url", "europe_source"):
        if not combined.get(field) and new.get(field):
            combined[field] = new[field]
    if len(new["abstract"]) > len(combined.get("abstract", "")):
        combined["abstract"] = new["abstract"]
    else:
        combined.setdefault("abstract", "")
    dates = [item for item in (current.get("pub_date"), new.get("pub_date")) if item]
    combined["pub_date"] = min(dates, default="")
    if len(dates) == 2 and dates[0].startswith(dates[1]):
        combined["pub_date"] = dates[0]
    elif len(dates) == 2 and dates[1].startswith(dates[0]):
        combined["pub_date"] = dates[1]
    for field in ("publication_types", "providers"):
        combined[field] = sorted(set(current.get(field, [])) | set(new.get(field, [])))
    if combined.get("pmid"):
        combined["url"] = f"https://pubmed.ncbi.nlm.nih.gov/{combined['pmid']}/"
    return combined


def merge_paper(db, incoming, first_seen, terms):
    keys = identifiers(incoming)
    placeholders = ",".join("?" for _ in keys)
    previous = db.execute(
        f"""SELECT DISTINCT p.id, p.first_seen, p.metadata
        FROM papers p JOIN aliases a ON a.paper_id = p.id
        WHERE a.ident IN ({placeholders}) ORDER BY p.id""", keys
    ).fetchall()
    incoming = {**incoming, "providers": [incoming["provider"]]}
    merged = {}
    if previous:
        first_seen = min(first_seen, *(item["first_seen"] for item in previous))
        for row in previous:
            merged = update_metadata(merged, json.loads(row["metadata"]))
    merged = update_metadata(merged, incoming)
    tier, topics = detect_terms(merged, terms)
    merged.update(tier=tier, topics=topics)
    if not tier and not previous:
        return
    serial = json.dumps(merged, ensure_ascii=False)
    if previous:
        keep = previous[0]["id"]
        db.execute("UPDATE papers SET first_seen = ?, metadata = ? WHERE id = ?", (first_seen, serial, keep))
        for old in previous[1:]:
            db.execute("UPDATE aliases SET paper_id = ? WHERE paper_id = ?", (keep, old["id"]))
            db.execute("DELETE FROM papers WHERE id = ?", (old["id"],))
    else:
        keep = db.execute("INSERT INTO papers(first_seen, metadata) VALUES (?, ?)",
                          (first_seen, serial)).lastrowid
    db.executemany("INSERT OR IGNORE INTO aliases(ident, paper_id) VALUES (?, ?)",
                   ((value, keep) for value in keys))


def signature(config):
    text = json.dumps([SEARCH_VERSION, config["terms"]], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def publication_window_start(config, end):
    return end - timedelta(days=config.get("publication_window_days", 30) - 1)


def search_windows(db, config, today):
    plans = {}
    signature_value = signature(config)
    window_start = publication_window_start(config, today)
    for provider in config["providers"]:
        plans[provider] = []
        for lane in LANES:
            hit = db.execute(
                """SELECT MAX(run_date) FROM searches
                WHERE source = ? AND lane = ? AND signature = ? AND error IS NULL""",
                (provider, lane, signature_value),
            ).fetchone()[0]
            if hit:
                checkpoint = date.fromisoformat(hit)
                start = min(today, checkpoint) - timedelta(days=config["overlap_days"] - 1)
            else:
                start = today - timedelta(days=config["initial_days"] - 1)
            plans[provider].append((lane, min(window_start, start)))
    return plans


def collect(provider_name, plans, terms, today):
    provider = PROVIDERS[provider_name]()
    outcomes = []
    for lane, start in plans:
        try:
            records = provider.fetch(terms, lane, start, today)
            outcomes.append((provider_name, lane, start, records, None))
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError) as error:
            outcomes.append((provider_name, lane, start, [], f"{type(error).__name__}: {error}"))
    return outcomes


def register_results(db, outcomes, config, today):
    stamp = today.isoformat()
    sig = signature(config)
    for source, lane, start, records, error in outcomes:
        raw_count = None if error else len(records)
        db.execute(
            """INSERT INTO searches(run_date, source, lane, signature, search_from, count, error)
            VALUES (?, ?, ?, ?, ?, ?, ?)""", (stamp, source, lane, sig, start.isoformat(), raw_count, error)
        )
        if error:
            print(f"{source} | {LANES[lane]} | {error}", file=sys.stderr)
        else:
            print(f"{source} | {LANES[lane]} | {raw_count} 条来源记录")
        for record in records:
            if record["title"]:
                merge_paper(db, record, stamp, config["terms"])


def paper_rows(db, start, end):
    rows = db.execute(
        "SELECT id, first_seen, metadata FROM papers WHERE first_seen BETWEEN ? AND ? ORDER BY id",
        (start.isoformat(), end.isoformat()),
    )
    output = []
    for item in rows:
        record = json.loads(item["metadata"])
        if record["tier"]:
            output.append({**record, "id": item["id"], "first_seen": item["first_seen"]})
    return output


def publication_records(db, start, end, observed_at):
    """Return papers with an exact publication day in the inclusive window."""
    rows = db.execute(
        """SELECT id, first_seen, metadata FROM papers
           WHERE first_seen <= ? AND json_extract(metadata, '$.pub_date') BETWEEN ? AND ?
           ORDER BY id""",
        (observed_at.isoformat(), start.isoformat(), end.isoformat()),
    )
    for row in rows:
        record = json.loads(row["metadata"])
        if record.get("tier") and publication_date(record) is not None:
            yield {**record, "id": row["id"], "first_seen": row["first_seen"]}


def search_statuses(db, start, end, config):
    rows = db.execute(
        """SELECT source, lane, count, error, search_from, run_date FROM searches
        WHERE run_date BETWEEN ? AND ? AND signature = ? ORDER BY run_date DESC, id DESC""",
        (start.isoformat(), end.isoformat(), signature(config)),
    )
    latest = {}
    for row in rows:
        latest.setdefault((row["source"], row["lane"]), row)
    statuses = []
    for source in config["providers"]:
        for lane, label in LANES.items():
            row = latest.get((source, lane))
            status = (
                {"count": None, "error": "本报告时段内未记录此配置的检索。"}
                if row is None else dict(row)
            )
            statuses.append({**status, "source": source, "query": label})
    return statuses


def briefing_input(db, config, start, end):
    records = paper_rows(db, start, end)

    def priority(item):
        topics = item["topics"]
        return ("plant_ev" in topics, "gut_brain" in topics, bool(item["abstract"]), item["pub_date"])

    picks = {}
    limits = {"direct": 30, "bridge": 20, "context": 8}
    for tier, limit in limits.items():
        relevant = [item for item in records if item["tier"] == tier]
        picks[tier] = {
            "total": len(relevant),
            "shown": sorted(relevant, key=priority, reverse=True)[:limit],
        }
    return {
        "first_seen_from": start.isoformat(),
        "first_seen_to": end.isoformat(),
        "searches": search_statuses(db, start, end, config),
        "papers": picks,
    }


def publish_report(db, config, path, start, end, now, label, *, by_publication=False):
    if by_publication:
        records = list(publication_records(db, start, end, now.date()))
    else:
        records = paper_rows(db, start, end)
    statuses = search_statuses(db, start, end, config)
    write_report(path, render_report(
        records, data_start=start, data_end=end, generated_at=now, source_statuses=statuses,
        period_label=label, by_publication=by_publication,
        new_publication_days=(end - start).days + 1 if by_publication else config["initial_days"],
        max_items_per_tier=config["max_items_per_tier"],
    ))
    return len(records)


def publish_publication_report(db, config, path, start, end, now, label):
    return publish_report(db, config, path, start, end, now, label, by_publication=True)


def publish_reports(db, config, data, now):
    today = now.date()
    folder = data / "reports"
    update_count = publish_publication_report(db, config, folder / "latest.md",
                                             publication_window_start(config, today),
                                             today, now, "近期发表文献监测")
    first_run = db.execute("SELECT MIN(run_date) FROM searches").fetchone()[0]
    if not first_run:
        return update_count
    first_day = date.fromisoformat(first_run)
    first_sunday = first_day + timedelta(days=6 - first_day.weekday())
    last_sunday = today - timedelta(days=today.weekday() + 1)
    for week_index in range((last_sunday - first_sunday).days // 7 + 1):
        end = first_sunday + timedelta(weeks=week_index)
        start = end - timedelta(days=6)
        path = folder / "weekly" / f"{end.isoformat()}.md"
        existing = db.execute("SELECT 1 FROM weekly_reports WHERE week_end = ?", (end.isoformat(),)).fetchone()
        if existing and path.is_file():
            continue
        publish_report(db, config, path, start, end, now, "每周文献监测")
        db.execute("INSERT OR IGNORE INTO weekly_reports(week_end) VALUES (?)", (end.isoformat(),))
    return update_count


def run(db, config, data, now):
    today = now.date()
    plans = search_windows(db, config, today)
    with ThreadPoolExecutor(max_workers=len(plans)) as pool:
        batches = pool.map(lambda name: collect(name, plans[name], config["terms"], today), plans)
        outcomes = [result for batch in batches for result in batch]
    with db:
        db.execute("BEGIN IMMEDIATE")
        register_results(db, outcomes, config, today)
        report_count = publish_reports(db, config, data, now)
    print(f"发表日期窗口内有 {report_count} 条去重记录：{data / 'reports' / 'latest.md'}")
    if all(item[-1] for item in outcomes):
        return 3
    return 2 if any(item[-1] for item in outcomes) else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "watch-config.json")
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="查询、去重入库并更新报告")
    sub.add_parser("queries", help="打印下一轮检索所用检索式")
    sub.add_parser("report", help="用现有档案重建近期发表报告并补齐周存档")
    sub.add_parser("status", help="打印最近一周检索状态和档案计数")
    sub.add_parser("friday-report", help="生成截至最近一个周五的近期发表文献邮件汇总并输出路径")
    briefing = sub.add_parser("brief-input", help="导出上一个完整周的优先文献和完整摘要供撰写周报")
    briefing.add_argument("--rolling", action="store_true", help="改用截至今日的最近 7 天")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        now = datetime.now(CST)
        today = now.date()
        with closing(connect(args.data)) as db:
            if args.command == "run":
                return run(db, config, args.data, now)
            if args.command == "report":
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    publish_reports(db, config, args.data, now)
            elif args.command == "friday-report":
                end = today - timedelta(days=(today.weekday() - 4) % 7)
                path = args.data / "reports" / "friday" / f"{end.isoformat()}.md"
                publish_publication_report(db, config, path, publication_window_start(config, end),
                                           end, now, "周五文献汇总")
                print(path.resolve())
            elif args.command == "status":
                total = db.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
                start = today - timedelta(days=6)
                status = search_statuses(db, start, today, config)
                print(json.dumps({"archive_records": total, "sources": status}, ensure_ascii=False, indent=2))
            elif args.command == "brief-input":
                end = today if args.rolling else today - timedelta(days=today.weekday() + 1)
                payload = briefing_input(db, config, end - timedelta(days=6), end)
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif args.command == "queries":
                for provider, lanes in search_windows(db, config, today).items():
                    for lane, start in lanes:
                        print(f"{provider} | {LANES[lane]}")
                        for query in build_queries(provider, lane, config["terms"], start, today):
                            print(query)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

