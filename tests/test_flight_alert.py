import json
import random
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import flight_alert as fa  # noqa: E402


def make_response(price, flight="BR198", layovers=()):
    segs = [{"airline": "EVA Air", "flight_number": flight.replace("BR", "BR "),
             "departure_airport": {"id": "TPE", "time": "2027-03-01 08:00"},
             "arrival_airport": {"id": "NRT", "time": "2027-03-01 12:00"}}]
    return {"best_flights": [{"price": price, "flights": segs, "total_duration": 180,
                              "layovers": [{"id": l} for l in layovers]}],
            "other_flights": [{"price": price + 3000, "flights": [dict(segs[0], flight_number="CI 100")],
                               "total_duration": 200}]}


@pytest.fixture
def tmp_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(fa, "HISTORY_DIR", tmp_path / "data" / "history")
    monkeypatch.setattr(fa, "ALERT_STATE", tmp_path / "data" / "alerts_sent.json")
    monkeypatch.setattr(fa, "LAST_RUN", tmp_path / "data" / "last_run.txt")
    for k in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "SMTP_USER", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(k, raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("""
settings: {min_samples: 30, history_window: 60, z_threshold: 1.5, alert_cooldown_hours: 24}
searches:
  - name: test
    origin: TPE
    destination: NRT
    depart_dates: {start: "2027-03-01", end: "2027-03-01"}
    airlines: [BR, CI]
    max_stops: 1
""", encoding="utf-8")
    return tmp_path, cfg


def test_build_params_round_trip():
    s = {"origin": "tpe", "destination": "NRT,HND", "trip_type": "round_trip", "trip_days": 5,
         "airlines": ["br"], "max_stops": 0, "travel_class": "business"}
    p = fa.build_params(s, fa.DEFAULT_SETTINGS, date(2027, 3, 1))
    assert p["type"] == 1 and p["return_date"] == "2027-03-06"
    assert p["departure_id"] == "TPE" and p["arrival_id"] == "NRT,HND"
    assert p["include_airlines"] == "BR" and p["stops"] == 1 and p["travel_class"] == 3


def test_filters():
    items = fa.parse_itineraries({"best_flights": [
        {"price": 100, "flights": [{"flight_number": "BR 1"}, {"flight_number": "BR 2"}], "layovers": [{"id": "HKG"}]},
        {"price": 90, "flights": [{"flight_number": "BR 3"}, {"flight_number": "BR 4"}], "layovers": [{"id": "ICN"}]},
        {"price": 80, "flights": [{"flight_number": "NH 5"}]},
        {"price": 70, "flights": [{"flight_number": "BR 6"}] * 3, "layovers": [{"id": "HKG"}, {"id": "HKG"}]},
    ]})
    kept = fa.filter_itineraries(items, {"airlines": ["BR"], "allowed_layovers": ["HKG"], "max_stops": 1})
    assert [i.price for i in kept] == [100]


def test_depart_dates_skip_past():
    s = {"depart_dates": {"start": "2027-01-01", "end": "2027-01-05"}}
    assert len(fa.depart_dates(s, date(2027, 1, 4))) == 2


def test_evaluate_rule():
    st = fa.DEFAULT_SETTINGS
    hist = [10000 + (i % 5) * 100 for i in range(29)]
    assert not fa.evaluate(5000, hist, st).alert  # not enough samples
    hist = [10000 + (i % 5) * 100 for i in range(40)]
    v = fa.evaluate(9000, hist, st)
    assert v.alert and v.samples == 40
    assert not fa.evaluate(10050, hist, st).alert


def test_end_to_end_alert_and_cooldown(tmp_repo):
    tmp, cfg = tmp_repo
    rng = random.Random(1)
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)
    for n in range(35):  # build history
        price = 12000 + rng.randint(-300, 300)
        fa.run(cfg, now=start + timedelta(hours=4 * n), fetcher=lambda p, pr=price: make_response(pr))
    assert not json.loads((tmp / "data/alerts_sent.json").read_text())

    t = start + timedelta(hours=4 * 35)
    fa.run(cfg, now=t, fetcher=lambda p: make_response(8000))
    state = json.loads((tmp / "data/alerts_sent.json").read_text())
    assert list(state) == ["test|2027-03-01|BR198"]

    # same flight 4h later: still cheap but in cooldown -> state timestamp unchanged
    fa.run(cfg, now=t + timedelta(hours=4), fetcher=lambda p: make_response(7900))
    assert json.loads((tmp / "data/alerts_sent.json").read_text()) == state

    # 25h later alerts again
    fa.run(cfg, now=t + timedelta(hours=25), fetcher=lambda p: make_response(7000))
    state2 = json.loads((tmp / "data/alerts_sent.json").read_text())
    assert state2["test|2027-03-01|BR198"] != state["test|2027-03-01|BR198"]

    csv_path = tmp / "data/history/TPE-NRT/2027-03-01.csv"
    assert len(fa.cheapest_per_run(csv_path)) == 38


def test_api_error_is_reported(tmp_repo):
    _, cfg = tmp_repo
    def boom(p):
        raise RuntimeError("quota")
    assert fa.run(cfg, now=datetime(2027, 1, 1, tzinfo=timezone.utc), fetcher=boom) == 1


def test_missing_key(tmp_repo, monkeypatch):
    _, cfg = tmp_repo
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    assert fa.run(cfg) == 1


def test_export_json(tmp_repo):
    import export_json
    tmp, cfg = tmp_repo
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)
    for n in range(3):
        fa.run(cfg, now=start + timedelta(hours=4 * n), fetcher=lambda p, pr=10000 + n: make_response(pr))
    out = tmp / "prices.json"
    d = export_json.export(tmp / "data" / "history", out, cfg)
    g = d["groups"][0]
    assert len(d["groups"]) == 1 and g["depart_date"] == "2027-03-01"
    assert {r[1] for r in g["rows"]} == {"EVA Air"} and len(g["rows"]) == 6
    assert g["rows"][0][3] == 10000 and g["rows"][0][5] == 1


def test_csv_migration_adds_adults(tmp_repo):
    tmp, _ = tmp_repo
    p = tmp / "old.csv"
    old_fields = fa.CSV_FIELDS[:-1]
    p.write_text(",".join(old_fields) + "\n" + ",".join(["2027-01-01T00:00:00+00:00", "s", "TPE", "NRT", "2027-03-01", "", "100", "TWD", "A", "X1", "0", "", "60"]) + "\n", encoding="utf-8")
    fa.append_history(p, [dict(zip(fa.CSV_FIELDS, ["t2", "s", "TPE", "NRT", "2027-03-01", "", "90", "TWD", "A", "X1", "0", "", "60", "2"]))])
    lines = p.read_text(encoding="utf-8").splitlines()
    assert lines[0].endswith(",adults") and lines[1].endswith(",") and lines[2].endswith(",2")


def test_last_run_time(tmp_repo):
    tmp, cfg = tmp_repo
    assert fa.last_run_time(tmp / "data" / "history") is None
    t = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
    fa.run(cfg, now=t, fetcher=lambda p: make_response(10000))
    assert fa.last_run_time(tmp / "data" / "history") == t


def test_last_run_file_written_even_without_results(tmp_repo):
    tmp, cfg = tmp_repo
    t = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
    fa.run(cfg, now=t, fetcher=lambda p: {})
    assert (tmp / "data" / "last_run.txt").read_text().strip() == t.isoformat()
