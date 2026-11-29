"""운영 화면 배포 탭의 canary 감시 지표 (GET /canary-metrics). Prometheus 대신 httpx.MockTransport 가 답한다."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from common import contracts as C
from c_replay.api import main
from c_replay.store import MemoryStore

ROOT = Path(__file__).resolve().parents[2]
START = "2026-11-28T10:00:00Z"
END = "2026-11-28T10:20:00Z"


def assert_error(r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["code"] == code


def prom(now: dict, series: dict | None = None, calls: list | None = None):
    """now: {질의 이름: {번들: 값}}, series: {질의 이름: {번들: [[t, v], ...]}} 로 답하는 가짜 Prometheus."""
    now_q, series_q = main.canary_queries("B-9", "B-7")
    # 처리 시간은 '지금 값'과 '그래프'의 질의 문자열이 같다 → 경로까지 보고 고른다
    by_query = {("query", q): name for name, q in now_q.items()}
    by_query.update({("query_range", q): name for name, q in series_q.items()})

    def handler(req: httpx.Request) -> httpx.Response:
        params = dict(req.url.params)
        if calls is not None:
            calls.append((req.url.path, params))
        kind = req.url.path.removeprefix("/api/v1/")
        name = by_query[(kind, params["query"])]
        if kind == "query":
            result = [{"metric": {"bundle_id": b}, "value": [0, str(v)]} for b, v in now.get(name, {}).items()]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})
        rows = (series or {}).get(name, {})
        result = [{"metric": {"bundle_id": b}, "values": [[t, str(v)] for t, v in pts]} for b, pts in rows.items()]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": result}})
    return handler


def client(handler, env=None):
    env = {"PROM_URL": "http://prometheus:9090/"} if env is None else env
    return TestClient(main.create_app(store=MemoryStore(), env=env, transport=httpx.MockTransport(handler)))


def get(c, **params):
    return c.get("/canary-metrics", params={"candidate": "B-9", "stable": "B-7", "start": START, "end": END, **params})


# ---------------------------------------------------------------- 기준값
def test_default_criteria_match_a_chart_values():
    """화면 기준값이 Argo 가 실제로 쓰는 A 차트 값과 같은지 (차트 값을 바꾸면 이 테스트가 알려 준다)."""
    text = (ROOT / "d_platform" / "helm" / "a-screening" / "values.yaml").read_text(encoding="utf-8")
    analysis = text.split("\nanalysis:", 1)[1].split("\n\n", 1)[0]
    for name, (_, default, key) in main.CANARY_CRITERIA.items():
        m = re.search(rf"^\s+{key}:\s*([0-9.]+)", analysis, re.M)
        assert m, f"values.yaml analysis 에 {key} 가 없음"
        assert float(m.group(1)) == default, f"{name}: 화면 {default}, 차트 {m.group(1)}"


def test_criteria_can_be_changed_by_env():
    c = client(prom({}), env={"PROM_URL": "http://p:9090", "CANARY_MIN_GRADED": "20"})
    assert get(c).json()["criteria"]["min_graded"] == 20


# ---------------------------------------------------------------- 판단 (A 차트 AnalysisTemplate 과 같은 식)
NOW_OK = {"results": {"B-9": 12, "B-7": 300}, "graded": {"B-9": 5, "B-7": 40}, "incorrect": {"B-9": 1, "B-7": 4},
          "failed": {"B-7": 3}, "processing_seconds_avg": {"B-9": 12.0, "B-7": 10.0}}


def test_ready_and_all_within_criteria():
    body = get(client(prom(NOW_OK))).json()
    assert body["now"]["candidate"] == {"results": 12, "graded": 5, "incorrect": 1, "failed": None,
                                        "processing_seconds_avg": 12.0}
    assert body["now"]["stable"]["failed"] == 3
    j = body["judgement"]
    assert j["ready"] is True
    assert j["incorrect_rate"] == {"value": 0.2, "limit": 0.3, "state": "ok"}
    assert j["failure_rate"] == {"value": 0.0, "limit": 0.1, "state": "ok"}     # 실패 0건 → 0
    assert j["processing_time_ratio"] == {"value": 1.2, "limit": 2.0, "state": "ok"}


def test_over_criteria():
    now = {**NOW_OK, "incorrect": {"B-9": 2}, "processing_seconds_avg": {"B-9": 25.0, "B-7": 10.0}}
    j = get(client(prom(now))).json()["judgement"]
    assert j["incorrect_rate"]["state"] == "over"           # 2/5 = 40% > 30%
    assert j["processing_time_ratio"]["state"] == "over"    # 2.5배 > 2배
    assert j["failure_rate"]["state"] == "ok"


@pytest.mark.parametrize("change", [{"graded": {"B-9": 4}}, {"results": {"B-9": 9}}])
def test_waiting_until_counts_are_enough(change):
    """판정 10건·채점 5건이 안 되면 값이 기준을 넘어도 판단하지 않는다 (Argo 는 -1 → 판단 불가)."""
    now = {**NOW_OK, "incorrect": {"B-9": 4}, **change}
    j = get(client(prom(now))).json()["judgement"]
    assert j["ready"] is False
    assert {j[k]["state"] for k in ("incorrect_rate", "failure_rate", "processing_time_ratio")} == {"waiting"}
    assert j["incorrect_rate"]["value"] == 4 / now["graded"]["B-9"]   # 값은 보여 준다


def test_no_data_yet():
    body = get(client(prom({}))).json()
    assert body["now"]["candidate"] == dict.fromkeys(body["now"]["candidate"])
    j = body["judgement"]
    assert j["ready"] is False and j["incorrect_rate"]["value"] is None and j["processing_time_ratio"]["value"] is None
    assert body["series"]["incorrect_rate"] == {"candidate": [], "stable": []}


# ---------------------------------------------------------------- 시계열·질의
def test_series_and_query_window():
    calls = []
    series = {"incorrect_rate": {"B-9": [[1, 0], [2, 0.2]], "B-7": [[1, 0.1]], "B-99": [[1, 1]]},
              "processing_seconds": {"B-9": [[1, 11], [2, "NaN"]]}}
    body = get(client(prom(NOW_OK, series, calls))).json()
    assert body["series"]["incorrect_rate"] == {"candidate": [[1, 0], [2, 0.2]], "stable": [[1, 0.1]]}  # 다른 번들은 버림
    assert body["series"]["processing_seconds"]["candidate"] == [[1, 11]]                            # NaN 은 버림
    assert body["step_seconds"] == 10                                                                 # 20분 / 240 < 10초
    ranges = [p for path, p in calls if path.endswith("query_range")]
    assert len(ranges) == 3 and len(calls) == 8
    t1 = datetime(2026, 11, 28, 10, 20, tzinfo=timezone.utc).timestamp()
    assert {float(p["start"]) for p in ranges} == {t1 - 1200} and {float(p["end"]) for p in ranges} == {t1}
    assert all('bundle_id=~"B-9|B-7"' in p["query"] for _, p in calls)


def test_long_window_is_cut_to_prometheus_retention():
    end = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
    body = get(client(prom({})), start=(end - timedelta(days=3)).isoformat(), end=end.isoformat()).json()
    assert datetime.fromisoformat(body["start"]) == end - timedelta(days=1)
    assert body["step_seconds"] == 360    # 86400 / 240


def test_running_deployment_uses_now_as_end():
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    c = client(prom({}))
    body = c.get("/canary-metrics", params={"candidate": "B-9", "stable": "B-7", "start": start.isoformat()}).json()
    assert abs((datetime.fromisoformat(body["end"]) - datetime.now(timezone.utc)).total_seconds()) < 10


# ---------------------------------------------------------------- 오류
@pytest.mark.parametrize("params", [{"candidate": "B-7"}, {"stable": "B-7|.*"}, {"candidate": 'B-9"}'},
                                    {"start": END, "end": START}, {"start": "어제"}])
def test_bad_request_is_422(params):
    c = client(lambda req: pytest.fail("Prometheus 를 부르면 안 된다"))
    assert_error(get(c, **params), 422, C.ERR_VALIDATION)


def test_503_when_prometheus_is_not_set_down_or_fails():
    assert_error(get(client(lambda req: pytest.fail("부르면 안 된다"), env={})), 503, C.ERR_UNAVAILABLE)

    def down(req):
        raise httpx.ConnectError("refused")
    assert_error(get(client(down)), 503, C.ERR_UNAVAILABLE)
    bad = lambda req: httpx.Response(400, json={"status": "error", "error": "parse error"})  # noqa: E731
    r = get(client(bad))
    assert_error(r, 503, C.ERR_UNAVAILABLE)
    assert "parse error" in r.json()["message"]
