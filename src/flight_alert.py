"""Flight price alert: query SerpAPI Google Flights, store history, alert on unusual drops.

Run:  SERPAPI_KEY=... python src/flight_alert.py [--config config.yaml] [--dry-run]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import smtplib
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
HISTORY_DIR = DATA_DIR / "history"
ALERT_STATE = DATA_DIR / "alerts_sent.json"
LAST_RUN = DATA_DIR / "last_run.txt"
SERPAPI_URL = "https://serpapi.com/search"

STOPS_PARAM = {0: 1, 1: 2, 2: 3}  # our max_stops -> SerpAPI "stops" filter
CLASS_PARAM = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}
CSV_FIELDS = [
    "run_at", "search", "origin", "destination", "depart_date", "return_date",
    "price", "currency", "airlines", "flight_numbers", "stops", "layovers", "duration_min", "adults",
]

DEFAULT_SETTINGS = {
    "currency": "TWD",
    "gl": "tw",
    "hl": "zh-TW",
    "min_samples": 30,
    "history_window": 60,
    "z_threshold": 1.5,
    "alert_cooldown_hours": 24,
    "github_mention": "",
    "deep_search": True,
}


# ---------------------------------------------------------------- config

def load_config(path: Path) -> tuple[dict, list[dict]]:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    settings = {**DEFAULT_SETTINGS, **(cfg.get("settings") or {})}
    searches = [s for s in (cfg.get("searches") or []) if s.get("enabled", True)]
    return settings, searches


def _as_list(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip().upper() for v in value if str(v).strip()]


def depart_dates(search: dict, today: date) -> list[date]:
    spec = search.get("depart_dates") or {}
    if isinstance(spec, list):
        days = [date.fromisoformat(str(d)) for d in spec]
    else:
        start = date.fromisoformat(str(spec["start"]))
        end = date.fromisoformat(str(spec.get("end") or spec["start"]))
        days = [start + timedelta(n) for n in range((end - start).days + 1)]
    return [d for d in days if d >= today]


# ---------------------------------------------------------------- SerpAPI

def build_params(search: dict, settings: dict, depart: date) -> dict:
    params = {
        "engine": "google_flights",
        "departure_id": ",".join(_as_list(search["origin"])),
        "arrival_id": ",".join(_as_list(search["destination"])),
        "outbound_date": depart.isoformat(),
        "currency": settings["currency"],
        "gl": settings["gl"],
        "hl": settings["hl"],
        "adults": int(search.get("adults", 1)),
        "travel_class": CLASS_PARAM.get(str(search.get("travel_class", "economy")), 1),
        "sort_by": 2,  # price
    }
    if settings.get("deep_search", True):
        # match what the Google Flights website shows (slower, but closer to real prices)
        params["deep_search"] = "true"
    if search.get("trip_type", "one_way") == "round_trip":
        params["type"] = 1
        params["return_date"] = (depart + timedelta(int(search.get("trip_days", 7)))).isoformat()
    else:
        params["type"] = 2
    airlines = _as_list(search.get("airlines"))
    if airlines:
        params["include_airlines"] = ",".join(airlines)
    max_stops = search.get("max_stops")
    if max_stops is not None and int(max_stops) in STOPS_PARAM:
        params["stops"] = STOPS_PARAM[int(max_stops)]
    return params


def fetch(params: dict, api_key: str, retries: int = 3) -> dict:
    last_err = None
    for attempt in range(retries):
        try:
            r = requests.get(SERPAPI_URL, params={**params, "api_key": api_key}, timeout=90)
            data = r.json()
            if r.status_code == 200 and "error" not in data:
                return data
            last_err = data.get("error") or f"HTTP {r.status_code}"
            # "no results" is a valid empty answer, not worth retrying
            if "hasn't returned any results" in str(last_err):
                return {}
        except (requests.RequestException, ValueError) as e:
            last_err = str(e)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"SerpAPI error: {last_err}")


# ---------------------------------------------------------------- parsing / filtering

@dataclass
class Itinerary:
    price: float
    flight_numbers: list[str]
    airlines: list[str]
    layovers: list[str]
    duration_min: int
    segments: list[dict] = field(default_factory=list)

    @property
    def stops(self) -> int:
        return len(self.layovers)

    @property
    def key(self) -> str:
        return "+".join(self.flight_numbers)


def parse_itineraries(data: dict) -> list[Itinerary]:
    out = []
    for item in (data.get("best_flights") or []) + (data.get("other_flights") or []):
        price = item.get("price")
        segs = item.get("flights") or []
        if not isinstance(price, (int, float)) or not segs:
            continue
        out.append(Itinerary(
            price=float(price),
            flight_numbers=[str(s.get("flight_number", "?")).replace(" ", "") for s in segs],
            airlines=list(dict.fromkeys(str(s.get("airline", "")) for s in segs)),
            layovers=[str(l.get("id", "")).upper() for l in (item.get("layovers") or [])],
            duration_min=int(item.get("total_duration") or 0),
            segments=segs,
        ))
    return out


def filter_itineraries(items: list[Itinerary], search: dict) -> list[Itinerary]:
    airlines = set(_as_list(search.get("airlines")))
    allowed = set(_as_list(search.get("allowed_layovers")))
    max_stops = search.get("max_stops")
    kept = []
    for it in items:
        if max_stops is not None and it.stops > int(max_stops):
            continue
        if allowed and any(l not in allowed for l in it.layovers):
            continue
        # flight numbers start with the 2-char carrier code, e.g. "BR198"
        if airlines and any(fn[:2].upper() not in airlines for fn in it.flight_numbers):
            continue
        kept.append(it)
    return kept


# ---------------------------------------------------------------- history

def history_path(origin: str, destination: str, depart: date) -> Path:
    route = f"{origin.replace(',', '_')}-{destination.replace(',', '_')}"
    return HISTORY_DIR / route / f"{depart.isoformat()}.csv"


def append_history(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != CSV_FIELDS:  # older file: migrate to the current columns
                old_rows = list(reader)
                with open(path, "w", newline="", encoding="utf-8") as out:
                    w = csv.DictWriter(out, fieldnames=CSV_FIELDS, extrasaction="ignore")
                    w.writeheader()
                    w.writerows(old_rows)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def cheapest_per_run(path: Path, search_name: str | None = None) -> list[tuple[str, float]]:
    """One sample per run: the cheapest price seen in that run."""
    if not path.exists():
        return []
    best: dict[str, float] = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if search_name and row["search"] != search_name:
                continue
            p = float(row["price"])
            best[row["run_at"]] = min(p, best.get(row["run_at"], p))
    return sorted(best.items())


# ---------------------------------------------------------------- alert rule

@dataclass
class Verdict:
    alert: bool
    reason: str
    mean: float | None = None
    std: float | None = None
    threshold: float | None = None
    samples: int = 0


def evaluate(price: float, history: list[float], settings: dict) -> Verdict:
    window = history[-int(settings["history_window"]):]
    n = len(window)
    if n < int(settings["min_samples"]):
        return Verdict(False, f"樣本不足（{n}/{settings['min_samples']}）", samples=n)
    mean = statistics.fmean(window)
    std = statistics.pstdev(window)
    threshold = mean - float(settings["z_threshold"]) * std
    alert = price < threshold and price < mean
    reason = "低於門檻" if alert else "正常範圍"
    return Verdict(alert, reason, mean, std, threshold, n)


def load_alert_state() -> dict:
    if ALERT_STATE.exists():
        return json.loads(ALERT_STATE.read_text(encoding="utf-8"))
    return {}


def save_alert_state(state: dict, now: datetime, keep_days: int = 30) -> None:
    cutoff = now - timedelta(days=keep_days)
    state = {k: v for k, v in state.items() if datetime.fromisoformat(v) > cutoff}
    ALERT_STATE.parent.mkdir(parents=True, exist_ok=True)
    ALERT_STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def in_cooldown(state: dict, key: str, now: datetime, hours: float) -> bool:
    last = state.get(key)
    return bool(last) and now - datetime.fromisoformat(last) < timedelta(hours=hours)


# ---------------------------------------------------------------- notifications

def format_alert(search: dict, depart: date, ret: str, it: Itinerary, v: Verdict, settings: dict) -> tuple[str, str]:
    cur = settings["currency"]
    route = f"{search['origin']} → {search['destination']}"
    title = f"✈️ 低價警示：{route} {depart.isoformat()} {cur} {it.price:,.0f}"
    seg_lines = []
    for s in it.segments:
        dep, arr = s.get("departure_airport", {}), s.get("arrival_airport", {})
        seg_lines.append(
            f"| {s.get('airline','')} | {s.get('flight_number','')} | "
            f"{dep.get('id','')} {dep.get('time','')} | {arr.get('id','')} {arr.get('time','')} |"
        )
    gf_url = (
        "https://www.google.com/travel/flights?q="
        + requests.utils.quote(f"Flights from {search['origin']} to {search['destination']} on {depart.isoformat()}"
                               + (f" returning {ret}" if ret else ""))
    )
    mention = f"@{settings['github_mention']} " if settings.get("github_mention") else ""
    body = f"""{mention}發現異常低價！

- 搜尋：**{search.get('name', '')}**
- 航線：{route}
- 出發日：{depart.isoformat()}{f'，回程：{ret}' if ret else ''}
- **目前價格：{cur} {it.price:,.0f}**（{search.get('adults', 1)} 位成人合計，每人約 {cur} {it.price / max(int(search.get('adults', 1)), 1):,.0f}）
- 近期平均：{cur} {v.mean:,.0f}（標準差 {v.std:,.0f}，樣本 {v.samples} 筆）
- 警示門檻：{cur} {v.threshold:,.0f}（平均 − {settings['z_threshold']} × 標準差）
- 轉機：{it.stops} 次{('（' + '、'.join(it.layovers) + '）') if it.layovers else ''}，總飛行時間 {it.duration_min // 60} 小時 {it.duration_min % 60} 分

| 航空公司 | 航班 | 出發 | 抵達 |
|---|---|---|---|
""" + "\n".join(seg_lines) + f"""

[在 Google Flights 查看]({gf_url})

_價格會變動，請以訂票時為準。{'來回票價是「這班去程＋最便宜的回程」的總價，實際選的回程可能更貴。' if ret else ''}廉航票價通常不含託運行李與選位。同一航班 {settings['alert_cooldown_hours']} 小時內不會重複通知。_
"""
    return title, body


def open_github_issue(title: str, body: str) -> str | None:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("  (未設定 GITHUB_TOKEN / GITHUB_REPOSITORY，略過開 Issue)")
        return None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    payload = {"title": title, "body": body, "labels": ["price-alert"]}
    r = requests.post(f"https://api.github.com/repos/{repo}/issues", headers=headers, json=payload, timeout=30)
    if r.status_code == 422:  # label might not be creatable; retry without it
        payload.pop("labels")
        r = requests.post(f"https://api.github.com/repos/{repo}/issues", headers=headers, json=payload, timeout=30)
    r.raise_for_status()
    return r.json().get("html_url")


def send_email(title: str, body: str) -> bool:
    """Optional: only when SMTP_USER / SMTP_PASSWORD / ALERT_EMAIL_TO secrets are set by the user."""
    user, pw, to = (os.environ.get(k) for k in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO"))
    if not (user and pw and to):
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, user, to
    msg.set_content(body)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)
    return True


# ---------------------------------------------------------------- main loop

def run(config_path: Path, dry_run: bool = False, now: datetime | None = None, fetcher=None) -> int:
    now = now or datetime.now(timezone.utc)
    run_at = now.replace(microsecond=0).isoformat()
    settings, searches = load_config(config_path)
    api_key = os.environ.get("SERPAPI_KEY", "")
    if fetcher is None:
        if not api_key:
            print("錯誤：找不到 SERPAPI_KEY。請到 repo 的 Settings → Secrets and variables → Actions 新增。")
            return 1
        fetcher = lambda p: fetch(p, api_key)  # noqa: E731

    state = load_alert_state()
    summary = ["| 搜尋 | 出發日 | 最低價 | 樣本 | 平均 | 門檻 | 狀態 |", "|---|---|---|---|---|---|---|"]
    queries = errors = 0

    for search in searches:
        name = search.get("name") or f"{search['origin']}-{search['destination']}"
        origin = ",".join(_as_list(search["origin"]))
        dest = ",".join(_as_list(search["destination"]))
        for depart in depart_dates(search, now.date()):
            params = build_params(search, settings, depart)
            queries += 1
            try:
                data = fetcher(params)
            except Exception as e:  # keep going with the other searches
                errors += 1
                print(f"[{name} {depart}] 查詢失敗：{e}")
                summary.append(f"| {name} | {depart} | - | - | - | - | ❌ {e} |")
                continue
            items = filter_itineraries(parse_itineraries(data), search)
            if not items:
                print(f"[{name} {depart}] 沒有符合條件的航班")
                summary.append(f"| {name} | {depart} | - | - | - | - | 無符合航班 |")
                continue
            items.sort(key=lambda i: i.price)
            ret = params.get("return_date", "")
            path = history_path(origin, dest, depart)
            past = [p for _, p in cheapest_per_run(path, name)]
            best = items[0]
            verdict = evaluate(best.price, past, settings)

            append_history(path, [{
                "run_at": run_at, "search": name, "origin": origin, "destination": dest,
                "depart_date": depart.isoformat(), "return_date": ret, "price": f"{i.price:.0f}",
                "currency": settings["currency"], "airlines": "/".join(i.airlines),
                "flight_numbers": i.key, "stops": i.stops, "layovers": "/".join(i.layovers),
                "duration_min": i.duration_min, "adults": int(search.get("adults", 1)),
            } for i in items])

            status = verdict.reason
            if verdict.alert:
                key = f"{name}|{depart.isoformat()}|{best.key}"
                if in_cooldown(state, key, now, float(settings["alert_cooldown_hours"])):
                    status = "🔕 低價（24h 內已通知）"
                else:
                    title, body = format_alert(search, depart, ret, best, verdict, settings)
                    print(f"[{name} {depart}] 🚨 {title}")
                    if not dry_run:
                        url = open_github_issue(title, body)
                        try:
                            if send_email(title, body):
                                print("  已寄出 email")
                        except Exception as e:
                            print(f"  email 寄送失敗：{e}")
                        if url:
                            print(f"  Issue：{url}")
                    state[key] = now.isoformat()
                    status = "🚨 已通知"
            fmt = lambda x: f"{x:,.0f}" if x is not None else "-"  # noqa: E731
            print(f"[{name} {depart}] 最低 {best.price:,.0f}（{best.key}），{status}")
            summary.append(
                f"| {name} | {depart} | {best.price:,.0f} | {verdict.samples} | {fmt(verdict.mean)} | "
                f"{fmt(verdict.threshold)} | {status} |"
            )

    save_alert_state(state, now)
    if queries:
        LAST_RUN.write_text(run_at + "\n", encoding="utf-8")
    summary.append(f"\n本次共 {queries} 次 SerpAPI 查詢，{errors} 次失敗。")
    text = "\n".join(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("## 機票價格檢查結果\n\n" + text + "\n")
    print(text)
    return 1 if queries and errors == queries else 0


def last_run_time(history_dir: Path | None = None) -> datetime | None:
    """Latest run_at found in the price history, or None if there is none."""
    latest = None
    if history_dir is None and LAST_RUN.exists():
        try:
            latest = datetime.fromisoformat(LAST_RUN.read_text(encoding="utf-8").strip())
        except ValueError:
            pass
    for path in (history_dir or HISTORY_DIR).glob("*/*.csv"):
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                t = datetime.fromisoformat(row["run_at"])
                if latest is None or t > latest:
                    latest = t
    return latest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="不開 Issue、不寄信")
    ap.add_argument("--min-interval-hours", type=float, default=0,
                    help="距離上次查價不到這麼多小時就略過（避免多次觸發浪費 SerpAPI 額度）")
    args = ap.parse_args()
    if args.min_interval_hours > 0:
        last = last_run_time()
        if last and datetime.now(timezone.utc) - last < timedelta(hours=args.min_interval_hours):
            print(f"上次查價在 {last.isoformat()}，未滿 {args.min_interval_hours} 小時，本次略過。")
            sys.exit(0)
    sys.exit(run(Path(args.config), dry_run=args.dry_run))


if __name__ == "__main__":
    main()
