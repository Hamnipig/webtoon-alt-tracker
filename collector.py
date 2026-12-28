"""
collector.py — 대체데이터 수집기 (GitHub Actions 주간 크론에서 실행)

  python collector.py                      # 활성화된 전 종목, 전 소스
  python collector.py --company enkeyax    # 특정 종목만
  python collector.py --only naver,dart    # 특정 소스만

설계 원칙
  - 소스마다 run_source()로 감싸서, 한 소스가 실패해도 나머지는 계속 진행합니다.
  - 결과는 run_log 테이블에 OK / FAILED / CONFIG_REQUIRED / MANUAL_REQUIRED로 남습니다.
    대시보드의 '데이터 상태' 표가 이 값을 그대로 보여줍니다.
  - 수치를 추정하거나 과거 값으로 채우지 않습니다. 못 가져오면 비워두고 상태만 기록합니다.
  - 외부 요청 사이에는 request_sleep_sec만큼 쉽니다.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
import traceback
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import numpy as np
import requests
import yaml

import db

ROOT = Path(__file__).parent
UA = "Mozilla/5.0 (compatible; alt-data-research-bot/1.0; +https://github.com/)"


# -----------------------------------------------------------------------------
# 공통 유틸
# -----------------------------------------------------------------------------
class Ctx:
    """수집 실행 중 공유되는 상태 (설정, DB 연결, HTTP 세션)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.con = db.connect(str(ROOT / cfg["db_path"]))
        self.sleep = cfg.get("request_sleep_sec", 1.5)
        self.timeout = cfg.get("http_timeout_sec", 20)
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.today = date.today()
        # Google Trends 차단기: 종목을 넘어 한 실행 전체에서 공유
        self.gt_breaker = {"open": False, "consecutive_429": 0, "attempts_429": 0}

    def get(self, url, **kw):
        time.sleep(self.sleep)                      # 요청 간격 준수
        kw.setdefault("timeout", self.timeout)
        return self.s.get(url, **kw)

    def post(self, url, **kw):
        time.sleep(self.sleep)
        kw.setdefault("timeout", self.timeout)
        return self.s.post(url, **kw)


class ConfigRequired(Exception):
    """설정/키가 없어 실행할 수 없음 (실패가 아니라 '사람이 할 일'로 표시)."""


class ManualRequired(Exception):
    """수동 입력이 필요함."""


class Skipped(Exception):
    """할 일이 없어 건너뜀 (예: 이번 주 이미 수집 완료). 실패 아님."""


class Paused(Exception):
    """연속 실패로 일정 기간 요청을 멈춤. 대시보드 '수집' 경고에 표시된다."""


def run_source(ctx, company, source, fn, *args):
    """소스 하나를 실행하고 결과를 run_log에 남긴다. 예외는 절대 밖으로 던지지 않는다."""
    try:
        n = fn(ctx, company, *args) or 0
        db.log_run(ctx.con, company, source, "OK", n)
        print(f"  [OK]   {source:<16} rows={n}")
    except ConfigRequired as e:
        db.log_run(ctx.con, company, source, "CONFIG_REQUIRED", 0, str(e))
        print(f"  [CFG]  {source:<16} {e}")
    except ManualRequired as e:
        db.log_run(ctx.con, company, source, "MANUAL_REQUIRED", 0, str(e))
        print(f"  [MAN]  {source:<16} {e}")
    except Skipped as e:
        db.log_run(ctx.con, company, source, "SKIPPED", 0, str(e))
        print(f"  [SKIP] {source:<16} {e}")
    except Paused as e:
        db.log_run(ctx.con, company, source, "PAUSED", 0, str(e))
        print(f"  [PAUSE]{source:<16} {e}")
    except Exception as e:  # noqa: BLE001 - 파이프라인 보호가 목적
        db.log_run(ctx.con, company, source, "FAILED", 0, f"{type(e).__name__}: {e}")
        print(f"  [FAIL] {source:<16} {type(e).__name__}: {e}")
        traceback.print_exc(limit=1)


def week_start(d: date) -> str:
    """주 단위 키는 월요일 날짜로 통일."""
    return (d - timedelta(days=d.weekday())).isoformat()


# -----------------------------------------------------------------------------
# 1) 네이버 데이터랩 (국내 검색량, 공식 API)
# -----------------------------------------------------------------------------
def collect_naver(ctx, company, ccfg):
    cid, csec = os.getenv("NAVER_CLIENT_ID"), os.getenv("NAVER_CLIENT_SECRET")
    if not (cid and csec):
        raise ConfigRequired("NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 환경변수 없음")
    nd = ccfg.get("naver_datalab", {})
    groups = (nd.get("groups", []) + nd.get("peer_groups", []))[:5]   # API 제한: 요청당 5그룹
    body = {
        # 데이터랩 지수는 '요청 구간 내 최댓값=100'으로 정규화된다.
        # 매번 백필 시작일부터 전체 구간을 다시 받아 덮어써야 스케일이 일관된다.
        "startDate": ctx.cfg.get("backfill_start", "2022-01-01"),
        "endDate": ctx.today.isoformat(),
        "timeUnit": "week",
        "keywordGroups": [{"groupName": g["name"], "keywords": g["keywords"][:20]} for g in groups],
    }
    # 2026-07-31부터 신규 키는 NAVER API HUB(네이버 클라우드)에서만 발급 → 호스트·헤더가 다름.
    # 기존 developers.naver.com 키는 NAVER_API_MODE=legacy 로 사용 (2027-06-30까지)
    nav = ctx.cfg.get("naver_api", {})
    if os.getenv("NAVER_API_MODE", nav.get("mode", "hub")) == "legacy":
        url = nav.get("legacy_url", "https://openapi.naver.com/v1/datalab/search")
        hdr = {"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": csec}
    else:
        url = nav.get("hub_url", "https://naverapihub.apigw.ntruss.com/search-trend/v1/search")
        hdr = {"X-NCP-APIGW-API-KEY-ID": cid, "X-NCP-APIGW-API-KEY": csec}
    hdr["Content-Type"] = "application/json"
    r = ctx.post(url, headers=hdr, data=json.dumps(body, ensure_ascii=False).encode("utf-8"))
    if r.status_code in (401, 403, 404):
        raise RuntimeError(f"HTTP {r.status_code} @ {url} — 키 종류(hub/legacy)와 엔드포인트, "
                           f"애플리케이션에서 '검색어 트렌드' API 선택 여부 확인: {r.text[:200]}")
    r.raise_for_status()
    rows = []
    for res in r.json().get("results", []):
        for p in res.get("data", []):
            d = date.fromisoformat(p["period"])
            if d + timedelta(days=6) >= ctx.today:      # 아직 끝나지 않은 주는 저장하지 않음 (부분 집계로 급락처럼 보임)
                continue
            rows.append(dict(company=company, source="naver_datalab", metric="search_index",
                             entity=res["title"], geo="KR", period_type="W",
                             period=week_start(d), value=float(p["ratio"]), unit="index(0-100)"))
    # 이번 요청 구간 밖의 과거 값이 남아 스케일이 섞이지 않도록 기존 값 삭제 후 저장
    ctx.con.execute("DELETE FROM metrics WHERE company=? AND source='naver_datalab'", (company,))
    return db.upsert_metrics(ctx.con, rows)


# -----------------------------------------------------------------------------
# 2) Google Trends (해외 보조 지표, 실패 허용)
# -----------------------------------------------------------------------------
GT_POLICY_DEFAULT = dict(
    max_attempts_per_geo=3,          # 429일 때만 재시도 (첫 시도 포함 횟수)
    backoff_sec=[60, 180],           # 재시도 전 대기 (초). 시도 횟수-1 개 사용
    breaker_consecutive_429=4,       # 한 실행 안에서 429가 연속 n회 → 이번 실행의 나머지 GT 요청 전부 중단
    stop_after_failed_runs=3,        # 종목별로 '전 국가 실패'한 날(같은 날 재실행은 1일)이 연속 n일 → cooldown_days 동안 GT 요청 안 함
    cooldown_days=14,
    skip_if_done_this_week=True,     # 이번 주(월요일 기준)에 이미 받은 국가는 다시 요청 안 함 (백업 크론·push 재실행 대비)
)


def _is_429(e):
    if type(e).__name__ == "TooManyRequestsError":
        return True
    resp = getattr(e, "response", None)
    return getattr(resp, "status_code", None) == 429


def _parse_failed_geos(msg):
    return {part.split(":")[0].strip() for part in (msg or "").split(";") if ":" in part}


def _gt_done_geos_this_week(ctx, company, geos):
    """이번 주 OK 실행에서 실제로 받은 국가 집합 (같은 실행의 partial 실패 국가는 제외)."""
    since = week_start(ctx.today) + "T00:00:00Z"
    logs = ctx.con.execute(
        "SELECT run_at, source, status, message FROM run_log WHERE company=? AND run_at>=? "
        "AND source IN ('google_trends','google_trends_partial') ORDER BY run_at", (company, since)).fetchall()
    partial = [(datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ"), m) for t, s, st, m in logs
               if s == "google_trends_partial" and st == "FAILED"]
    done = set()
    for t, s, st, m in logs:
        if s != "google_trends" or st != "OK":
            continue
        tt = datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ")
        failed = set()
        for pt, pm in partial:                      # 같은 실행의 partial 기록은 몇 초 이내에 남음
            if abs((pt - tt).total_seconds()) <= 120:
                failed |= _parse_failed_geos(pm)
        done |= set(geos) - failed
    return done


def _gt_paused_until(ctx, company, pol):
    """최근 '실제 시도한 날'(SKIPPED/PAUSED 제외)이 연속 n일 모두 FAILED면 마지막 실패일 + cooldown 날짜를 돌려준다.
    같은 날 재실행 여러 번은 하루로 친다 — 수동 재실행 몇 번으로 2주간 멈추지 않도록."""
    n = int(pol["stop_after_failed_runs"])
    if n <= 0:
        return None
    rows = ctx.con.execute(
        "SELECT substr(run_at,1,10) AS d, SUM(status!='FAILED') FROM run_log WHERE company=? AND source='google_trends' "
        "AND status NOT IN ('SKIPPED','PAUSED') GROUP BY d ORDER BY d DESC LIMIT ?", (company, n)).fetchall()
    if len(rows) < n or any(ok for _, ok in rows):
        return None
    until = date.fromisoformat(rows[0][0]) + timedelta(days=int(pol["cooldown_days"]))
    return until if ctx.today < until else None


def collect_gtrends(ctx, company, ccfg):
    gt = ccfg.get("google_trends") or {}
    if not gt.get("keywords"):
        raise ConfigRequired("google_trends.keywords 비어 있음")
    pol = {**GT_POLICY_DEFAULT, **(ctx.cfg.get("google_trends_policy") or {})}
    geos = list(gt.get("geos", []))

    # (1) 연속 실패로 일시 중단 중이면 요청하지 않음
    until = _gt_paused_until(ctx, company, pol)
    if until:
        raise Paused(f"전 국가 실패 {pol['stop_after_failed_runs']}일(수집일) 연속 → {until.isoformat()}까지 요청 중단 "
                     f"(재개하려면 config.yaml google_trends_policy.stop_after_failed_runs: 0)")
    # (2) 이번 주에 이미 받은 국가는 건너뜀
    if pol["skip_if_done_this_week"]:
        done = _gt_done_geos_this_week(ctx, company, geos)
        todo = [g for g in geos if g not in done]
        if not todo:
            raise Skipped(f"이번 주 전 국가 수집 완료 ({', '.join(geos)})")
    else:
        todo = geos
    # (3) 이번 실행에서 이미 차단기가 열렸으면 요청하지 않음
    br = ctx.gt_breaker
    if br["open"]:
        raise RuntimeError(f"이번 실행 중단(429 연속 {br['consecutive_429']}회) — 미수집: {', '.join(todo)}")

    try:
        from pytrends.request import TrendReq   # 2025-04 아카이브된 비공식 라이브러리
    except ImportError as e:
        raise ConfigRequired("pytrends 미설치") from e
    new_client = lambda: TrendReq(hl="en-US", tz=0, timeout=(10, 25))
    py = new_client()
    rows, errors = [], []
    backoff = list(pol["backoff_sec"])
    for gi, geo in enumerate(todo):
        if br["open"]:
            errors.extend(f"{g}: CircuitOpen" for g in todo[gi:])
            break
        for attempt in range(1, int(pol["max_attempts_per_geo"]) + 1):
            try:
                time.sleep(max(ctx.sleep, 6))       # 429 회피용 기본 간격
                py.build_payload(gt["keywords"][:5], timeframe="today 5-y", geo=geo)
                df = py.interest_over_time()
                br["consecutive_429"] = 0
                if df.empty:
                    errors.append(f"{geo}: empty"); break
                for ts, rec in df.iterrows():
                    if rec.get("isPartial"):        # 진행 중인 주는 저장하지 않음
                        continue
                    for kw in gt["keywords"][:5]:
                        rows.append(dict(company=company, source="google_trends", metric="search_index",
                                         entity=kw, geo=geo, period_type="W",
                                         period=week_start(ts.date()), value=float(rec[kw]), unit="index(0-100)"))
                break
            except Exception as e:  # noqa: BLE001
                if not _is_429(e):
                    errors.append(f"{geo}: {type(e).__name__}"); break
                br["consecutive_429"] += 1
                br["attempts_429"] += 1
                if br["consecutive_429"] >= int(pol["breaker_consecutive_429"]):
                    br["open"] = True
                    print(f"    google_trends: 429 연속 {br['consecutive_429']}회 → 이번 실행의 나머지 GT 요청 중단")
                if br["open"] or attempt >= int(pol["max_attempts_per_geo"]):
                    errors.append(f"{geo}: TooManyRequestsError(x{attempt})"); break
                wait = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 60
                print(f"    google_trends {geo}: 429 → {wait}s 후 재시도 ({attempt + 1}/{pol['max_attempts_per_geo']})")
                time.sleep(wait)
                py = new_client()                   # 쿠키 새로 받기
    skipped_note = f" (이번 주 완료분 건너뜀: {', '.join(g for g in geos if g not in todo)})" if len(todo) < len(geos) else ""
    if not rows and len(todo) < len(geos):
        # 이번 주 일부 국가는 이미 확보 → 전체 실패로 치지 않고 부분 실패로 기록 (연속 실패 카운트에서 제외)
        db.log_run(ctx.con, company, "google_trends_partial", "FAILED", 0, "; ".join(errors) + skipped_note)
        return 0
    if not rows:
        raise RuntimeError("; ".join(errors) if errors else "no data")
    n = db.upsert_metrics(ctx.con, rows)
    if errors:
        db.log_run(ctx.con, company, "google_trends_partial", "FAILED", 0, "; ".join(errors))
    elif len(todo) < len(geos):
        # 앞선 실행의 부분 실패를 이번에 보완 → 대시보드 상태도 정상으로 갱신
        db.log_run(ctx.con, company, "google_trends_partial", "OK", 0, f"보완 수집: {', '.join(todo)}")
    return n


# -----------------------------------------------------------------------------
# 3) 환율 (yfinance 우선, Frankfurter(ECB) 대체)
# -----------------------------------------------------------------------------
def collect_fx(ctx, company, ccfg):
    pairs = ccfg.get("fx_pairs", [])
    rows, errors = [], []
    for pair in pairs:
        base, quote = pair[:3], pair[3:]
        got = False
        try:
            import yfinance as yf
            df = yf.download(f"{base}{quote}=X", period="5y", interval="1d",
                             progress=False, auto_adjust=False)
            if not df.empty:
                close = df["Close"].squeeze()
                for ts, v in close.dropna().items():
                    rows.append(dict(company=company, source="fx", metric="close", entity=pair,
                                     period_type="D", period=ts.date().isoformat(),
                                     value=float(v), unit=f"{quote} per {base}"))
                got = True
        except Exception as e:  # noqa: BLE001
            errors.append(f"{pair} yfinance {type(e).__name__}")
        if not got and base != "TWD":               # ECB 기준환율에는 TWD가 없음
            try:
                start = (ctx.today - timedelta(days=365 * 5)).isoformat()
                r = ctx.get(f"https://api.frankfurter.app/{start}..", params={"from": base, "to": quote})
                r.raise_for_status()
                for d, v in r.json()["rates"].items():
                    rows.append(dict(company=company, source="fx", metric="close", entity=pair,
                                     period_type="D", period=d, value=float(v[quote]),
                                     unit=f"{quote} per {base}"))
                got = True
            except Exception as e:  # noqa: BLE001
                errors.append(f"{pair} frankfurter {type(e).__name__}")
        if not got:
            errors.append(f"{pair}: 실패")
    if not rows:
        raise RuntimeError("; ".join(errors))
    return db.upsert_metrics(ctx.con, rows)


# -----------------------------------------------------------------------------
# 4) Tranco 도메인 순위 (무료·일간, 트래픽 보조 지표)
# -----------------------------------------------------------------------------
def collect_tranco(ctx, company, ccfg):
    rows, missing = [], []
    for d in ccfg.get("domains", []):
        dom = d["domain"]
        try:
            r = ctx.get(f"https://tranco-list.eu/api/ranks/domain/{dom}")
            r.raise_for_status()
            ranks = r.json().get("ranks", [])
            if not ranks:
                missing.append(dom)                 # 상위 100만 밖 → 값 없음(0으로 채우지 않음)
            for it in ranks:
                rows.append(dict(company=company, source="tranco", metric="rank", entity=dom,
                                 period_type="D", period=it["date"], value=float(it["rank"]), unit="rank"))
        except Exception as e:  # noqa: BLE001
            missing.append(f"{dom}({type(e).__name__})")
    if not rows and any("(" in m for m in missing):
        raise RuntimeError("전 도메인 조회 실패: " + ", ".join(missing))
    if missing:
        db.log_run(ctx.con, company, "tranco_missing", "SKIPPED", 0, "순위 없음: " + ", ".join(missing))
    return db.upsert_metrics(ctx.con, rows) if rows else 0


# -----------------------------------------------------------------------------
# 5) OpenDART 재무 (분기 단독 매출·영업이익·순이익)
# -----------------------------------------------------------------------------
REPRT = {"11013": 1, "11012": 2, "11014": 3, "11011": 4}   # 1Q, 반기, 3Q, 사업보고서
ACCOUNTS = {
    "revenue": (["ifrs-full_Revenue", "ifrs_Revenue"], ["매출액", "수익(매출액)", "영업수익", "매출"]),
    "operating_income": (["dart_OperatingIncomeLoss"], ["영업이익", "영업이익(손실)", "영업손실"]),
    "net_income": (["ifrs-full_ProfitLoss", "ifrs_ProfitLoss"], ["당기순이익", "당기순이익(손실)", "분기순이익", "반기순이익"]),
}


def _num(s):
    if s in (None, "", "-"):
        return None
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def dart_corp_code(ctx, stock_code):
    """종목코드 → DART 고유번호. corpCode.xml을 내려받아 캐시."""
    cache = ROOT / "data" / "corp_codes.json"
    if cache.exists():
        m = json.loads(cache.read_text(encoding="utf-8"))
        if stock_code in m:
            return m[stock_code]
    key = os.getenv("DART_API_KEY")
    r = ctx.get("https://opendart.fss.or.kr/api/corpCode.xml", params={"crtfc_key": key}, timeout=60)
    r.raise_for_status()
    from xml.etree import ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        root = ET.fromstring(z.read(z.namelist()[0]))
    m = {}
    for el in root.iter("list"):
        sc = (el.findtext("stock_code") or "").strip()
        if sc:
            m[sc] = el.findtext("corp_code")
    cache.write_text(json.dumps(m), encoding="utf-8")
    return m[stock_code]


def _pick(items, ids, names):
    for it in items:
        if it.get("sj_div") not in ("IS", "CIS"):
            continue
        if it.get("account_id") in ids or it.get("account_nm", "").replace(" ", "") in names:
            return it
    return None


def collect_dart_fin(ctx, company, stock_code, start_year=2022):
    key = os.getenv("DART_API_KEY")
    if not key:
        raise ConfigRequired("DART_API_KEY 환경변수 없음")
    corp = dart_corp_code(ctx, stock_code)
    out = []
    for y in range(start_year, ctx.today.year + 1):
        cum = {}   # 분기 → 계정 → 누적값
        for rc, q in REPRT.items():
            if date(y, 3 * q, 1) > ctx.today:       # 아직 끝나지 않은 분기는 요청 안 함
                continue
            items = None
            for fs in ("CFS", "OFS"):               # 연결 없으면 별도
                r = ctx.get("https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json",
                            params={"crtfc_key": key, "corp_code": corp, "bsns_year": y,
                                    "reprt_code": rc, "fs_div": fs})
                js = r.json()
                if js.get("status") == "000":
                    items = js["list"]; break
            if not items:
                continue                            # 미공시(아직 제출 전) → 건너뜀
            rcept = items[0].get("rcept_no")
            for acc, (ids, names) in ACCOUNTS.items():
                it = _pick(items, ids, [n.replace(" ", "") for n in names])
                if not it:
                    continue
                three_m = _num(it.get("thstrm_amount"))       # 1Q·반기·3Q: 당분기(3개월), 사업: 연간
                accum = _num(it.get("thstrm_add_amount"))     # 반기·3Q: 누적
                cum.setdefault(q, {})[acc] = (three_m, accum, rcept)
        # 분기 단독값 만들기
        for q, accs in cum.items():
            for acc, (three_m, accum, rcept) in accs.items():
                val, basis = three_m, "reported"
                if q == 4:   # 4분기 = 연간 − 3분기 누적
                    q3 = cum.get(3, {}).get(acc)
                    if not q3 or q3[1] is None or three_m is None:
                        continue
                    val, basis = three_m - q3[1], "derived(annual-3Q_cum)"
                if val is None:
                    continue
                out.append(dict(company=company, stock_code=stock_code, quarter=f"{y}Q{q}",
                                account=acc, scope="CFS", value=val, basis=basis, rcept_no=rcept))
    return db.upsert_financials(ctx.con, out)


DOM_KEYS = ("국내", "한국", "대한민국", "내수")
TOTAL_KEYS = ("합계", "합 계", "합  계", "계", "총계", "소계")
OVS_HINT = ("해외", "수출", "미국", "북미", "일본", "대만", "중국", "유럽", "프랑스", "아시아", "기타")


def _is_cur(label):
    return bool(re.match(r"^당(분기|반기|기)", label.replace(" ", "")))


def parse_region_table(rows):
    """지역별 매출 표에서 '당기(누적)' 국내·해외 값을 뽑는다. 두 방향 모두 지원.
      가로형: 헤더 = 구분|국내|(미국|일본|...|해외)|합계,  행 = 당분기/전분기
      세로형: 헤더 = 구분|당분기|전분기,                    행 = 국내/미국/일본/.../합계
    해외 = (국내 아닌 지역 열/행 합). '해외' 소계와 개별 국가가 같이 있으면 '해외' 소계만 사용."""
    if len(rows) < 2:
        return None
    head = [c.replace(" ", "") for c in rows[0]]
    def split(labels, vals):
        dom, ovs_parts, ovs_total = None, [], None
        for lab, v in zip(labels, vals):
            if v is None or not lab:
                continue
            l = lab.replace(" ", "")
            if any(k.replace(" ", "") == l for k in TOTAL_KEYS) or l.startswith("합계"):
                continue
            if any(k in l for k in DOM_KEYS):
                dom = v
            elif l.startswith("해외") or l == "수출":
                ovs_total = v
            elif any(k in l for k in OVS_HINT):
                ovs_parts.append(v)
        ovs = ovs_total if ovs_total is not None else (sum(ovs_parts) if ovs_parts else None)
        return {"domestic": dom, "overseas": ovs} if dom is not None and ovs is not None else None
    # 가로형
    if any(any(k in h for k in DOM_KEYS) for h in head) and any(any(k in h for k in OVS_HINT) for h in head):
        cur = next((r_ for r_ in rows[1:] if r_ and _is_cur(r_[0])), None)
        prv = next((r_ for r_ in rows[1:] if r_ and r_[0].replace(" ", "").startswith("전")), None)
        if cur is None:
            return None
        out = split(head[1:], [_num(c) for c in cur[1:]])
        if out and prv:
            p = split(head[1:], [_num(c) for c in prv[1:]])
            if p:
                out.update(prev_domestic=p["domestic"], prev_overseas=p["overseas"])
        return out
    # 세로형
    cur_col = next((i for i, h in enumerate(head) if _is_cur(h)), None)
    if cur_col is not None:
        labels = [r_[0] for r_ in rows[1:] if r_]
        if any(any(k in l for k in DOM_KEYS) for l in labels):
            vals = [_num(r_[cur_col]) if len(r_) > cur_col else None for r_ in rows[1:] if r_]
            return split(labels, vals)
    return None


def parse_segment_region(rows):
    """'사업부문 | 매출유형 | 국내/해외 | 당기(누적) | 전기' 형태 (키다리·엔키AX 사업의 내용 표).
    국내(내수)·해외(국외·수출) 라벨 바로 뒤 첫 숫자 = 당기 누적. 부문별로 합산한다."""
    if len(rows) < 3 or not any(r_ and r_[0].replace(" ", "").startswith("합계") for r_ in rows):
        return None
    head = " ".join(rows[0][:5]).replace(" ", "")
    if not re.search(r"당(분기|반기|기)|제\d+기", head):
        return None
    dom, ovs, hits = 0.0, 0.0, 0
    pdom, povs = 0.0, 0.0                          # 전년 동기 누적(같은 보고서 기준) — 재분류 탐지용
    for r_ in rows[1:]:
        if r_ and re.match(r"^(합계|총계|계)$", r_[0].replace(" ", "")):
            break                                   # 합계 블록(이후 행 포함)은 부문 합과 중복
        cells = [c.replace(" ", "").lstrip("-") for c in r_]
        for i, c in enumerate(cells):
            if c in ("국내", "내수") or c in ("해외", "국외", "수출"):
                raw = r_[i + 1:]
                vals = [0.0 if x.strip() in ("-", "") else _num(x) for x in raw[:2]]
                v = vals[0] if vals else None
                pv = vals[1] if len(vals) > 1 else None
                if v is not None:
                    if c in ("국내", "내수"):
                        dom += v; pdom += pv or 0
                    else:
                        ovs += v; povs += pv or 0
                    hits += 1
                break
    if hits >= 2 and dom + ovs > 0:
        return {"domestic": dom, "overseas": ovs, "prev_domestic": pdom, "prev_overseas": povs}
    return None


def collect_dart_docs(ctx, company, stock_code, ccfg):
    """정기보고서 원문 주석에서 ① 국내/해외 매출(연결, 누적) ② 판관비 중 지급수수료·광고선전비(연결, 누적)를
    자동 파싱해 '분기 단독'값으로 변환·저장한다. 후보 표 전체는 data/review/*.md 로도 남겨 사람이 검증할 수 있게 한다.

    검증된 구조 (엔키AX 2026 반기·3분기 보고서):
      - '구분 | 국내 | 해외 | 합계' 표의 '당분기/당반기/당기' 행 = 연초부터 누적, 첫 번째 표 = 연결, 두 번째 = 별도
      - 판관비 표 '3개월 | 누적' 열 구조, 첫 번째 표 = 연결
      - 단위는 보고서마다 다를 수 있어 DART 누적 매출과 비교해 원/천원을 자동 판별한다."""
    key = os.getenv("DART_API_KEY")
    if not key:
        raise ConfigRequired("DART_API_KEY 환경변수 없음")
    from bs4 import BeautifulSoup
    corp = dart_corp_code(ctx, stock_code)
    reports = []
    for page in (1, 2):
        r = ctx.get("https://opendart.fss.or.kr/api/list.json",
                    params={"crtfc_key": key, "corp_code": corp, "pblntf_ty": "A", "page_no": page,
                            "bgn_de": ctx.cfg.get("backfill_start", "2022-01-01").replace("-", ""), "page_count": 100})
        reports += [x for x in r.json().get("list", []) if re.search("분기보고서|반기보고서|사업보고서", x["report_nm"])]
    # 같은 기간의 정정보고서가 있으면 최신 접수분만
    by_period = {}
    for rep in sorted(reports, key=lambda x: x["rcept_no"]):
        m = re.search(r"\((\d{4})\.(\d{2})\)", rep["report_nm"])
        if m:
            by_period[(int(m.group(1)), int(m.group(2)) // 3)] = rep
    review_dir = ROOT / "data" / "review"; review_dir.mkdir(parents=True, exist_ok=True)
    kw = ccfg.get("dart", {})
    seg_kw, cost_kw = kw.get("segment_keywords", []), kw.get("cost_keywords", [])
    parsed_cache = ROOT / "data" / "dart_parsed.json"
    cache = json.loads(parsed_cache.read_text(encoding="utf-8")) if parsed_cache.exists() else {}

    for (y, q), rep in sorted(by_period.items()):
        ck = f"{company}|{rep['rcept_no']}"
        if ck in cache and cache[ck].get("region") is not None and cache[ck].get("v", 1) >= 3:
            continue                                # 지역 매출 파싱 실패분·구버전 파싱은 다시 시도
        z = ctx.get("https://opendart.fss.or.kr/api/document.xml",
                    params={"crtfc_key": key, "rcept_no": rep["rcept_no"]}, timeout=90)
        with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
            xml = max((zf.read(nm) for nm in zf.namelist()), key=len).decode("utf-8", "ignore")
        soup = BeautifulSoup(xml, "lxml")
        lines, region, costs, seg_fallback = [f"# {rep['report_nm']} ({rep['rcept_no']})", ""], None, {}, None
        for t in soup.find_all("table"):
            rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th", "te", "tu"])]
                    for tr in t.find_all("tr")]
            rows = [r_ for r_ in rows if r_]
            txt = " ".join(" ".join(r_) for r_ in rows)
            hit_seg = sum(k in txt for k in seg_kw) >= 2
            hit_cost = any(k in txt for k in cost_kw)
            if not (hit_seg or hit_cost) or not re.search(r"\d{1,3}(,\d{3})+", txt):
                continue
            # ① 지역 표: 헤더에 국내·해외, '당' 으로 시작하는 행 (첫 번째 = 연결)
            # 우선순위: 주석의 명시적 지역별 매출 표(지리 기준) → 없을 때만 '사업의 내용' 부문×국내/해외 표
            if region is None:
                region = parse_region_table(rows)
            if seg_fallback is None:
                seg_fallback = parse_segment_region(rows)
            # ② 판관비 표 (첫 번째 = 연결): '누적' 열이 있으면 누적값, 없으면 첫 숫자(1Q·연간)
            if hit_cost and not costs and "급여" in txt:
                has_cum = any("누적" in " ".join(r_) for r_ in rows[:3])
                for r_ in rows:
                    name = r_[0].replace(" ", "")
                    if name in cost_kw:
                        nums = [_num(c) for c in r_[1:]]
                        nums = [v for v in nums if v is not None]
                        if nums:
                            costs[name] = nums[1] if (has_cum and len(nums) >= 2) else nums[0]
            lines.append(f"## {'부문/지역' if hit_seg else '비용'} 후보 표")
            lines += ["| " + " | ".join(r_) + " |" for r_ in rows[:40]] + [""]
        region = region or seg_fallback
        (review_dir / f"{company}_{rep['rcept_no']}.md").write_text("\n".join(lines), encoding="utf-8")
        cache[ck] = {"year": y, "q": q, "region": region, "costs": costs, "report": rep["report_nm"], "v": 3}
    parsed_cache.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")

    # 누적 → 분기 단독 변환 + 단위 판별
    rev_q = dict(ctx.con.execute("SELECT quarter, value FROM financials WHERE company=? AND scope='CFS' "
                                 "AND account='revenue'", (company,)).fetchall())
    ytd = {(v["year"], v["q"]): v for k, v in cache.items()
           if k.startswith(company + "|") and v.get("region") is not None}
    def restated(y, q):
        """이 보고서의 '전년 동기 누적'이 1년 전 보고서의 '당기 누적'과 3% 넘게 다르면 지역 분류가 바뀐 것."""
        v, old = ytd.get((y, q)), ytd.get((y - 1, q))
        if not v or not old or v["region"].get("prev_domestic") is None:
            return False
        pd_, po = v["region"].get("prev_domestic"), v["region"].get("prev_overseas")
        od, oo = old["region"]["domestic"], old["region"]["overseas"]
        if pd_ is None or po is None or not (od + oo):
            return False
        same_total = abs((pd_ + po) / (od + oo) - 1) < 0.03      # 합계는 같고
        moved = od and abs(pd_ / od - 1) > 0.10                    # 국내/해외 구성만 10% 넘게 바뀜 = 재분류
        return bool(same_total and moved)

    out = []
    for (y, q), v in sorted(ytd.items()):
        prev = ytd.get((y, q - 1)) if q > 1 else None
        if q > 1 and prev is None:
            continue                                # 직전 누적이 없으면 단독값 산출 불가
        cum_rev = sum(rev_q.get(f"{y}Q{k}", 0) for k in range(1, q + 1))
        raw_sum = v["region"]["domestic"] + v["region"]["overseas"]
        unit = min((1, 1000, 1_000_000), key=lambda u: abs(raw_sum * u - cum_rev)) if cum_rev else 1000
        check = abs(raw_sum * unit / cum_rev - 1) if cum_rev else None
        flags = []
        if check is not None and check > 0.02:
            flags.append(f"매출합 오차 {check:.0%}")
        if q > 1 and restated(y, q) != restated(y, q - 1):
            flags.append("보고서 간 지역 분류 변경 의심")
        basis = "parsed(YTD diff" + (f", 매출합 오차 {check:.1%}" if check is not None else "") + ")"
        if flags:
            basis = "⚠ " + " / ".join(flags) + " · " + basis
        for acc in ("domestic", "overseas"):
            val = (v["region"][acc] - (prev["region"][acc] if prev else 0)) * unit
            out.append(dict(company=company, stock_code=stock_code, quarter=f"{y}Q{q}", account=acc,
                            scope="REGION", value=val, basis=basis))
        # 비용표 단위는 매출 표와 다를 수 있음 → 누적 매출 대비 비율이 0.1%~150%가 되는 단위 선택
        cost_unit = unit
        if v["costs"] and cum_rev:
            ref = max(v["costs"].values())
            ok = [u for u in (1000, 1, 1_000_000) if 0.001 <= ref * u / cum_rev <= 1.5]
            cost_unit = ok[0] if ok else None
        for acc, cum in v["costs"].items():
            if cost_unit is None:
                break
            if q > 1 and acc not in (prev or {}).get("costs", {}):
                continue                            # 직전 누적이 없으면 누적값이 그대로 들어가므로 제외
            pc = prev["costs"][acc] if q > 1 else 0
            out.append(dict(company=company, stock_code=stock_code, quarter=f"{y}Q{q}", account=acc,
                            scope="COST", value=(cum - pc) * cost_unit, basis="parsed(YTD diff)"))
    # 이전 실행에서 잘못 들어간 비용 행 정리 후 저장
    ctx.con.execute("DELETE FROM financials WHERE company=? AND scope='COST'", (company,))
    return db.upsert_financials(ctx.con, out) if out else 0


# -----------------------------------------------------------------------------
# 6) 공개 페이지 변경 감시 → 이벤트(무료 프로모션·신작·출시) 감지
# -----------------------------------------------------------------------------
TAG_RULES = {
    "free_promo": ["무료", "free", "0코인", "코인 지급", "코인지급", "포인트", "할인", "세일", "sale",
                   "페이백", "증정", "無料", "セール", "割引", "プレゼント"],
    "new_title": ["신작", "독점", "런칭", "연재 시작", "오픈", "新作", "独占", "配信開始", "新連載"],
    "launch": ["출시", "사전등록", "사전 등록", "事前登録", "リリース", "正式サービス"],
    "chat": ["챗", "채팅", "캐릭터", "チャット", "キャラ"],
}


def tag_text(t: str):
    low = t.lower()
    return [tag for tag, kws in TAG_RULES.items() if any(k.lower() in low for k in kws)]


def collect_pages(ctx, company, ccfg):
    from bs4 import BeautifulSoup
    pages = ccfg.get("page_watch", [])
    if not pages:
        raise ConfigRequired("page_watch 비어 있음")
    snap_dir = ROOT / "data" / "snapshots"
    total_new, failures = 0, []
    wk = week_start(ctx.today)
    for p in pages:
        try:
            r = ctx.get(p["url"])
            if r.status_code != 200:
                failures.append(f"{p['id']}:HTTP{r.status_code}"); continue
            soup = BeautifulSoup(r.text, "lxml")
            links = {}
            for a in soup.find_all("a"):
                text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
                href = a.get("href") or ""
                if 2 <= len(text) <= 120 and not href.startswith("javascript"):
                    links[urljoin(p["url"], href)] = text
            if len(links) < 3:
                # 성인인증/로그인 벽 또는 JS 렌더링 페이지일 가능성
                failures.append(f"{p['id']}:링크 {len(links)}개(인증벽/JS 렌더링 의심)")
            content_hash = hashlib.sha256(json.dumps(sorted(links.items())).encode()).hexdigest()[:16]
            prev = ctx.con.execute(
                "SELECT links_json FROM snapshots WHERE company=? AND page_id=? ORDER BY taken_on DESC LIMIT 1",
                (company, p["id"])).fetchone()
            prev_links = json.loads(prev[0]) if prev else None
            ctx.con.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?)",
                            (company, p["id"], ctx.today.isoformat(), content_hash,
                             json.dumps(links, ensure_ascii=False)))
            (snap_dir / f"{company}_{p['id']}_{ctx.today.isoformat()}.json").write_text(
                json.dumps(links, ensure_ascii=False, indent=1), encoding="utf-8")
            if prev_links is None:
                continue                            # 첫 실행은 기준선만 저장 (전부 '신규'로 잡지 않음)
            counts = {"new_items": 0, "free_promo": 0, "new_title": 0, "launch": 0}
            for url, text in links.items():
                if url in prev_links:
                    continue
                tags = tag_text(text)
                ev_id = hashlib.sha1(f"{company}|{url}|{text}".encode()).hexdigest()[:16]
                if db.insert_event(ctx.con, dict(event_id=ev_id, company=company,
                                                 detected_on=ctx.today.isoformat(), page_id=p["id"],
                                                 region=p.get("region"), title=text, url=url, tags=tags)):
                    counts["new_items"] += 1; total_new += 1
                    for t in tags:
                        if t in counts:
                            counts[t] += 1
            db.upsert_metrics(ctx.con, [dict(company=company, source="page_watch", metric=m, entity=p["id"],
                                             geo=p.get("region", ""), period_type="W", period=wk,
                                             value=float(v), unit="count") for m, v in counts.items()])
        except Exception as e:  # noqa: BLE001
            failures.append(f"{p['id']}:{type(e).__name__}")
    if len(failures) >= len(pages):
        raise RuntimeError("; ".join(failures))
    if failures:
        db.log_run(ctx.con, company, "page_watch_issues", "FAILED", 0, "; ".join(failures))
    return total_new


# -----------------------------------------------------------------------------
# 7) 탑툰챗 캐릭터 카탈로그 → IP 출처 비중
# -----------------------------------------------------------------------------
def classify_ip(text, rules):
    low = (text or "").lower()
    for src, kws in rules.items():
        if any(k.lower() in low for k in kws):
            return src
    return "unknown"


def collect_catalog(ctx, company, ccfg):
    from bs4 import BeautifulSoup
    cc = ccfg.get("chat_catalog") or {}
    if not (cc.get("url") and cc.get("item_selector")):
        raise ConfigRequired("chat_catalog.item_selector 미설정 (페이지 구조 확인 필요)")
    r = ctx.get(cc["url"]); r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    items = soup.select(cc["item_selector"])
    if not items:
        raise RuntimeError("selector에 걸리는 항목 0개 (페이지 구조 변경/인증벽)")
    snap = ctx.today.isoformat()
    counts = {}
    for it in items:
        name_el = it.select_one(cc["name_selector"]) if cc.get("name_selector") else it
        origin_el = it.select_one(cc["origin_selector"]) if cc.get("origin_selector") else it
        name = name_el.get_text(" ", strip=True) if name_el else ""
        origin = origin_el.get_text(" ", strip=True) if origin_el else ""
        src = classify_ip(origin + " " + name, cc.get("ip_rules", {}))
        key = hashlib.sha1(name.encode()).hexdigest()[:12]
        ctx.con.execute("INSERT OR REPLACE INTO catalog VALUES (?,?,?,?,?,?)",
                        (company, snap, key, name, origin, src))
        counts[src] = counts.get(src, 0) + 1
    ctx.con.commit()
    total = sum(counts.values())
    rows = [dict(company=company, source="chat_catalog", metric="ip_share", entity=src,
                 period_type="W", period=week_start(ctx.today), value=c / total, unit="share")
            for src, c in counts.items()]
    rows.append(dict(company=company, source="chat_catalog", metric="catalog_size", entity="all",
                     period_type="W", period=week_start(ctx.today), value=float(total), unit="count"))
    return db.upsert_metrics(ctx.con, rows)


# -----------------------------------------------------------------------------
# 7-b) 탑툰챗 공개 지표 (국가별 사이트, 작품·캐릭터 카드의 누적 수치)
#   카드 텍스트 예: "MULTI VOICE 23만 1.4만 여사친은 SOLO", "640만 18만 신아영"
#   m1 = 조회수(눈 아이콘), m2 = 대화 수(말풍선 아이콘) — 2026-11-20 카드 HTML로 확인.
#   대화 수는 메시지 건수가 아니라 대화방(이용자) 수로 추정 (상세 페이지는 로그인 필요라 미확인)
#   주간 증분 = 지난 스냅샷과 '공통 항목'만 비교한 누적값 차이 (신규 항목 진입에 의한 점프 제거)
# -----------------------------------------------------------------------------
NUM_UNITS = {"만": 1e4, "万": 1e4, "萬": 1e4, "천": 1e3, "千": 1e3, "K": 1e3, "k": 1e3,
             "M": 1e6, "억": 1e8, "億": 1e8, "B": 1e9}
NUM_RE = re.compile(r"^(\d+(?:[.,]\d+)?)(만|万|萬|천|千|K|k|M|억|億|B)?\+?$")
# 카드 앞에 붙는 한글 배지 (티즈: "댓글이벤트 4.8K+ 백다운 ...", "무료대화 10.3K+ 도시라의 모험 ...")
CARD_BADGES = {"댓글이벤트", "무료대화", "이벤트", "신규", "인기"}


def _num(tok):
    m = NUM_RE.match(tok)
    return float(m.group(1).replace(",", "")) * NUM_UNITS.get(m.group(2), 1) if m else None


def parse_card(text):
    """카드 텍스트 → (flags, [m1, m2], title).
    두 가지 배치를 모두 처리한다.
      앞쪽 수치(~2026-12-21): "MULTI VOICE 23만 1.4만 여사친은 SOLO", "640만 18만 신아영"
      뒤쪽 수치(2026-12-28~): "윤보리 2.1천 104", "下北愛梨 意外と大胆な… 117万 4.8万"
    뒤쪽 배치는 제목 속 숫자를 잘못 읽지 않도록 끝의 수치 토큰이 정확히 2개 연속일 때만 인정한다.
    해시태그(#…)는 제목에서 뺀다."""
    toks = [t for t in text.split() if not t.startswith("#")]
    flags, i = [], 0
    while i < len(toks) and _num(toks[i]) is None and (
            (toks[i].isupper() and toks[i].isascii()) or toks[i] in CARD_BADGES):
        flags.append(toks[i]); i += 1
    lead = []
    while i < len(toks) and len(lead) < 2 and _num(toks[i]) is not None:
        lead.append(_num(toks[i])); i += 1
    rest = toks[i:]
    if lead:
        return flags, lead, " ".join(rest)
    if len(rest) >= 3 and _num(rest[-1]) is not None and _num(rest[-2]) is not None:
        return flags, [_num(rest[-2]), _num(rest[-1])], " ".join(rest[:-2])
    return flags, [], " ".join(rest)


_PW = {}


def render_page(ctx, url, scrolls=0):
    """JS로 그려지는 공개 페이지를 헤드리스 브라우저로 렌더링해 HTML을 돌려준다 (playwright 필요).
    사이트 내부 API는 호출하지 않고, 사람이 보는 화면과 같은 결과만 읽는다."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    if "browser" not in _PW:
        _PW["pw"] = sync_playwright().start()
        _PW["browser"] = _PW["pw"].chromium.launch()
    time.sleep(ctx.sleep)
    page = _PW["browser"].new_page(user_agent=UA, locale="ko-KR")
    try:
        page.goto(url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(2000)
        for _ in range(scrolls):     # 무한 스크롤 목록: 사람이 내려 보는 것과 같은 방식으로 더 불러온다
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(1200)
        return page.content()
    finally:
        page.close()


def collect_chat_stats(ctx, company, ccfg):
    from bs4 import BeautifulSoup
    sites = ccfg.get("chat_sites", [])
    if not sites:
        raise ConfigRequired("chat_sites 비어 있음")
    ctx.con.execute("""CREATE TABLE IF NOT EXISTS chat_items (
        company TEXT, site TEXT, kind TEXT, item_id TEXT, snapshot_date TEXT, title TEXT,
        m1 REAL, m2 REAL, flags TEXT, PRIMARY KEY (company, site, kind, item_id, snapshot_date))""")
    wk, snap = week_start(ctx.today), ctx.today.isoformat()
    total_rows, fails, bad = 0, [], []
    for s in sites:
        items, pages_seen = {}, {}
        pat = re.compile(s.get("link_pattern", r"/detail/(content|character)/(\d+)"))
        def harvest(html):
            n = 0
            for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
                m = pat.search(a["href"])
                if not m:
                    continue
                flags, nums, title = parse_card(re.sub(r"\s+", " ", a.get_text(" ", strip=True)))
                key = (m.group(1), m.group(2)) if m.lastindex and m.lastindex >= 2 else ("character", m.group(1))
                old = items.get(key)
                if old is None or (nums and not old[1]):
                    items[key] = (flags, nums, title)
                n += 1
            return n

        for path in s.get("paths", ["/", "/contents", "/ranking", "/explore"]):
            url = urljoin(s["url"], path)
            try:
                html = render_page(ctx, url) if s.get("render") else None
                if html is None:
                    r = ctx.get(url)
                    if r.status_code == 404 and path != "/":
                        continue    # 사이트마다 메뉴 구성이 달라 없는 경로는 실패로 보지 않는다
                    if r.status_code != 200:
                        fails.append(f"{s['id']}{path}:HTTP{r.status_code}"); continue
                    html = r.text
                found = harvest(html)
                pages_seen[path] = html
                # 서버 HTML에 카드가 거의 없으면(목록을 JS로 그리는 경우) 브라우저 렌더링으로 한 번 더 읽는다
                if found < 10 and not s.get("render"):
                    rendered = render_page(ctx, url, scrolls=s.get("scrolls", 8))
                    if rendered:
                        harvest(rendered)
                        pages_seen[path] = rendered
            except Exception as e:  # noqa: BLE001
                fails.append(f"{s['id']}{path}:{type(e).__name__}")
        if not items:
            fails.append(f"{s['id']}:카드 0개")
            continue
        # 품질 점검 — 사이트 표기가 바뀌면 '수집은 됐는데 수치가 빈' 상태가 조용히 생긴다 (2026-12-28 사례)
        metric_idx = 0 if s.get("signal_metric", "m2") == "m1" else 1
        n_items = len(items)
        n_num = sum(1 for _f, nums, _t in items.values() if len(nums) > metric_idx)
        prev_n = ctx.con.execute(
            "SELECT COUNT(*) FROM chat_items WHERE company=? AND site=? AND snapshot_date=("
            "SELECT MAX(snapshot_date) FROM chat_items WHERE company=? AND site=? AND snapshot_date<?)",
            (company, s["id"], company, s["id"], snap)).fetchone()[0]
        if n_num < 0.5 * n_items:
            bad.append(f"{s['id']}:수치 파싱 {n_num}/{n_items}")
        if prev_n and n_items < 0.5 * prev_n:
            bad.append(f"{s['id']}:카드 수 급감 {prev_n}→{n_items}")
        if bad and bad[-1].startswith(s["id"] + ":"):
            # 진단용: 각 경로의 링크(href·텍스트) 목록을 남겨 표기·경로 변경을 사람이 확인할 수 있게 한다
            dbg = ROOT / "data" / "debug"
            dbg.mkdir(parents=True, exist_ok=True)
            dump = {path: [[a["href"], re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:200]]
                           for a in BeautifulSoup(h, "lxml").find_all("a", href=True)][:400]
                    for path, h in pages_seen.items()}
            # 지난주 추적하던 캐릭터 상세 페이지 몇 개도 렌더링해 공개 수치가 있는지 확인
            prev_ids = [r_[0] for r_ in ctx.con.execute(
                "SELECT item_id FROM chat_items WHERE company=? AND site=? AND kind='character' AND snapshot_date=("
                "SELECT MAX(snapshot_date) FROM chat_items WHERE company=? AND site=? AND snapshot_date<?) "
                "ORDER BY m2 DESC LIMIT 3", (company, s["id"], company, s["id"], snap))]
            for iid in prev_ids:
                try:
                    h = render_page(ctx, urljoin(s["url"], f"/detail/character/{iid}"))
                    if h:
                        body = BeautifulSoup(h, "lxml").get_text(" ", strip=True)
                        dump[f"detail:{iid}"] = [[f"/detail/character/{iid}", re.sub(r"\s+", " ", body)[:3000]]]
                except Exception as e:  # noqa: BLE001
                    dump[f"detail:{iid}"] = [["error", type(e).__name__]]
            (dbg / f"{company}_chat_{s['id']}_{snap}.json").write_text(
                json.dumps(dump, ensure_ascii=False, indent=1), encoding="utf-8")
        # 같은 날 재실행 시 이전(잘못된) 스냅샷 행이 남지 않도록 지우고 다시 쓴다
        ctx.con.execute("DELETE FROM chat_items WHERE company=? AND site=? AND snapshot_date=?",
                        (company, s["id"], snap))
        for (kind, iid), (flags, nums, title) in items.items():
            ctx.con.execute("INSERT OR REPLACE INTO chat_items VALUES (?,?,?,?,?,?,?,?,?)",
                            (company, s["id"], kind, iid, snap, title, nums[0] if nums else None,
                             nums[1] if len(nums) > 1 else None, ",".join(flags)))
        ctx.con.commit()
        prev_date = ctx.con.execute("SELECT MAX(snapshot_date) FROM chat_items WHERE company=? AND site=? "
                                    "AND snapshot_date < ?", (company, s["id"], snap)).fetchone()[0]
        rows = []
        for kind in ("content", "character"):
            cur = {r_[0]: r_[1:] for r_ in ctx.con.execute(
                "SELECT item_id, m1, m2 FROM chat_items WHERE company=? AND site=? AND kind=? AND snapshot_date=?",
                (company, s["id"], kind, snap))}
            base = dict(company=company, source="chat_stats", geo=s["region"], period_type="W", period=wk)
            rows += [dict(base, metric=f"{kind}_count", entity=s["id"], value=float(len(cur)), unit="count"),
                     dict(base, metric=f"{kind}_m1_total", entity=s["id"],
                          value=float(sum(v[0] or 0 for v in cur.values())), unit="cum"),
                     dict(base, metric=f"{kind}_m2_total", entity=s["id"],
                          value=float(sum(v[1] or 0 for v in cur.values())), unit="cum")]
            if prev_date:
                prev = {r_[0]: r_[1:] for r_ in ctx.con.execute(
                    "SELECT item_id, m1, m2 FROM chat_items WHERE company=? AND site=? AND kind=? AND snapshot_date=?",
                    (company, s["id"], kind, prev_date))}
                common = [i for i in cur if i in prev and cur[i][0] is not None and prev[i][0] is not None]
                days = (ctx.today - date.fromisoformat(prev_date)).days or 7
                common2 = [i for i in cur if i in prev and cur[i][1] is not None and prev[i][1] is not None]
                new = [i for i in cur if i not in prev]
                rows.append(dict(base, metric=f"{kind}_new", entity=s["id"], value=float(len(new)), unit="count"))
                # 비교 가능한 공통 항목이 없으면 증분을 0으로 쓰지 않고 비워 둔다 (0 = 실제 정체로 오해됨)
                for metric, com, j, unit in ((f"{kind}_m1_delta_w", common, 0, "views/week"),
                                             (f"{kind}_m2_delta_w", common2, 1, "chats/week")):
                    if com:
                        d = sum(cur[i][j] - prev[i][j] for i in com) * 7 / days     # 주간 환산
                        rows.append(dict(base, metric=metric, entity=s["id"], value=float(d), unit=unit))
                    else:
                        ctx.con.execute("DELETE FROM metrics WHERE company=? AND source='chat_stats' AND metric=? "
                                        "AND entity=? AND period=?", (company, metric, s["id"], wk))
                for i in new:   # 신규 작품·캐릭터 = 이벤트로 기록 (IP 태깅은 주간 LLM 작업)
                    db.insert_event(ctx.con, dict(
                        event_id=hashlib.sha1(f"{company}|{s['id']}|{kind}|{i}".encode()).hexdigest()[:16],
                        company=company, detected_on=snap, page_id=f"chat:{s['id']}", region=s["region"],
                        title=f"[{kind}] " + (ctx.con.execute(
                            "SELECT title FROM chat_items WHERE company=? AND site=? AND kind=? AND item_id=? "
                            "AND snapshot_date=?", (company, s["id"], kind, i, snap)).fetchone()[0] or i),
                        url=urljoin(s["url"], f"/detail/{kind}/{i}"), tags=["chat", "new_title"]))
        total_rows += db.upsert_metrics(ctx.con, rows)
    if fails:
        db.log_run(ctx.con, company, "chat_stats_issues", "FAILED", 0, "; ".join(fails)[:500])
    if total_rows == 0:
        raise RuntimeError("; ".join(fails) or "카드 0개")
    if bad:   # 데이터는 저장했지만 품질 미달 → 상태를 FAILED로 드러낸다
        raise RuntimeError("품질 점검 실패: " + "; ".join(bad))
    return total_rows


# -----------------------------------------------------------------------------
# 8) 수동 입력 병합 (Similarweb 월간, DART 부문/지역 확인값)
# -----------------------------------------------------------------------------
def ingest_manual(ctx, company, ccfg):
    n = 0
    sw = ROOT / "data" / "manual" / "similarweb.csv"
    if sw.exists():
        rows = []
        for rec in csv.DictReader(sw.open(encoding="utf-8")):
            if rec.get("company", company) != company:
                continue
            period = f"{rec['month']}-01"
            for metric in ("visits", "avg_duration_sec", "kr_share"):
                v = _num(rec.get(metric))
                if v is not None:
                    rows.append(dict(company=company, source="similarweb", metric=metric,
                                     entity=rec["domain"].strip(), period_type="M", period=period,
                                     value=v, unit={"visits": "visits", "avg_duration_sec": "sec",
                                                    "kr_share": "share"}[metric], status="MANUAL"))
        n += db.upsert_metrics(ctx.con, rows) if rows else 0
    # 직전 월 입력 여부 확인 (매월 3일 이후)
    if ctx.today.day >= 3:
        prev_m = (ctx.today.replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
        have = ctx.con.execute("SELECT COUNT(*) FROM metrics WHERE company=? AND source='similarweb' AND period=?",
                               (company, prev_m)).fetchone()[0]
        if have == 0:
            db.log_run(ctx.con, company, "similarweb", "MANUAL_REQUIRED", 0,
                       f"{prev_m[:7]} Similarweb 수치 미입력 — 대시보드 입력폼 사용")
        else:
            db.log_run(ctx.con, company, "similarweb", "OK", have, f"{prev_m[:7]} 입력됨")
    seg = ROOT / "data" / "manual" / "segments.csv"
    if seg.exists():
        rows = []
        for rec in csv.DictReader(seg.open(encoding="utf-8")):
            if rec.get("company", company) != company:
                continue
            v = _num(rec.get("value_krw_100m"))
            if v is None:
                continue
            rows.append(dict(company=company, stock_code=ccfg["stock_code"], quarter=rec["quarter"],
                             account=rec["account"], scope=rec["scope"], value=v * 1e8,
                             basis=f"manual:{rec.get('source', '')}", rcept_no=rec.get("rcept_no")))
        n += db.upsert_financials(ctx.con, rows) if rows else 0
    return n


# -----------------------------------------------------------------------------
# 9) 시장 데이터 (밸류에이션용): 종가(네이버 금융 공개 시세) + 발행주식수(OpenDART)
# -----------------------------------------------------------------------------
def collect_market(ctx, company, stock_code):
    import ast
    start = (ctx.today - timedelta(days=400)).strftime("%Y%m%d")
    r = ctx.get("https://api.finance.naver.com/siseJson.naver",
                params={"symbol": stock_code, "requestType": 1, "startTime": start,
                        "endTime": ctx.today.strftime("%Y%m%d"), "timeframe": "day"})
    r.raise_for_status()
    data = ast.literal_eval(r.text.strip())
    rows = [dict(company=company, source="market", metric="close", entity="close", period_type="D",
                 period=f"{d[0][:4]}-{d[0][4:6]}-{d[0][6:8]}", value=float(d[4]), unit="KRW")
            for d in data[1:] if len(d) > 4 and d[4]]
    key = os.getenv("DART_API_KEY")
    if key:
        corp = dart_corp_code(ctx, stock_code)
        for y in (ctx.today.year, ctx.today.year - 1):
            got = False
            for rc in ("11014", "11012", "11013", "11011"):
                js = ctx.get("https://opendart.fss.or.kr/api/stockTotqySttus.json",
                             params={"crtfc_key": key, "corp_code": corp, "bsns_year": y, "reprt_code": rc}).json()
                if js.get("status") != "000":
                    continue
                tot = next((x for x in js["list"] if x.get("se") in ("합계", "보통주")), None)
                if tot and _num(tot.get("istc_totqy")):
                    rows.append(dict(company=company, source="market", metric="shares", entity="shares",
                                     period_type="D", period=ctx.today.isoformat(),
                                     value=_num(tot["istc_totqy"]), unit="shares"))
                    got = True; break
            if got:
                break
    if not rows:
        raise RuntimeError("시세 0건")
    return db.upsert_metrics(ctx.con, rows)


# -----------------------------------------------------------------------------
# 10) 랭킹 페이지 기반 지표 (공개 페이지, 서버 렌더링)
#   - 탑툰 TOP100: 작품별 누적 조회수 → 공통 작품 주간 증분 = 유료 회차 소비량 대리지표
#   - 레진 랭킹 100: EVENT 표시·n화 무료 → 프로모션 강도, 제작사 표기 → 자사 IP 비중
#   - 봄툰 실시간 BEST 20: 할인·n화무 표시 → 프로모션 강도
# -----------------------------------------------------------------------------
def _parse_rank(html, parser, own_kw):
    from bs4 import BeautifulSoup
    soup, items = BeautifulSoup(html, "lxml"), []
    if parser == "toptoon":
        for a in soup.select("a.serial__link"):
            t = a.select_one(".serial__title-text"); v = a.select_one(".serial__views")
            n = a.select_one(".serial__number")
            if not t:
                continue
            _, nums, _ = parse_card(v.get_text(strip=True)) if v else ([], [], "")
            items.append(dict(key=a.get("href", ""), title=t.get_text(strip=True),
                              rank=int(n.get_text(strip=True)) if n and n.get_text(strip=True).isdigit() else len(items) + 1,
                              views=nums[0] if nums else None, promo=0, free_eps=None, new=0, own=0))
    elif parser == "lezhin":
        for a in soup.select('a[href*="/comic/"]'):
            ps = [p.get_text(strip=True) for p in a.find_all("p")]
            if len(ps) < 3 or not ps[0].isdigit():
                continue
            txt = a.get_text(" ", strip=True)
            badges = [b.get_text(strip=True) for b in a.select('[data-testid="basic-badge"]')]
            m = re.search(r"(\d+)\s*화\s*무료", txt)
            items.append(dict(key=a.get("href", ""), title=ps[1], rank=int(ps[0]), views=None,
                              promo=int("EVENT" in badges or "EVENT" in txt.split()),
                              free_eps=int(m.group(1)) if m else 0, new=int("NEW" in badges or "NEW" in txt.split()),
                              own=int(any(k in ps[2] for k in own_kw))))
    elif parser == "bomtoon":
        for li in soup.select('li'):
            b = li.find("button", attrs={"role": "link"})
            if not b:
                continue
            ps = [p.get_text(strip=True) for p in b.find_all("p")]
            if len(ps) < 2 or not ps[0].isdigit():
                continue
            txt = b.get_text(" ", strip=True)
            items.append(dict(key=ps[1], title=ps[1], rank=int(ps[0]), views=None,
                              promo=int(bool(re.search(r"할인|\d+화무|무료", txt))), free_eps=None, new=0,
                              own=int(any(k in txt for k in own_kw))))
            if len(items) >= 20:
                break
    return items


def collect_rank_pages(ctx, company, ccfg):
    pages = ccfg.get("rank_pages", [])
    if not pages:
        raise ConfigRequired("rank_pages 비어 있음")
    ctx.con.execute("""CREATE TABLE IF NOT EXISTS rank_items (
        company TEXT, page TEXT, item_key TEXT, snapshot_date TEXT, rank INTEGER, title TEXT,
        views REAL, promo INTEGER, free_eps INTEGER, is_new INTEGER, own_ip INTEGER,
        PRIMARY KEY (company, page, item_key, snapshot_date))""")
    wk, snap, total, fails = week_start(ctx.today), ctx.today.isoformat(), 0, []
    for p in pages:
        try:
            html, final_url = None, p["url"]
            if p.get("render"):
                html = render_page(ctx, p["url"])
            if html is None:
                r = ctx.get(p["url"])
                if r.status_code != 200:
                    fails.append(f"{p['id']}:HTTP{r.status_code}"); continue
                html, final_url = r.text, r.url
            items = _parse_rank(html, p["parser"], p.get("own_ip_keywords", []))
            seen, uniq = set(), []                      # 같은 작품이 여러 목록에 중복 노출되는 경우 제거
            for it in sorted(items, key=lambda x: x["rank"]):
                if it["key"] not in seen:
                    seen.add(it["key"]); uniq.append(it)
            items = uniq[:p.get("max_items", 100)]
            if len(items) < 5:
                fails.append(f"{p['id']}:항목 {len(items)}개 (받은 페이지 {final_url}, {len(html)}자 — 해외 접속 차단·리디렉트 또는 구조 변경)")
                continue
            for it in items:
                ctx.con.execute("INSERT OR REPLACE INTO rank_items VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (company, p["id"], it["key"], snap, it["rank"], it["title"], it["views"],
                                 it["promo"], it["free_eps"], it["new"], it["own"]))
            ctx.con.commit()
            n = len(items)
            base = dict(company=company, source="rank_stats", entity=p["id"], geo=p.get("region", ""),
                        period_type="W", period=wk)
            rows = [dict(base, metric="items", value=float(n), unit="count"),
                    dict(base, metric="promo_share", value=sum(i["promo"] for i in items) / n, unit="share"),
                    dict(base, metric="new_share", value=sum(i["new"] for i in items) / n, unit="share"),
                    dict(base, metric="own_ip_share", value=sum(i["own"] for i in items) / n, unit="share")]
            fe = [i["free_eps"] for i in items if i["free_eps"] is not None]
            if fe:
                rows.append(dict(base, metric="avg_free_eps", value=float(np.median(fe)), unit="episodes(median)"))   # 장기 연재작 왜곡 방지
            if any(i["views"] for i in items):
                rows.append(dict(base, metric="views_total", value=float(sum(i["views"] or 0 for i in items)), unit="cum"))
                prev_date = ctx.con.execute("SELECT MAX(snapshot_date) FROM rank_items WHERE company=? AND page=? "
                                            "AND snapshot_date < ?", (company, p["id"], snap)).fetchone()[0]
                if prev_date:
                    prev = dict(ctx.con.execute("SELECT item_key, views FROM rank_items WHERE company=? AND page=? "
                                                "AND snapshot_date=?", (company, p["id"], prev_date)).fetchall())
                    common = [i for i in items if i["key"] in prev and i["views"] is not None and prev[i["key"]] is not None]
                    days = (ctx.today - date.fromisoformat(prev_date)).days or 7
                    delta = sum(i["views"] - prev[i["key"]] for i in common) * 7 / days
                    rows += [dict(base, metric="views_delta_w", value=float(delta), unit="views/week"),
                             dict(base, metric="views_common_items", value=float(len(common)), unit="count")]
            total += db.upsert_metrics(ctx.con, rows)
        except Exception as e:  # noqa: BLE001
            fails.append(f"{p['id']}:{type(e).__name__}")
    if fails:
        db.log_run(ctx.con, company, "rank_pages_issues", "FAILED", 0, "; ".join(fails))
    if total == 0:
        raise RuntimeError("; ".join(fails) or "0건")
    return total


# -----------------------------------------------------------------------------
# 실행
# -----------------------------------------------------------------------------
SOURCES = ["manual", "naver", "gtrends", "fx", "tranco", "dart", "dart_docs", "pages", "catalog", "chat", "rank", "market", "peers"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--company")
    ap.add_argument("--only", help="쉼표 구분: " + ",".join(SOURCES))
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    ctx = Ctx(cfg)
    only = set(a.only.split(",")) if a.only else set(SOURCES)

    for cid, c in cfg["companies"].items():
        if (a.company and cid != a.company) or (not a.company and not c.get("enabled")):
            continue
        print(f"== {c['name']} ({cid})")
        if "manual" in only:    run_source(ctx, cid, "manual_input", ingest_manual, c)
        if "naver" in only:     run_source(ctx, cid, "naver_datalab", collect_naver, c)
        if "gtrends" in only:   run_source(ctx, cid, "google_trends", collect_gtrends, c)
        if "fx" in only:        run_source(ctx, cid, "fx", collect_fx, c)
        if "tranco" in only:    run_source(ctx, cid, "tranco", collect_tranco, c)
        if "dart" in only:      run_source(ctx, cid, "dart_financials", collect_dart_fin, c["stock_code"])
        if "dart_docs" in only: run_source(ctx, cid, "dart_documents", collect_dart_docs, c["stock_code"], c)
        if "pages" in only:     run_source(ctx, cid, "page_watch", collect_pages, c)
        if "catalog" in only and (c.get("chat_catalog") or {}).get("item_selector"):
            run_source(ctx, cid, "chat_catalog", collect_catalog, c)
        if "chat" in only:      run_source(ctx, cid, "chat_stats", collect_chat_stats, c)
        if "rank" in only:      run_source(ctx, cid, "rank_pages", collect_rank_pages, c)
        if "market" in only:    run_source(ctx, cid, "market", collect_market, c["stock_code"])

    if "peers" in only:
        print("== 동종사")
        for p in cfg.get("peers", []):
            run_source(ctx, f"peer:{p['name']}", "dart_financials", collect_dart_fin, p["stock_code"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
