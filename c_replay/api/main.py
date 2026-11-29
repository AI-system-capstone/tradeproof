"""검증 API (C, 포트 8200). 명세: docs/openapi/c_replay.json

  GET  /validations                 최근 순 목록 (bundle_id·status 로 거르기)
  GET  /validations/{id}            상태·결과·진행 상황(progress, running 동안 검증 Job 이 적음)
  GET  /validations/{id}/diffs      달라진 거래       (completed 가 아니면 409)
  GET  /admin                       운영 화면 (c_replay/ui/admin.html)
  GET·POST /api/{b|d}/...           운영 화면이 부르는 B·D API 를 그대로 전달 (정해 둔 경로만)
  GET  /canary-metrics              운영 화면 배포 탭의 canary 감시 지표 (Prometheus 에 정해 둔 질의만 보냄)
  GET  /healthz /livez /metrics

조회만 한다. 검증 행은 검증 Job(c_replay.job)이 만들고 결과도 Job 이 적는다.
검증 Job 은 B 가 만든다 (validated 번들 → C 의 Job 템플릿에 BUNDLE_ID 를 넣어 K8s Job 생성).

환경변수:
  DATABASE_URL   있으면 Postgres, 없으면 메모리 저장소
  B_URL, D_URL   운영 화면 중계가 부를 B·D 주소 (예: http://b-registry:8100). 없으면 중계는 503
  PROM_URL       canary 감시 지표를 물을 Prometheus 주소 (예: http://prometheus:9090). 없으면 /canary-metrics 는 503
  CANARY_*       canary 감시 기준값 (아래 CANARY_CRITERIA). 기본값은 A 차트 values.yaml 의 analysis 와 같다
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from common import contracts as C
from c_replay import store as S

ADMIN_HTML = Path(__file__).resolve().parent.parent / "ui" / "admin.html"

# TODO(계약): 지표 이름과 검증 상태값은 common/contracts.py 에 추가되면 그쪽 상수로 바꾼다
METRIC_RUNS = "tradeproof_validation_runs_total"              # counter {status}  끝난 검증(completed·failed) 수
METRIC_DURATION = "tradeproof_validation_duration_seconds"    # gauge   {bundle_id}  번들별 최근 완료 건

log = logging.getLogger("c_replay")

# 운영 화면 중계: 화면은 C 한 곳만 부르고, C 가 B·D 에 그대로 전달한다 (브라우저의 다른 출처 호출·CORS 가 필요 없다).
# 아무 주소나 넘기지 않도록 화면이 쓰는 경로만 허용한다. ID 자리에는 영문·숫자·_·- 만 (.. 같은 경로 조작 차단).
_ID = r"[A-Za-z0-9_-]+"
PROXY_ROUTES = {
    # bundles/{id}/validations: 실행 오류로 끝난 검증 다시 실행, deployment-recovery: 미접수 배포 요청 잠금 풀기 (B PR #31)
    ("b", "POST"): ("imports", "approvals", f"bundles/{_ID}/validations", f"bundles/{_ID}/deployment-recovery"),
    # bundles·deployments(목록): ID 입력란의 고르기 목록용
    ("b", "GET"): (f"imports/{_ID}", "bundles", "bundles/active", f"bundles/{_ID}", f"bundles/{_ID}/validation"),
    ("d", "GET"): ("deployments", f"deployments/{_ID}"),
    ("d", "POST"): (f"deployments/{_ID}/rollback",),
}
PROXY_HEADERS = ("content-type", "x-actor", "x-request-id")
PROXY_TIMEOUT = httpx.Timeout(30, connect=2)   # 반입은 B 가 검증을 마치고 답하므로 길게

# canary 감시 기준 (운영 화면 배포 탭). 응답 이름 -> (환경변수, 기본값, A 차트 values.yaml 의 analysis 키).
# Argo 가 실제로 쓰는 값은 A 차트에 있다. 화면 값이 어긋나지 않게 기본값을 같게 두고 테스트로 확인한다.
CANARY_CRITERIA = {
    "min_samples": ("CANARY_MIN_SAMPLES", 10, "minSamples"),                    # 후보 판정 건수가 이만큼 쌓여야 판단
    "min_graded": ("CANARY_MIN_GRADED", 5, "minGraded"),                        # 후보 채점 건수가 이만큼 쌓여야 판단
    "max_incorrect_rate": ("CANARY_MAX_INCORRECT_RATE", 0.3, "maxIncorrectRate"),
    "max_failure_rate": ("CANARY_MAX_FAILURE_RATE", 0.1, "maxFailureRate"),
    "max_processing_time_ratio": ("CANARY_MAX_PROCESSING_TIME_RATIO", 2.0, "maxProcessingTimeRatio"),
}
PROM_TIMEOUT = httpx.Timeout(5, connect=2)
CANARY_MAX_SPAN = timedelta(days=1)   # Prometheus 보관 기간(1일, d_platform/k8s/monitoring/prometheus.yaml)보다 길게 묻지 않는다
CANARY_POINTS = 240                   # 그래프 한 줄의 최대 점 수 (간격 = 기간 / 240, 최소 10초 = 감시 측정 간격)

ValidationStatus = Literal["queued", "running", "completed", "failed"]
RiskDirection = Literal["up", "down"]
Classification = Enum("Classification", {v: v for v in C.CLASSIFICATIONS}, type=str)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, target_id: str | None = None):
        self.status, self.code, self.message, self.target_id = status, code, message, target_id


def _label(value: str) -> str:
    """Prometheus 라벨 값 이스케이프."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _error(status: int, code: str, message: str, target_id: str | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message, "target_id": target_id})


class Error(BaseModel):
    code: str
    message: str
    target_id: str | None


class Metric(BaseModel):
    baseline: float
    candidate: float
    diff: float = Field(description="candidate - baseline")


class GoldenResult(BaseModel):
    golden_version: str
    total: int
    accuracy: Metric
    false_negative: Metric
    false_positive: Metric


class ReplayResult(BaseModel):
    total: int
    processed: int
    count_match: bool
    changed: int
    changed_down: int


class Progress(BaseModel):
    stage: Literal["golden", "replay"] = Field(description="golden = 골든셋 검증, replay = Replay")
    done: int = Field(description="처리한 건수")
    total: int = Field(description="golden: 골든셋 건수 × 번들 2개, replay: 과거 거래 건수")
    updated_at: str = Field(description="검증 Job 이 마지막으로 적은 시각")


class Validation(BaseModel):
    validation_id: str
    bundle_id: str
    baseline_bundle_id: str
    status: ValidationStatus
    golden: GoldenResult | None
    replay: ReplayResult | None
    error: Error | None
    progress: Progress | None = Field(default=None, description="running 동안의 처리 건수. 시작 전이면 null")
    requested_by: str
    created_at: str
    started_at: str | None
    finished_at: str | None


class ValidationList(BaseModel):
    items: list[Validation]
    total: int


class DiffSide(BaseModel):
    bundle_id: str
    classification: Classification
    reasons: list[dict]


class FieldChange(BaseModel):
    field: str
    before: str | None
    after: str | None


class Diff(BaseModel):
    tx_id: str
    direction: RiskDirection
    before: DiffSide
    after: DiffSide
    fields_changed: list[FieldChange]


class DiffList(BaseModel):
    items: list[Diff]
    total: int


class CanaryBundleNow(BaseModel):
    """한 번들의 누적 건수·평균 (A 의 /metrics 값, 끝 시각 기준). 값이 없으면 null."""
    results: float | None = Field(description="판정 건수 (처리 실패로 담당자 검토가 된 건 포함)")
    graded: float | None = Field(description="담당자 채점 건수 (맞음 + 틀림)")
    incorrect: float | None = Field(description="'틀림' 채점 건수")
    failed: float | None = Field(description="처리 실패 건수")
    processing_seconds_avg: float | None = Field(description="최근 완료 100건 처리 시간 평균(초)")


class CanaryCheck(BaseModel):
    value: float | None = Field(description="후보 번들 값 (비율은 0~1). 계산할 수 없으면 null")
    limit: float
    state: Literal["waiting", "ok", "over"] = Field(description="waiting: 건수 부족 등으로 판단 전, ok: 기준 안, over: 기준 초과")


class CanaryJudgement(BaseModel):
    ready: bool = Field(description="후보 판정 min_samples 건, 채점 min_graded 건이 모두 쌓였는지 (판단 시작 조건)")
    incorrect_rate: CanaryCheck
    failure_rate: CanaryCheck
    processing_time_ratio: CanaryCheck


class CanarySeries(BaseModel):
    candidate: list[tuple[float, float]] = Field(description="[[유닉스 초, 값], ...]")
    stable: list[tuple[float, float]]


class CanaryMetrics(BaseModel):
    candidate: str
    stable: str
    start: str
    end: str
    step_seconds: int
    criteria: dict[str, float]
    now: dict[Literal["candidate", "stable"], CanaryBundleNow]
    judgement: CanaryJudgement
    series: dict[Literal["incorrect_rate", "failure_rate", "processing_seconds"], CanarySeries]


_ERR = {"model": Error}
_Limit = Query(default=50, ge=1, le=200)
_Offset = Query(default=0, ge=0)


# ---------------------------------------------------------------- canary 감시 지표 (운영 화면 배포 탭)
def canary_queries(candidate: str, stable: str) -> tuple[dict[str, str], dict[str, str]]:
    """Prometheus 에 보낼 질의: (끝 시각의 번들별 값, 그래프용 번들별 시계열).

    A 차트의 AnalysisTemplate(d_platform/helm/a-screening/templates/analysis.yaml)과 같은 지표·같은 식이다.
    번들 ID 는 영문·숫자·_·- 만 받으므로(_ID) 질의 문자열에 그대로 넣어도 된다.
    """
    sel = f'bundle_id=~"{candidate}|{stable}"'
    now = {
        "results": f"sum by (bundle_id)({C.METRIC_RESULTS}{{{sel}}})",
        "graded": f"sum by (bundle_id)({C.METRIC_FEEDBACK}{{{sel}}})",
        "incorrect": f'sum by (bundle_id)({C.METRIC_FEEDBACK}{{{sel},verdict="incorrect"}})',
        "failed": f"sum by (bundle_id)({C.METRIC_FAILED}{{{sel}}})",
        "processing_seconds_avg": f"max by (bundle_id)({C.METRIC_PROCESSING_SECONDS}{{{sel}}})",
    }
    # "틀림"·실패가 0건인 번들은 분자 시계열이 없다 → 분모 × 0 으로 채워 0% 로 보이게 한다
    series = {
        "incorrect_rate": f"({now['incorrect']} or {now['graded']} * 0) / {now['graded']}",
        "failure_rate": f"({now['failed']} or {now['results']} * 0) / {now['results']}",
        "processing_seconds": now["processing_seconds_avg"],
    }
    return now, series


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def canary_judgement(cand: dict, stable: dict, crit: dict[str, float]) -> dict:
    """지금 값으로 세 지표를 판단한다. 식과 기준은 A 차트의 AnalysisTemplate 과 같다.

    Argo 는 10초마다 따로 재므로, 화면 값과 Argo 판단은 몇 초 차이가 날 수 있다.
    """
    results, graded = cand.get("results") or 0, cand.get("graded") or 0
    ready = results >= crit["min_samples"] and graded >= crit["min_graded"]
    incorrect = (cand.get("incorrect") or 0) / graded if graded else None
    failure = (cand.get("failed") or 0) / max(results, 1) if cand.get("results") is not None else None
    c_avg, s_avg = cand.get("processing_seconds_avg"), stable.get("processing_seconds_avg")
    ratio = c_avg / s_avg if c_avg is not None and s_avg else None

    def check(value, limit):
        state = "waiting" if not ready or value is None else "over" if value > limit else "ok"
        return {"value": value, "limit": limit, "state": state}

    return {"ready": ready,
            "incorrect_rate": check(incorrect, crit["max_incorrect_rate"]),
            "failure_rate": check(failure, crit["max_failure_rate"]),
            "processing_time_ratio": check(ratio, crit["max_processing_time_ratio"])}


def _utc(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def create_app(store=None, env: dict | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """transport: 테스트에서 B·D 대신 가짜 응답을 넣을 때."""
    env = os.environ if env is None else env
    store = store or S.make_store(env.get("DATABASE_URL"))
    upstream = {"b": env.get("B_URL"), "d": env.get("D_URL")}
    prom_url = (env.get("PROM_URL") or "").rstrip("/")
    criteria = {name: float(env.get(var, default)) for name, (var, default, _) in CANARY_CRITERIA.items()}

    app = FastAPI(title="TradeProof c_replay — 검증 API (M3) + 운영 화면 (M8)", version="0.1.0")
    app.state.store = store

    # ------------------------------------------------------------ 공통: 요청 ID·에러 형식
    @app.middleware("http")
    async def request_id(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001  처리되지 않은 오류도 공통 형식으로
            log.exception("처리되지 않은 오류 request_id=%s %s %s", rid, request.method, request.url.path)
            response = _error(500, C.ERR_INTERNAL, "내부 오류")
        response.headers["X-Request-ID"] = rid
        return response

    @app.exception_handler(ApiError)
    async def on_api_error(_: Request, e: ApiError):
        return _error(e.status, e.code, e.message, e.target_id)

    @app.exception_handler(S.StoreUnavailable)
    async def on_store_down(_: Request, e: S.StoreUnavailable):
        return _error(503, C.ERR_UNAVAILABLE, f"저장소에 연결할 수 없음: {e}")

    @app.exception_handler(RequestValidationError)
    async def on_validation(_: Request, e: RequestValidationError):
        first = e.errors()[0] if e.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", []))
        return _error(422, C.ERR_VALIDATION, f"{where}: {first.get('msg', '요청 형식 오류')}")

    @app.exception_handler(StarletteHTTPException)
    async def on_http(_: Request, e: StarletteHTTPException):
        code = {404: C.ERR_NOT_FOUND, 409: C.ERR_CONFLICT, 503: C.ERR_UNAVAILABLE}.get(
            e.status_code, C.ERR_INTERNAL if e.status_code >= 500 else C.ERR_VALIDATION)
        return _error(e.status_code, code, str(e.detail))

    def load(validation_id: str) -> dict:
        v = store.get(validation_id)
        if v is None:
            raise ApiError(404, C.ERR_NOT_FOUND, "검증을 찾을 수 없음", validation_id)
        return v

    # ------------------------------------------------------------ 검증
    @app.get("/validations", response_model=ValidationList, tags=["validations"],
             responses={422: _ERR}, summary="검증 목록")
    def list_validations(bundle_id: str | None = None, status: ValidationStatus | None = None,
                         limit: int = _Limit, offset: int = _Offset):
        items, total = store.list(bundle_id, status, limit, offset)
        return {"items": items, "total": total}

    @app.get("/validations/{validation_id}", response_model=Validation, tags=["validations"],
             responses={404: _ERR}, summary="검증 상태·결과")
    def get_validation(validation_id: str):
        return load(validation_id)

    @app.get("/validations/{validation_id}/diffs", response_model=DiffList, tags=["validations"],
             responses={404: _ERR, 409: _ERR}, summary="달라진 거래 (영향 거래)")
    def list_validation_diffs(validation_id: str, direction: RiskDirection | None = None,
                              limit: int = _Limit, offset: int = _Offset):
        v = load(validation_id)
        if v["status"] != S.COMPLETED:
            raise ApiError(409, C.ERR_CONFLICT, f"검증이 끝나지 않음 (상태: {v['status']})", validation_id)
        items, total = store.diffs(validation_id, direction, limit, offset)
        return {"items": items, "total": total}

    # ------------------------------------------------------------ 운영 화면
    @app.get("/admin", response_class=HTMLResponse, tags=["ui"], responses={404: _ERR}, summary="운영 화면 (M8)")
    def admin_page():
        if not ADMIN_HTML.is_file():
            raise ApiError(404, C.ERR_NOT_FOUND, "운영 화면 파일이 없음", "admin.html")
        return FileResponse(ADMIN_HTML, media_type="text/html")

    @app.api_route("/api/{service}/{path:path}", methods=["GET", "POST"], tags=["ui"],
                   responses={404: _ERR, 503: _ERR}, summary="운영 화면용 B·D 중계")
    async def proxy(service: str, path: str, request: Request):
        """B·D 의 응답(상태 코드·본문)을 그대로 돌려준다. 허용하지 않은 경로는 404, 연결 실패는 503."""
        allowed = PROXY_ROUTES.get((service, request.method), ())
        if not any(re.fullmatch(r, path) for r in allowed):
            raise ApiError(404, C.ERR_NOT_FOUND, f"중계하지 않는 경로: {request.method} /{service}/{path}", path)
        base = upstream.get(service)
        if not base:
            raise ApiError(503, C.ERR_UNAVAILABLE, f"{service.upper()}_URL 이 설정되지 않음", service)
        headers = {k: v for k, v in request.headers.items() if k.lower() in PROXY_HEADERS}
        try:
            async with httpx.AsyncClient(transport=transport, timeout=PROXY_TIMEOUT) as client:
                r = await client.request(request.method, f"{base.rstrip('/')}/{path}", params=request.query_params,
                                         content=await request.body(), headers=headers)   # 쿼리(예: ?limit=)도 그대로
        except httpx.HTTPError as e:
            raise ApiError(503, C.ERR_UNAVAILABLE, f"{service.upper()} 에 연결할 수 없음: {type(e).__name__}", service) from e
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))

    @app.get("/canary-metrics", response_model=CanaryMetrics, tags=["ui"], responses={422: _ERR, 503: _ERR},
             summary="canary 감시 지표 (운영 화면 그래프)")
    async def canary_metrics(candidate: str = Query(pattern=f"^{_ID}$", max_length=64, examples=["B-9"]),
                             stable: str = Query(pattern=f"^{_ID}$", max_length=64, examples=["B-7"]),
                             start: datetime = Query(description="배포 시작 시각 (D 의 created_at)"),
                             end: datetime | None = Query(default=None, description="배포 끝 시각 (D 의 finished_at). 없으면 지금")):
        """후보·운영 번들의 감시 지표 (오판율·처리 실패율·처리 시간)와 판단 시작 조건.

        Prometheus 에는 정해 둔 질의(canary_queries)만 보낸다. 화면이 질의를 고를 수 없다.
        """
        if candidate == stable:
            raise ApiError(422, C.ERR_VALIDATION, "candidate 와 stable 이 같음", candidate)
        now_t = datetime.now(timezone.utc)
        t0 = _utc(start)
        t1 = _utc(end) if end else max(now_t, t0 + timedelta(seconds=10))
        if t0 >= t1:
            raise ApiError(422, C.ERR_VALIDATION, "start 는 end 보다 앞이어야 함", candidate)
        t0 = max(t0, t1 - CANARY_MAX_SPAN)
        step = max(10, math.ceil((t1 - t0).total_seconds() / CANARY_POINTS))
        if not prom_url:
            raise ApiError(503, C.ERR_UNAVAILABLE, "PROM_URL 이 설정되지 않음", "prometheus")

        now_q, series_q = canary_queries(candidate, stable)

        async def prom(client: httpx.AsyncClient, path: str, params: dict) -> list[dict]:
            r = await client.get(f"{prom_url}/api/v1/{path}", params=params)
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code != 200 or body.get("status") != "success":
                raise ApiError(503, C.ERR_UNAVAILABLE,
                               f"Prometheus 질의 실패: {body.get('error') or r.status_code}", "prometheus")
            return body["data"]["result"]

        try:
            async with httpx.AsyncClient(transport=transport, timeout=PROM_TIMEOUT) as client:
                answers = await asyncio.gather(
                    *(prom(client, "query", {"query": q, "time": t1.timestamp()}) for q in now_q.values()),
                    *(prom(client, "query_range", {"query": q, "start": t0.timestamp(), "end": t1.timestamp(),
                                                   "step": step}) for q in series_q.values()))
        except httpx.HTTPError as e:
            raise ApiError(503, C.ERR_UNAVAILABLE, f"Prometheus 에 연결할 수 없음: {type(e).__name__}", "prometheus") from e

        who = {candidate: "candidate", stable: "stable"}
        now = {"candidate": {k: None for k in now_q}, "stable": {k: None for k in now_q}}
        for key, result in zip(now_q, answers[:len(now_q)]):
            for row in result:
                side = who.get(row.get("metric", {}).get("bundle_id"))
                if side:
                    now[side][key] = _num(row["value"][1])
        series = {}
        for key, result in zip(series_q, answers[len(now_q):]):
            series[key] = {"candidate": [], "stable": []}
            for row in result:
                side = who.get(row.get("metric", {}).get("bundle_id"))
                if side:
                    series[key][side] = [(float(t), v) for t, raw in row["values"] if (v := _num(raw)) is not None]
        return {"candidate": candidate, "stable": stable, "start": t0.isoformat(), "end": t1.isoformat(),
                "step_seconds": step, "criteria": criteria, "now": now,
                "judgement": canary_judgement(now["candidate"], now["stable"], criteria), "series": series}

    # ------------------------------------------------------------ 상태 확인·지표
    @app.get("/healthz", tags=["ops"], responses={503: _ERR}, summary="준비 상태 (DB 연결)")
    def healthz():
        try:
            store.ping()
        except Exception as e:  # noqa: BLE001
            raise ApiError(503, C.ERR_UNAVAILABLE, f"저장소에 연결할 수 없음: {type(e).__name__}") from e
        return {"status": "ok", "store": store.kind}

    @app.get("/livez", tags=["ops"], summary="생존 (항상 200)")
    def livez():
        return {"status": "ok"}

    @app.get("/metrics", response_class=PlainTextResponse, tags=["ops"], summary="Prometheus 지표")
    def metrics():
        stats = store.stats()
        lines = [f"# HELP {METRIC_RUNS} 끝난 검증 수 (상태별)", f"# TYPE {METRIC_RUNS} counter"]
        for s in (S.COMPLETED, S.FAILED):
            lines.append(f'{METRIC_RUNS}{{status="{s}"}} {stats["by_status"].get(s, 0)}')
        lines += [f"# HELP {METRIC_DURATION} 번들별 최근 완료 검증의 소요 시간(초)", f"# TYPE {METRIC_DURATION} gauge"]
        for bundle_id, seconds in sorted(stats["duration_seconds"].items()):
            lines.append(f'{METRIC_DURATION}{{bundle_id="{_label(bundle_id)}"}} {seconds:.3f}')
        return "\n".join(lines) + "\n"

    return app


app = create_app()
