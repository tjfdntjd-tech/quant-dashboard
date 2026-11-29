# ════════════════════════════════════════════════════════════════
# Part 1 / 파일 시작 ~ 환율 조회
# ════════════════════════════════════════════════════════════════
import json
import os
import random
import re
import streamlit as st
import yfinance as yf
from yfinance import EquityQuery
import pandas as pd
import numpy as np
import requests
from bs4 import BeautifulSoup
import threading
from datetime import datetime, timedelta, timezone
from deep_translator import GoogleTranslator, MyMemoryTranslator
from concurrent.futures import ThreadPoolExecutor, as_completed
from string import Template
import time
import logging
import html as _html_lib

_logger = logging.getLogger("quant_app")


def _redact(text) -> str:
    """오류 문구에 섞여 들어갈 수 있는 API 키(?key=..., AIza...)를 가린다."""
    s = str(text)
    s = re.sub(r"(key=)[^&\s'\")]+", r"\1***", s)
    s = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "AIza***", s)
    return s


def _log_err(where: str, exc: Exception) -> None:
    """삼키던 예외를 서버 로그(Manage app → Logs)에 남긴다. 화면 동작은 바꾸지 않는다."""
    try:
        _logger.warning("[%s] %s: %s", where, type(exc).__name__, _redact(exc))
    except Exception:
        pass


def _safe_error_text(exc: Exception) -> str:
    """화면(HTML)에 출력해도 안전하도록 키를 가리고 특수문자를 이스케이프한 오류 문구."""
    return _html_lib.escape(_redact(exc))


def _classify_error(exc: Exception) -> str:
    """예외를 사용자가 이해할 수 있는 종류로 분류한다."""
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if "ratelimit" in name or "too many requests" in msg or "429" in msg or "rate limit" in msg:
        return "요청 제한(잠시 후 재시도)"
    if (isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))
            or "timed out" in msg or "connection" in msg or "max retries" in msg):
        return "네트워크 오류"
    if isinstance(exc, (KeyError, IndexError, ValueError, ZeroDivisionError, TypeError, AttributeError)):
        return "계산 오류"
    return "분석 오류"


def _safe_html(text) -> str:
    """외부에서 온 텍스트를 HTML에 안전하게 넣기 위한 변환.
    - <, >, &, 따옴표 이스케이프
    - $ 를 엔티티로 바꿔 마크다운이 $...$ 를 수식으로 오인식하는 것 방지"""
    return _html_lib.escape(str(text if text is not None else ""), quote=True).replace("$", "&#36;")


def _safe_url(url) -> str:
    """http(s) 링크만 허용하고 속성값으로 안전하게 이스케이프. 그 외(javascript: 등)는 빈 문자열."""
    u = str(url or "").strip()
    return _html_lib.escape(u, quote=True) if u.lower().startswith(("http://", "https://")) else ""


# ════════════════════════════════════════════════════════════════
# 상수
# ════════════════════════════════════════════════════════════════
# ════════════════════════════════════════════════════════════════
# 환율 — exchangerate-api.com 무료 API (캐시 TTL 1시간)
# ════════════════════════════════════════════════════════════════
@st.cache_data(ttl=3600, show_spinner=False)
def fetch_usd_to_krw() -> float:
    """
    Open Exchange Rates의 무료 엔드포인트로 USD→KRW 실시간 환율을 조회합니다.
    API 키 불필요, 호출 제한 없음.
    실패 시 1,400원 폴백.
    """
    try:
        url = "https://open.er-api.com/v6/latest/USD"
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        rate = data["rates"]["KRW"]
        return float(rate)
    except Exception as _e:
        _log_err("fetch_usd_to_krw", _e)
        return 1400.0  # 폴백: 조회 실패 시 고정값 사용

# 거래대금 기준 (억 원)
# 기존 500억(약 $3,700만)은 소형주 단타에는 문턱이 너무 높아서 70억(약 $500만)으로 낮춤.
# (환율 1,400원 기준 $500만 ≈ 70억 원. 포지션이 크면 270억(≈$2천만) 이상을 권장)
TRADING_THRESHOLD = 70

# 스윙용 신호(MACD·RSI 과매도·120일선·20일선 돌파)를 "급등 신호 알림 칩"에 표시할지 여부.
# 단타(소형 급등주)에서는 후행/장기 지표라 기본 False. True로 바꾸면 예전처럼 칩에 다시 표시됩니다.
SHOW_SWING_SIGNALS = False

# ════════════════════════════════════════════════════════════════
# #개선 번역 캐시 영구 저장 파일 (TTL 만료로 인한 재번역 방지)
# ════════════════════════════════════════════════════════════════
TRANSLATE_CACHE_FILE = "translate_cache.json"
# ════════════════════════════════════════════════════════════════
# Part 2 / 라이트 모드 CSS ~ 메모·즐겨찾기 저장
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# #개선 라이트 모드 전용 색상 보정 CSS
# theme.css.tpl 안의 다크/라이트 공통 구조와 달리, 라이트 모드에서만
# 추가로 덮어써야 하는 저대비 텍스트 보정 규칙들이라 별도 상수로 분리.
# (inject_css()가 dark=False일 때만 $light_mode_overrides 자리에 채워 넣음)
# ════════════════════════════════════════════════════════════════
LIGHT_MODE_OVERRIDE_CSS = """
    /* 로빈후드 미니멀 라이트 — 흰 배경 + 검정 텍스트.
       상승 #FF3B30 / 하락 #2E7CF6만 사용하고, 나머지 색은 회색으로 통일한다.
       inject_css(dark=False)일 때만 CSS_TEMPLATE의 $light_mode_overrides 자리에 들어간다. */
    [data-testid="stSidebar"] label,
    [data-testid="stSidebar"] .stMarkdown,
    [data-testid="stSidebar"] p,
    [data-testid="stSidebar"] span,
    [data-testid="stSidebar"] div {
        color: #FFFFFF !important;
    }
    [data-testid="stSidebar"] h1,
    [data-testid="stSidebar"] h2,
    [data-testid="stSidebar"] h3 {
        color: #FFFFFF !important;
    }
    .stMarkdown p, .stMarkdown span,
    [data-testid="stAppViewContainer"] label,
    [data-testid="stAppViewContainer"] .stSelectbox label,
    [data-testid="stAppViewContainer"] .stCheckbox label,
    [data-testid="stAppViewContainer"] .stRadio label,
    [data-testid="stAppViewContainer"] .stTextInput label,
    [data-testid="stAppViewContainer"] p {
        color: #000000 !important;
    }

    .delta-up   { color: #DC2626 !important; }
    .delta-down { color: #1D4ED8 !important; }
    .delta-neu  { color: #6B7280 !important; }
    .sent-neu   { color: #6B7280 !important; }
    .news-link  { color: #000000 !important; }
    .news-link:hover { color: #DC2626 !important; }
    .scan-title { color: #000000 !important; }
    .status-text { color: #6B7280 !important; }

    /* 인라인 style="color:..." 로 하드코딩된 구 팔레트 색상을 3색으로 매핑 */
    [style*="color:#FF3B30"],  [style*="color: #FF3B30"]  { color: #DC2626 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
"""

# ════════════════════════════════════════════════════════════════
# 아이콘 — 단색 원형 배지 스타일 (요청 이미지 참고: 실선 벡터 아이콘)
# 특정 브랜드 로고(페이스북/X/틱톡 등)는 상표이므로 재현하지 않고,
# 동일한 "단색 원형 + 라인 아이콘" 톤앤매너만 차용한 범용 아이콘 세트.
# ════════════════════════════════════════════════════════════════
_ICON_SVG = {
    # 말풍선 — 소셜 미디어 섹션
    "chat": '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>',
    # 신문 — 뉴스 / Yahoo Finance
    "news": '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="7" y1="8.5" x2="17" y2="8.5"/><line x1="7" y1="12" x2="17" y2="12"/><line x1="7" y1="15.5" x2="13" y2="15.5"/>',
    # 말풍선 + 시세선 — StockTwits
    "quote": '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/><path d="M8 11.5l2.2 2.2L16 8.2" stroke-width="1.6"/>',
    # 벽돌담 — 악성매물대(저항선)
    "wall": '<rect x="3" y="4" width="18" height="16" rx="1.5"/><line x1="3" y1="10" x2="21" y2="10"/><line x1="3" y1="16" x2="21" y2="16"/><line x1="9" y1="4" x2="9" y2="10"/><line x1="15" y1="10" x2="15" y2="16"/><line x1="6" y1="16" x2="6" y2="20"/><line x1="18" y1="16" x2="18" y2="20"/>',
    # 로켓 — 급등 이력 / 급등주 검색기
    "rocket": '<path d="M4.5 16.5c-1.5 1.5-2 5-2 5s3.5-.5 5-2c.8-.8 1-2.2.5-3-.5-.6-2.2-.5-3.5.5z"/><path d="M12 15l-3-3c1.5-4 4-8 7.5-9.5C19.5 1 22 3 21.5 6c-1.5 3.5-5.5 6-9.5 9z"/><path d="M9 12c-1.5 0-3 1-3.5 2.5"/><circle cx="15" cy="9" r="1.5"/>',
    # 문서/공시 — 오퍼링 공시 이력
    "doc": '<path d="M6 2.5h8l4 4V21a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V3.5a1 1 0 0 1 1-1z"/><path d="M14 2.5V7h4"/><line x1="8" y1="12" x2="16" y2="12"/><line x1="8" y1="16" x2="16" y2="16"/>',
    # 전구 — 실시간 자금 유입 체크
    "bulb": '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.5 10.9c.5.4.8 1 .8 1.6H14.7c0-.6.3-1.2.8-1.6A6 6 0 0 0 12 3z"/>',
    # 상승 추세선 — 이동평균선 배열
    "trend": '<polyline points="3,17 9,10 13,13 21,4"/><polyline points="15,4 21,4 21,10"/>',
    # 메모/연필 — 분석 메모
    "note": '<path d="M4 20l1-4L16.5 4.5a1.5 1.5 0 0 1 2.1 0l0.9.9a1.5 1.5 0 0 1 0 2.1L8 19l-4 1z"/><line x1="14" y1="7" x2="17" y2="10"/>',
    # 그리드 — 섹터 히트맵
    "grid": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    # 불꽃 — 실시간 호재
    "fire": '<path d="M12 2s-1 3-1 5c0 1 .5 1.8 1 2.5.7-1 1-2 1-3 2 1.5 4 4 4 7.5A5 5 0 0 1 12 19a5 5 0 0 1-5-5c0-3 2-4.5 3-6.5.3 1 1 1.8 1 3 .5-.7 1-2 1-3.5A7 7 0 0 0 12 2z"/>',
    # 막대 차트 — 기술 분석
    "chart": '<line x1="4" y1="20" x2="20" y2="20"/><rect x="6" y="12" width="3" height="8"/><rect x="11" y="7" width="3" height="13"/><rect x="16" y="15" width="3" height="5"/>',
    # 카메라 — AI 차트 해석(이미지 업로드)
    "camera": '<path d="M4 8h3l1.5-2h7L17 8h3a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"/><circle cx="12" cy="13.5" r="3.5"/>',
    # 과녁 — 악성매물대 돌파 가능성 점검(게이지)
    "target": '<circle cx="12" cy="12" r="8.2"/><circle cx="12" cy="12" r="4.6"/><circle cx="12" cy="12" r="1"/>',
}

def mono_icon_badge(icon_key: str, color: str = "#FFFFFF", size: int = 32,
                     glyph_size: int = 16, outline: bool = False) -> str:
    """로빈후드 미니멀 스타일 원형 아이콘 배지 HTML(SVG)을 반환.

    플랫한 짙은 원(#1A1A1A) + 1px 얇은 보더 + 흰 라인 아이콘. 그라디언트,
    유리 광택, 그림자 없음. 호출부에서 넘기는 color 인자는 구 섹션별
    시그니처 컬러라 무시하고, 모든 배지를 동일한 뉴트럴 스타일로 통일한다.
    """
    path = _ICON_SVG.get(icon_key, "")
    if outline:
        return (
            f'<div class="liquid-icon liquid-icon-outline" '
            f'style="width:{size}px;height:{size}px;background:transparent;'
            f'border:1px solid rgba(255,255,255,0.16);">'
            f'<svg width="{glyph_size}" height="{glyph_size}" viewBox="0 0 24 24" '
            f'fill="none" stroke="#FFFFFF" stroke-width="1.8" '
            f'stroke-linecap="round" stroke-linejoin="round">{path}</svg></div>'
        )
    return (
        f'<div class="liquid-icon" style="width:{size}px;height:{size}px;'
        f'background:#1A1A1A;border:1px solid rgba(255,255,255,0.08);">'
        f'<svg width="{glyph_size}" height="{glyph_size}" viewBox="0 0 24 24" '
        f'fill="none" stroke="#FFFFFF" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round">{path}</svg></div>'
    )
# ════════════════════════════════════════════════════════════════
# 공통 UI 헬퍼 — 반복되는 섹션 헤더 HTML 렌더링을 함수로 분리
# ════════════════════════════════════════════════════════════════
def ui_section_header(icon: str, title: str, icon_class: str = "icon-cyan", title_class: str = "title-cyan"):
    """반복되는 section-header HTML 구조를 공통 함수로 렌더링한다.

    로빈후드 미니멀: 섹션별 색상 클래스(icon_class / title_class)는 받지 않고
    흰 제목 + 얇은 구분선으로 절제한다. 시그니처는 그대로 유지해 호출부를
    바꾸지 않는다. icon 이 mono_icon_badge()로 만든 완성된 원형 배지(HTML div)
    인 경우('<div' 로 시작) 그대로 삽입한다.
    """
    icon_html = icon if icon.strip().startswith("<div") else f'<div class="section-icon">{icon}</div>'
    st.markdown(
        f"""<div class="section-header">
            {icon_html}
            <div class="section-title">{title}</div>
        </div>""",
        unsafe_allow_html=True,
    )
# ════════════════════════════════════════════════════════════════
# 오퍼링(유상증자) 관련 SEC 공시 서식
# ════════════════════════════════════════════════════════════════
OFFERING_FORM_TYPES = {
    "S-1", "S-1/A", "S-3", "S-3/A", "S-11", "S-11/A",
    "F-1", "F-1/A", "F-3", "F-3/A",
    "424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "424B8",
}

# ════════════════════════════════════════════════════════════════
# 나스닥 최소 호가($1) 규정 준수 파라미터
# (Nasdaq Listing Rule 5550(a)(2) — 참고용 추정치 계산에 사용)
# ════════════════════════════════════════════════════════════════
NASDAQ_MIN_BID          = 1.00
NASDAQ_DEFICIENCY_DAYS  = 30    # 연속 영업일 미만 시 결핍통지(Deficiency Notice) 발송 기준
NASDAQ_CURE_PERIOD_DAYS = 180   # 통지 후 유예기간 (캘린더 일)

# ════════════════════════════════════════════════════════════════
# 섹터 ETF 정의 (S&P 500 11개 섹터)
# ════════════════════════════════════════════════════════════════
SECTOR_ETFS = [
    ("XLK",  "기술"),
    ("XLF",  "금융"),
    ("XLV",  "헬스케어"),
    ("XLY",  "임의소비재"),
    ("XLP",  "필수소비재"),
    ("XLE",  "에너지"),
    ("XLI",  "산업재"),
    ("XLB",  "소재"),
    ("XLRE", "부동산"),
    ("XLU",  "유틸리티"),
    ("XLC",  "커뮤니케이션"),
]

# yfinance info["sector"](영문) → SECTOR_ETFS의 섹터명(한글). 통합점수 섹터 모멘텀용.
YF_SECTOR_KR = {
    "Technology": "기술", "Financial Services": "금융", "Healthcare": "헬스케어",
    "Consumer Cyclical": "임의소비재", "Consumer Defensive": "필수소비재", "Energy": "에너지",
    "Industrials": "산업재", "Basic Materials": "소재", "Real Estate": "부동산",
    "Utilities": "유틸리티", "Communication Services": "커뮤니케이션",
}

# ════════════════════════════════════════════════════════════════
# 즐겨찾기 영구 저장 헬퍼
# ════════════════════════════════════════════════════════════════
FAVORITES_FILE = "favorites.json"

def load_favorites() -> list:
    """앱 재시작 후에도 즐겨찾기를 복원합니다."""
    try:
        if os.path.exists(FAVORITES_FILE):
            with open(FAVORITES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
    except Exception as _e:
        _log_err("load_favorites", _e)
        pass
    return []

def save_favorites(favorites: list) -> None:
    """즐겨찾기를 JSON 파일로 저장합니다."""
    try:
        with open(FAVORITES_FILE, "w", encoding="utf-8") as f:
            json.dump(favorites, f, ensure_ascii=False, indent=2)
    except Exception as _e:
        _log_err("save_favorites", _e)
        pass
# ════════════════════════════════════════════════════════════════
# Part 3 / 페이지 설정 ~ 나스닥 $1 규정 추정
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 1. 페이지 설정 — set_page_config는 반드시 가장 먼저
# ════════════════════════════════════════════════════════════════
st.set_page_config(page_title="급등주 실시간 검증기 V5", layout="wide", initial_sidebar_state="auto")

# ════════════════════════════════════════════════════════════════
# #1 session_state 초기화 — 단일 위치, 중복 제거
# ════════════════════════════════════════════════════════════════
_defaults = {
    "favorites":        load_favorites(),   # 파일에서 복원
    "selected_ticker":  "",
    "scan_results":     [],
    "active_screen":    "종목 분석",   # 화면 선택 (한 번에 한 화면만 표시)
    "excl_delisted":    True,           # 상장폐지 확정·청산·OTC 이전 종목 제외
    "excl_acquired":    True,           # 피인수(합병 확정) 종목 제외
    "excel_scan":       None,           # 엑셀 종목 일괄 분석 결과
    "screener_results": [],
    "has_searched":     False,          # #15 검색 실행 여부 — 기간 변경 등 리렌더링 후에도 결과 유지
    "active_ticker":    "",             # #15 마지막으로 검색을 실행한 티커
}
for _k, _v in _defaults.items():
    if _k not in st.session_state:
        st.session_state[_k] = _v

# ════════════════════════════════════════════════════════════════
# 캐시 래퍼 함수
# ════════════════════════════════════════════════════════════════
@st.cache_data(ttl=300, show_spinner=False)
def fetch_history(ticker: str) -> pd.DataFrame:
    """yfinance 1년치 OHLCV — 동일 티커 재검색 시 재다운로드 없이 즉시 반환"""
    return yf.Ticker(ticker).history(period="1y")


# ════════════════════════════════════════════════════════════════
# Yahoo 스크리너 401(Invalid Crumb) 대응 — 재시도 + query2 + Nasdaq 폴백
# ════════════════════════════════════════════════════════════════
# 배경: 야후 스크리너(POST /v1/finance/screener)는 유효한 crumb(쿠키 기반 토큰)이
# 없으면 HTTP 401 {"code":"Unauthorized","description":"Invalid Crumb"}을 돌려준다
# (crumb 없이 직접 호출해 확인). Streamlit Cloud 같은 공용 클라우드 egress IP에서는
# crumb 발급(getcrumb) 자체가 차단/제한되는 경우가 있어, yfinance 내장 재시도
# (쿠키 전략 basic↔csrf 전환 1회)만으로는 부족하다. 그래서 아래 순서로 버틴다.
# 필터·점수·UI 로직은 일절 바꾸지 않고, 조회 방식과 실패 처리만 바꾼다.
#   1) yf.screen 그대로 1회 (공유 세션, query1)
#   2) 새 curl_cffi(Chrome 흉내) 세션 + 지터 백오프 재시도 (query1)
#   3) 같은 새 세션으로 query2 호스트 전환 재시도
#   4) 그래도 안 되면 Nasdaq 공개 스크리너 API로 폴백 (나스닥 상장 종목만, 지연 시세)
# 4)까지 실패하면 원래대로 예외를 올려 호출 측 errors 리스트에 담는다.
_SCREEN_LOCK = threading.Lock()


def _is_screen_auth_error(exc: Exception) -> bool:
    """스크리너 401/403/429류 — 재시도할 가치가 있는 오류인지."""
    msg = str(exc).lower()
    name = type(exc).__name__.lower()
    if "ratelimit" in name or "too many requests" in msg or "rate limit" in msg:
        return True
    if "401" in msg or "403" in msg or "429" in msg:
        return True
    if "invalid crumb" in msg or "unauthorized" in msg or "forbidden" in msg:
        return True
    return False


def _new_screen_session():
    """스크리너 재시도용 새 세션. curl_cffi가 있으면 Chrome TLS 흉내 세션을,
    없으면 None(yfinance 기본 세션)을 돌려준다."""
    try:
        from curl_cffi import requests as _creq
        return _creq.Session(impersonate="chrome")
    except Exception:
        return None


def _yf_screen(query, sort_field: str, sort_asc: bool, size: int):
    """yf.screen 래퍼 — 401(Invalid Crumb) 대응 재시도 + query2 전환.
    성공 시 yf.screen과 같은 dict를, 끝까지 실패하면 마지막 예외를 올린다."""
    import yfinance.screener.screener as _scr_mod  # 호스트 전환용 (없으면 건너뜀)
    _q1 = getattr(_scr_mod, "_SCREENER_URL_", None)
    _q2 = _q1.replace("query1", "query2") if _q1 and "query1" in _q1 else None
    _delays = (0.0, 1.0, 2.5)                 # 1차 즉시, 이후 지터 백오프(초)
    _hosts = ("query1", "query1", "query2")    # 3차에서만 호스트 전환
    _yf_ver = getattr(yf, "__version__", "?")
    _last_exc = None
    with _SCREEN_LOCK:  # 호스트 전환이 모듈 전역이라 동시 호출을 직렬화
        for _i, (_delay, _host) in enumerate(zip(_delays, _hosts)):
            if _delay:
                time.sleep(_delay + random.uniform(0, 0.7))
            _session = None if _i == 0 else _new_screen_session()
            _switched = False
            try:
                if _host == "query2" and _q2:
                    _scr_mod._SCREENER_URL_ = _q2
                    _switched = True
                try:
                    return yf.screen(query, sortField=sort_field, sortAsc=sort_asc,
                                     size=size, session=_session)
                except TypeError as _te:
                    # 구버전 yfinance에 session 인자가 없으면 기본 호출로 재시도
                    if _session is not None and "session" in str(_te):
                        return yf.screen(query, sortField=sort_field, sortAsc=sort_asc, size=size)
                    raise
            except Exception as _e:
                _last_exc = _e
                _log_err(f"_yf_screen:attempt{_i + 1}:{_host}:yf{_yf_ver}", _e)
                if not _is_screen_auth_error(_e):
                    raise
            finally:
                if _switched and _q1:
                    _scr_mod._SCREENER_URL_ = _q1
    raise _last_exc


def _num_or_none(v):
    """Nasdaq 문자열 숫자("$1.26", "116.718%", "55,338,884") → float. 실패 시 None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("$", "").replace(",", "").replace("%", "")
    if s in ("", "-", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


_NASDAQ_SCREEN_URL = ("https://api.nasdaq.com/api/screener/stocks"
                      "?tableonly=true&limit=25&offset=0&download=true")
_NASDAQ_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.nasdaq.com",
    "Referer": "https://www.nasdaq.com/market-activity/stocks/screener",
}


@st.cache_data(ttl=120, show_spinner=False)
def _nasdaq_screener_rows() -> list:
    """Nasdaq 공개 스크리너 전체 목록(지연 시세)을 야후 quotes와 같은 모양으로 변환.
    야후 스크리너가 401 등으로 막혔을 때만 쓰는 폴백이라, 나스닥 상장 종목만 담긴다.
    스캔 안의 여러 호출 지점이 2분 캐시를 공유해 API를 한 번만 친다."""
    resp = requests.get(_NASDAQ_SCREEN_URL, headers=_NASDAQ_HEADERS, timeout=25)
    resp.raise_for_status()
    rows = (resp.json().get("data") or {}).get("rows") or []
    out = []
    for r in rows:
        price = _num_or_none(r.get("lastsale"))
        if price is None:
            continue
        out.append({
            "symbol": r.get("symbol", ""),
            "shortName": r.get("name", ""),
            "regularMarketPrice": price,
            "regularMarketChangePercent": _num_or_none(r.get("pctchange")) or 0,
            "regularMarketVolume": int(_num_or_none(r.get("volume")) or 0),
            "marketCap": _num_or_none(r.get("marketCap")) or 0,
            "fullExchangeName": "NASDAQ",
        })
    if not out:
        raise RuntimeError("Nasdaq 스크리너 응답이 비어 있습니다")
    return out


@st.cache_data(ttl=120, show_spinner=False)
def fetch_top_gainers(min_pct: float, min_price: float, max_price: float,
                       min_volume: int, limit: int = 40) -> list:
    """
    Yahoo Finance 공식 스크리너(yf.screen)로 조건에 맞는 급등주를 조회합니다.
    실시간(지연 가능) 시세 기준 상승률/거래량/주가 조건으로 필터링.
    이후 enrich_screener_results()에서 RSI·거래대금 등 상세 지표를 추가로 병합하므로,
    후속 필터링(중국계 제외/동전주 제외 등)에서 걸러질 종목을 감안해 넉넉하게 조회합니다.
    """
    try:
        query = EquityQuery('and', [
            EquityQuery('gt',  ['percentchange',   min_pct]),
            EquityQuery('gte', ['intradayprice',   min_price]),
            EquityQuery('lte', ['intradayprice',   max_price]),
            EquityQuery('gt',  ['dayvolume',       min_volume]),
            EquityQuery('eq',  ['region',          'us']),
        ])
        try:
            result = _yf_screen(query, 'percentchange', False, limit)
        except Exception as _se:
            # 야후 스크리너가 막히면 Nasdaq 폴백 (나스닥 상장만, 같은 조건으로 거른다)
            _log_err("fetch_top_gainers:yahoo_failed_nasdaq_fallback", _se)
            _nq = [q for q in _nasdaq_screener_rows()
                   if (q.get("regularMarketChangePercent") or 0) > min_pct
                   and min_price <= (q.get("regularMarketPrice") or 0) <= max_price
                   and (q.get("regularMarketVolume") or 0) > min_volume]
            _nq.sort(key=lambda q: q.get("regularMarketChangePercent") or 0, reverse=True)
            result = {"quotes": _nq[:limit]}
        if not isinstance(result, dict) or 'quotes' not in result:
            raise RuntimeError("야후 스크리너 응답 없음(요청 제한 또는 필드 변경 가능성)")
        quotes = result.get('quotes') or []
        out = []
        for q in quotes:
            out.append({
                "ticker":     q.get("symbol", ""),
                "name":       q.get("shortName") or q.get("longName") or "",
                "price":      q.get("regularMarketPrice", 0) or 0,
                "pct_change": q.get("regularMarketChangePercent", 0) or 0,
                "volume":     q.get("regularMarketVolume", 0) or 0,
                "market_cap": q.get("marketCap", 0) or 0,
                "exchange":   q.get("fullExchangeName", ""),
            })
        return out
    except Exception as _e:
        _log_err("fetch_top_gainers", _e)
        raise       # 예외는 st.cache_data가 저장하지 않으므로, 실패한 빈 결과가 2분간 재사용되지 않는다

def compute_pm_stats(raw):
    """1분봉(prepost 포함, 인덱스는 미국 동부 시간)에서 가장 최근 거래일의 프리마켓(04:00~09:30 ET) 통계를 계산한다.
    프리마켓 체결이 없거나 전일 정규장 종가를 못 구하면 None. 반환 키:
      pm_gap(전일 종가 대비 %), pm_price(마지막 체결가), pm_high, pm_volume(누적),
      pm_vwap(거래량 가중 평균가), pm_last_min(마지막 체결 분봉의 ET 하루 중 분), pm_vol_30(최근 30분 거래량),
      pm_active60(최근 60분 중 거래가 있었던 분 수), prev_close"""
    if raw is None or raw.empty:
        return None
    raw = raw.copy()
    raw.index = pd.to_datetime(raw.index)
    mins = np.asarray(raw.index.hour * 60 + raw.index.minute)      # 하루 중 몇 분째인지 (ET)
    dates = np.array(raw.index.date)
    latest = dates.max()
    pre_mask = (dates == latest) & (mins >= 240) & (mins < 570)     # 04:00~09:30
    pre = raw[pre_mask]
    prev_reg = raw[(dates < latest) & (mins >= 570) & (mins < 960)]  # 이전 거래일 정규장
    if pre.empty or prev_reg.empty:
        return None
    prev_close = float(prev_reg["Close"].iloc[-1])
    if prev_close <= 0:
        return None
    pre_mins = mins[pre_mask]
    vol = pre["Volume"].astype(float).to_numpy()
    vsum = float(vol.sum())
    tp = ((pre["High"] + pre["Low"] + pre["Close"]) / 3.0).to_numpy()
    last_min = int(pre_mins.max())
    last_px = float(pre["Close"].iloc[-1])
    return {
        "pm_gap": (last_px / prev_close - 1) * 100,
        "pm_price": last_px,
        "pm_high": float(pre["High"].max()),
        "pm_volume": int(vsum),
        "pm_vwap": (float((tp * vol).sum() / vsum) if vsum > 0 else None),
        "pm_last_min": last_min,
        "pm_vol_30": float(vol[pre_mins >= last_min - 29].sum()),
        "pm_active60": int((vol[pre_mins >= last_min - 59] > 0).sum()),
        "prev_close": prev_close,
    }


@st.cache_data(ttl=60, show_spinner=False)
def fetch_premarket_gappers(min_gap: float, min_price: float, max_price: float,
                            min_pm_volume: int, max_cap_m: int = 0, limit: int = 150) -> list:
    """
    프리마켓(04:00~09:30 ET) 갭 상승 종목을 찾습니다.

    왜 따로 만들었나? 기존 1차 검색(yf.screen의 등락률)은 정규장 기준이라
    장 시작 전에는 '어제' 등락률이 나옵니다. 그래서 다음 2단계로 찾습니다.
      1단계) 야후 스크리너로 후보 종목 수집 (주가 범위 · 3개월 평균거래량 20만 주 이상 · 시총 상한)
             - 어제 상승률 순 + 평균거래량 순, 두 목록을 합쳐 넉넉히 모음
      2단계) 후보마다 프리마켓 1분봉을 받아 '전일 종가 대비 갭 %'와 '프리마켓 누적 거래량'을 직접 계산
    반환 행의 pct_change = 프리마켓 갭(%), volume = 프리마켓 거래량 → 기존 표/점수 로직을 그대로 재사용.
    야후 필드/응답이 바뀌면 후보 수가 줄 수 있어, 실패 시 서버 로그에 원인을 남깁니다.
    """
    conds = [
        EquityQuery('eq', ['region', 'us']),
        EquityQuery('is-in', ['exchange', 'NMS', 'NGM', 'NCM', 'NYQ', 'ASE']),
        EquityQuery('gte', ['intradayprice', min_price]),
        EquityQuery('lte', ['intradayprice', max_price * 1.5]),   # 갭 전 가격이 범위 밖일 수 있어 여유를 둠
        EquityQuery('gt', ['avgdailyvol3m', 200_000]),
    ]
    if max_cap_m and max_cap_m > 0:
        conds.append(EquityQuery('lte', ['intradaymarketcap', int(max_cap_m) * 1_000_000]))
    query = EquityQuery('and', conds)

    cand = {}
    _screen_errs = []
    for sort_field in ('percentchange', 'avgdailyvol3m'):
        try:
            res = _yf_screen(query, sort_field, False, 100)
            for q in (res or {}).get('quotes', []):
                sym = q.get('symbol')
                if sym and sym not in cand:
                    cand[sym] = q
        except Exception as _e:
            _screen_errs.append(_e)
            _log_err("fetch_premarket_gappers:screen:" + sort_field, _e)
    if not cand:
        if _screen_errs:
            # 야후가 막히면 Nasdaq 풀로 대체 (avg3m 필터는 없고 가격·거래량으로만 거른다)
            try:
                _pool = [q for q in _nasdaq_screener_rows()
                         if min_price <= (q.get("regularMarketPrice") or 0) <= max_price * 1.5
                         and (q.get("regularMarketVolume") or 0) > 0]
                _pool.sort(key=lambda q: q.get("regularMarketVolume") or 0, reverse=True)
                for q in _pool:
                    sym = q.get('symbol')
                    if sym and sym not in cand:
                        cand[sym] = q
            except Exception as _ne:
                _log_err("fetch_premarket_gappers:nasdaq_fallback", _ne)
        if not cand:
            if _screen_errs:
                raise RuntimeError("프리마켓 후보 스크리너 실패: " + _redact(_screen_errs[0]))
            return []

    _pm_errs = []

    def _pm_stats(sym: str):
        """한 종목의 프리마켓 통계(compute_pm_stats). 프리마켓 거래가 없으면 None."""
        try:
            return compute_pm_stats(yf.Ticker(sym).history(period="5d", interval="1m", prepost=True))
        except Exception as _e:
            _pm_errs.append(_e)
            _log_err("fetch_premarket_gappers:" + sym, _e)
            return None

    syms = list(cand.keys())[:limit * 2]
    with ThreadPoolExecutor(max_workers=8) as ex:
        stats = list(ex.map(_pm_stats, syms))
    if syms and len(_pm_errs) >= max(3, len(syms) * 0.5):      # 절반 이상 조회 실패 = 요청 제한 등. 빈 결과를 캐시하지 않는다
        raise RuntimeError(f"프리마켓 1분봉 조회 {len(_pm_errs)}/{len(syms)}건 실패(야후 요청 제한 가능성): " + _redact(_pm_errs[0]))

    out = []
    for sym, st_ in zip(syms, stats):
        if not st_:
            continue
        # 프리마켓 현재가가 요청한 가격 범위 안인 종목만, 갭/거래량 기준 통과만
        if not (min_price <= st_["pm_price"] <= max_price):
            continue
        if st_["pm_gap"] < min_gap or st_["pm_volume"] < min_pm_volume:
            continue
        q = cand[sym]
        out.append({
            "ticker": sym,
            "name": q.get("shortName") or q.get("longName") or "",
            "price": st_["pm_price"],
            "pct_change": st_["pm_gap"],        # 표/점수에서 등락률 자리에 프리마켓 갭을 넣는다
            "volume": st_["pm_volume"],         # 거래량 자리에 프리마켓 거래량
            "market_cap": q.get("marketCap", 0) or 0,
            "exchange": q.get("fullExchangeName", ""),
            "pm_gap": st_["pm_gap"],
            "pm_volume": st_["pm_volume"],
            "pm_high": st_["pm_high"],
            "pm_vwap": st_["pm_vwap"],
            "pm_last_min": st_["pm_last_min"],
            "pm_vol_30": st_["pm_vol_30"],
            "pm_active60": st_["pm_active60"],
        })
    out.sort(key=lambda r: r["pm_gap"], reverse=True)
    return out[:limit]


@st.cache_data(ttl=120, show_spinner=False)
def fetch_volume_surge_candidates(min_price: float, max_price: float,
                                   min_day_volume: int, limit: int = 250) -> list:
    """
    거래량 급증(최근 3일 평균 / 최근 3개월 평균 비율) 스크리너의 1차 후보군을 조회합니다.

    Yahoo 공식 스크리너(yf.screen)에는 "N일 평균 대비 배율" 같은 비율 필드가
    없으므로, 1차로는 나스닥 상장(NMS/NGM/NCM) 종목 중 당일 거래량이 많은
    순으로 넉넉히(기본 250개) 후보를 뽑아온 뒤, enrich_screener_results()에서
    실제 과거 OHLCV를 내려받아 3일/3개월 평균 거래량 비율을 정밀 계산합니다.
    """
    try:
        query = EquityQuery('and', [
            EquityQuery('is-in', ['exchange', 'NMS', 'NGM', 'NCM']),
            EquityQuery('gte', ['intradayprice', min_price]),
            EquityQuery('lte', ['intradayprice', max_price]),
            EquityQuery('gt',  ['dayvolume',     min_day_volume]),
        ])
        try:
            result = _yf_screen(query, 'dayvolume', False, limit)
        except Exception as _se:
            # 야후 스크리너가 막히면 Nasdaq 폴백 (나스닥 상장만, 같은 조건으로 거른다)
            _log_err("fetch_volume_surge_candidates:yahoo_failed_nasdaq_fallback", _se)
            _nq = [q for q in _nasdaq_screener_rows()
                   if min_price <= (q.get("regularMarketPrice") or 0) <= max_price
                   and (q.get("regularMarketVolume") or 0) > min_day_volume]
            _nq.sort(key=lambda q: q.get("regularMarketVolume") or 0, reverse=True)
            result = {"quotes": _nq[:limit]}
        if not isinstance(result, dict) or 'quotes' not in result:
            raise RuntimeError("야후 스크리너 응답 없음(요청 제한 또는 필드 변경 가능성)")
        quotes = result.get('quotes') or []
        out = []
        for q in quotes:
            out.append({
                "ticker":     q.get("symbol", ""),
                "name":       q.get("shortName") or q.get("longName") or "",
                "price":      q.get("regularMarketPrice", 0) or 0,
                "pct_change": q.get("regularMarketChangePercent", 0) or 0,
                "volume":     q.get("regularMarketVolume", 0) or 0,
                "market_cap": q.get("marketCap", 0) or 0,
                "exchange":   q.get("fullExchangeName", ""),
            })
        return out
    except Exception as _e:
        _log_err("fetch_volume_surge_candidates", _e)
        raise

def _vol_ma20_prev(df: pd.DataFrame) -> float:
    """전일 기준 20일 평균 거래량(당일 제외). 당일 거래량이 폭발하면 당일을 포함한
    평균(VOL_MA20 당일값)도 같이 커져 비율이 축소되므로, 전일 행의 VOL_MA20을 쓴다.
    전일값이 없거나 0이면 당일값, 그것도 없으면 1로 폴백한다."""
    try:
        if df is not None and len(df) >= 2 and "VOL_MA20" in df.columns:
            v = float(df["VOL_MA20"].iloc[-2])
            if pd.notna(v) and v > 0:
                return v
        if df is not None and len(df) >= 1 and "VOL_MA20" in df.columns:
            v = float(df["VOL_MA20"].iloc[-1])
            if pd.notna(v) and v > 0:
                return v
    except Exception:
        pass
    return 1.0


def _fmt_vol_ratio(ratio: float) -> str:
    """거래량 MA20 대비 비율 표시. 100배(10,000%) 이상이면 배율로, 그 미만이면 %로 표시한다."""
    try:
        r = float(ratio)
    except Exception:
        return "—"
    if r >= 10000:
        return f"{r / 100:,.0f}배"
    return f"{r:,.0f}%"


@st.cache_data(ttl=120, show_spinner=False)
def enrich_screener_results(tickers: tuple) -> dict:
    """
    검색기 1차 결과(tickers)를 받아 종목별 상세 지표를 ThreadPoolExecutor로 병렬 수집합니다.
    - RSI(14), 전일 대비 거래량 비율(%), 20일 거래량 MA 대비 비율(%)
    - 당일 거래대금(억원 환산, 실시간 환율 적용)
    - 국가(중국/홍콩 여부) — 리스크 스크리닝용
    - 나스닥 최소호가($1) 컴플라이언스 추정 (calc_nasdaq_compliance 재사용)
    fetch_history / fetch_ticker_info는 이미 개별적으로 st.cache_data 캐싱되어 있으므로
    여기서는 병렬 호출만 담당하고 이중 캐싱하지 않습니다.
    """
    usd_krw = fetch_usd_to_krw()

    def _enrich_one(ticker: str) -> dict:
        try:
            hist = fetch_history(ticker)
            if hist.empty or len(hist) < 2:
                return {"ticker": ticker, "error": True}
            hist = calc_indicators(hist.dropna())
            today     = hist.iloc[-1]
            yesterday = hist.iloc[-2]

            rsi_val = today['RSI']
            rsi     = round(float(rsi_val), 1) if pd.notna(rsi_val) else None

            vol_ratio = (today['Volume'] / yesterday['Volume'] * 100) if yesterday['Volume'] else 0
            vol_ma20  = _vol_ma20_prev(hist)
            vol_ma20_ratio = (today['Volume'] / vol_ma20) * 100

            # #신규 최근 3일 평균 거래량 vs 최근 3개월(약 63거래일) 평균 거래량 비율
            # — 거래량 급증 스크리너("3개월 평균 대비 3일 거래량 N배") 용.
            vol_3d = float(hist['Volume'].tail(3).mean()) if len(hist) >= 3 else 0.0
            vol_3m_window = hist['Volume'].tail(63) if len(hist) >= 20 else hist['Volume']
            vol_3m = float(vol_3m_window.mean()) if len(vol_3m_window) > 0 else 0.0
            vol_surge_ratio = round(vol_3d / vol_3m, 2) if vol_3m > 0 else 0.0

            trading_value_usd     = today['Close'] * today['Volume']
            trading_value_krw_eok = (trading_value_usd * usd_krw) / 100_000_000

            info      = fetch_ticker_info(ticker)
            country   = str(info.get("country") or "").strip()
            is_china  = country in {"China", "Hong Kong"}

            nasdaq_risk = calc_nasdaq_compliance(hist, today['Close'])

            # ── 소형 저유통주 단타용 지표 ─────────────────────────
            # 유통주식수(floatShares): 없으면 None으로 두어 "모름"을 표시한다
            float_shares = info.get("floatShares") or None
            market_cap = info.get("marketCap") or None
            # 플로트 회전율(%) = 당일 거래량 ÷ 유통주식수 × 100
            float_turnover = (float(today['Volume']) / float(float_shares) * 100) if float_shares else None
            # 공매도 비율(%) — yfinance는 0.12 같은 소수로 주므로 100을 곱한다 (갱신이 느려 참고용)
            _spf = info.get("shortPercentOfFloat")
            short_pct = round(float(_spf) * 100, 1) if _spf else None

            # 호가 스프레드(%) — 넓으면 체결 손실이 커서 단타에 불리 (장 마감 후에는 값이 없을 수 있음)
            _bid, _ask = info.get("bid") or 0, info.get("ask") or 0
            spread_pct = ((_ask - _bid) / ((_ask + _bid) / 2) * 100) if (_bid and _ask and _ask >= _bid) else None

            return {
                "ticker":            ticker,
                "rsi":               rsi,
                "vol_ratio":         round(vol_ratio, 0),
                "vol_ma20_ratio":    round(vol_ma20_ratio, 0),
                "vol_3d":            round(vol_3d, 0),
                "vol_3m":            round(vol_3m, 0),
                "vol_surge_ratio":   vol_surge_ratio,
                "trading_value_eok": round(trading_value_krw_eok, 1),
                "is_china":          is_china,
                "country":           country,
                "sector":            info.get("sector") or "",
                "nasdaq_risk":       nasdaq_risk,
                "float_shares":      float_shares,
                "market_cap_info":   market_cap,
                "float_turnover":    round(float_turnover, 1) if float_turnover is not None else None,
                "short_pct":         short_pct,
                # ── 셋업 점수용: 일봉 마지막 2개 행 정보 (장 시작 전/후에 따라 '전일'이 달라 둘 다 저장) ──
                "atr":               calc_atr(hist),
                "avg_vol20":         float(today['VOL_MA20']) if pd.notna(today['VOL_MA20']) else None,
                "last_high":         float(today['High']),
                "prev2_high":        float(yesterday['High']),
                "last_close":        float(today['Close']),
                "prev2_close":       float(yesterday['Close']),
                "last_pct":          float((today['Close'] / yesterday['Close'] - 1) * 100),
                "last_date":         pd.to_datetime(hist.index[-1]).date(),
                "spread_pct":        spread_pct,
                "error":             False,
            }
        except Exception as _e:
            _log_err("enrich_screener_results", _e)
            return {"ticker": ticker, "error": True, "reason": _classify_error(_e)}

    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(_enrich_one, tickers))

    return {r["ticker"]: r for r in results}

@st.cache_data(ttl=300, show_spinner=False)
@st.cache_data(ttl=900, show_spinner=False)
def fetch_sector_data() -> list:
    """11개 섹터 ETF의 당일/1주/1개월 수익률을 병렬로 수집 (15분 캐시 — 히트맵·통합 스캔 공용)"""
    def _fetch_one(etf_tuple):
        ticker_sym, sector_name = etf_tuple
        try:
            hist = yf.Ticker(ticker_sym).history(period="3mo")
            if hist.empty or len(hist) < 2:
                return None
            hist = hist.dropna()
            close = hist['Close']
            d1_pct  = (close.iloc[-1] - close.iloc[-2]) / close.iloc[-2] * 100
            w1_pct  = (close.iloc[-1] - close.iloc[-6]) / close.iloc[-6] * 100  if len(close) >= 6  else 0
            m1_pct  = (close.iloc[-1] - close.iloc[-22]) / close.iloc[-22] * 100 if len(close) >= 22 else 0
            return {
                "ticker":  ticker_sym,
                "sector":  sector_name,
                "d1":      round(d1_pct, 2),
                "w1":      round(w1_pct, 2),
                "m1":      round(m1_pct, 2),
                "price":   round(close.iloc[-1], 2),
            }
        except Exception as _e:
            _log_err("fetch_sector_data", _e)
            return None

    with ThreadPoolExecutor(max_workers=11) as ex:
        results = list(ex.map(_fetch_one, SECTOR_ETFS))
    return [r for r in results if r is not None]

@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_yahoo_news_cached(ticker: str) -> list:
    return yf.Ticker(ticker).news or []      # 실패하면 예외 → 캐시되지 않음


def fetch_yahoo_news(ticker: str) -> list:
    """yfinance 뉴스 목록. 실패(요청 제한 등)는 [] 로 돌려주되 캐시에는 남기지 않는다."""
    try:
        return _fetch_yahoo_news_cached(ticker)
    except Exception as _e:
        _log_err("fetch_yahoo_news", _e)
        return []

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_ticker_info(ticker: str) -> dict:
    """
    yfinance .info 딕셔너리를 TTL 1시간으로 캐싱합니다.
    매 리렌더링마다 네트워크 요청이 발생하던 성능 저하를 방지합니다.
    실패 시 빈 딕셔너리를 반환하여 호출부에서 .get() 사용이 안전합니다.
    """
    try:
        return yf.Ticker(ticker).info or {}
    except Exception as _e:
        _log_err("fetch_ticker_info", _e)
        return {}

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_spike_history(ticker: str) -> pd.DataFrame:
    """
    상장 이후 전체 기간(period='max')을 조회해 하루 등락률이 +100% 이상이었던
    날짜들을 찾습니다. 급등주는 종종 상장 초기~단기간에 여러 번의 100%+ 급등을
    겪으므로, 차트용 1년치 데이터(fetch_history)와는 별도로 전체 기간을 조회합니다.
    """
    try:
        df = yf.Ticker(ticker).history(period="max")
        if df.empty or len(df) < 2:
            return pd.DataFrame()
        df = df.dropna(subset=["Close"])
        df["PctChange"] = df["Close"].pct_change() * 100
        spikes = df[df["PctChange"] >= 100].copy()
        spikes = spikes[["Close", "PctChange", "Volume"]].sort_index(ascending=False)
        return spikes
    except Exception as _e:
        _log_err("fetch_spike_history", _e)
        return pd.DataFrame()

@st.cache_data(ttl=3600, show_spinner=False)
def fetch_offering_history(ticker: str) -> list:
    """
    야후 파이낸스가 제공하는 SEC 공시 목록(Ticker.sec_filings)에서
    유상증자/오퍼링과 직접 관련된 서식(S-1, S-3, 424B 시리즈 등)만 필터링합니다.
    실제 공모 여부·금액까지는 알 수 없으므로 '오퍼링 가능성이 있는 공시' 목록입니다.
    """
    try:
        filings = yf.Ticker(ticker).sec_filings
        if not filings:
            return []
        results = []
        for f in filings:
            ftype = (f.get("type") or "").upper().strip()
            if ftype in OFFERING_FORM_TYPES:
                exhibits = f.get("exhibits") or []
                url = f.get("edgarUrl") or (exhibits[0].get("url") if exhibits else "") or ""
                results.append({
                    "date":  f.get("date", "") or "",
                    "type":  f.get("type", "") or ftype,
                    "title": f.get("title", "") or f.get("type", ""),
                    "url":   url,
                })
        results.sort(key=lambda x: x["date"], reverse=True)
        return results
    except Exception as _e:
        _log_err("fetch_offering_history", _e)
        return []

def calc_nasdaq_compliance(hist: pd.DataFrame, today_close: float) -> dict:
    """
    나스닥 최소 호가 요건(Listing Rule 5550(a)(2)) 관련 잔여 유예기간을 추정합니다.
    - 종가가 30 연속 영업일 동안 $1 미만이면 결핍통지(Deficiency Notice) 대상이 되고,
      통지일로부터 180일(캘린더 기준)의 유예기간이 주어지는 것이 일반적인 규정입니다.
    - 실제 통지 발송 여부·정확한 날짜는 공개 시세 데이터만으로는 알 수 없으므로,
      본 계산은 가격 데이터 기반의 '추정치'이며 공식 컴플라이언스 확인을 대체하지 않습니다.
    """
    if today_close is None or today_close >= NASDAQ_MIN_BID:
        return {"applicable": False}

    closes = hist["Close"].dropna()
    if closes.empty:
        return {"applicable": False}

    # 최근 종가부터 역순으로 연속 $1 미만 영업일 수 계산
    streak = 0
    streak_start_idx = None
    for i in range(len(closes) - 1, -1, -1):
        if closes.iloc[i] < NASDAQ_MIN_BID:
            streak += 1
            streak_start_idx = i
        else:
            break

    if streak_start_idx is None:
        return {"applicable": False}

    if streak >= NASDAQ_DEFICIENCY_DAYS:
        # 연속 30영업일째 되는 날 결핍통지가 발송되었다고 가정
        notice_idx      = streak_start_idx + NASDAQ_DEFICIENCY_DAYS - 1
        notice_date_est = closes.index[notice_idx].date()
        deadline_est     = notice_date_est + timedelta(days=NASDAQ_CURE_PERIOD_DAYS)
        days_left        = (deadline_est - datetime.now().date()).days
        return {
            "applicable":      True,
            "phase":           "notice_issued_est",
            "streak_days":     streak,
            "notice_date_est": notice_date_est,
            "deadline_est":    deadline_est,
            "days_left":       days_left,
        }
    else:
        return {
            "applicable":     True,
            "phase":          "counting",
            "streak_days":    streak,
            "days_to_notice": NASDAQ_DEFICIENCY_DAYS - streak,
        }
# ════════════════════════════════════════════════════════════════
# Part 4 / 리버스 스플릿 감지 ~ 종합점수 계산
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 주식병합(리버스 스플릿) 예정 뉴스 감지
# ════════════════════════════════════════════════════════════════
_REVERSE_SPLIT_PATTERNS = [
    re.compile(r"reverse\s+stock\s+split", re.I),
    re.compile(r"reverse\s+split", re.I),
    re.compile(r"주식\s*병합"),
    re.compile(r"역병합"),
    re.compile(r"리버스\s*스플릿"),
]

_RATIO_PATTERN = re.compile(r"(\d+)\s*[-: ]?\s*(?:for|대)\s*[-: ]?\s*(\d+)", re.I)

_EFFECTIVE_DATE_PATTERNS = [
    re.compile(r"effective\s+(?:as\s+of\s+|on\s+)?([A-Za-z]+\s+\d{1,2},?\s+\d{4})", re.I),
    re.compile(r"effective\s+(?:as\s+of\s+|on\s+)?(\d{1,2}/\d{1,2}/\d{2,4})", re.I),
    re.compile(r"(?:effective|시행일?|적용일?)\s*[:\-]?\s*(\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2})"),
]

def detect_reverse_split_news(news_items: list) -> list:
    """
    뉴스 제목(한글 번역본 + 영문 원문)에서 리버스 스플릿(주식병합) 관련
    키워드를 감지하고, 가능한 경우 정규식으로 병합 비율과 시행(effective)일을
    함께 추출합니다. 원문에 명시적인 날짜가 없으면 시행일은 None으로 남기고
    뉴스 게재일(date)만 표시합니다 — 실제 시행일은 원문 확인이 필요합니다.
    """
    results = []
    for n in news_items:
        text = " ".join(filter(None, [n.get("title", ""), n.get("title_en", "")]))
        if not text or not any(p.search(text) for p in _REVERSE_SPLIT_PATTERNS):
            continue

        ratio_match = _RATIO_PATTERN.search(text)
        ratio = f"{ratio_match.group(1)}-for-{ratio_match.group(2)}" if ratio_match else None

        eff_date = None
        for p in _EFFECTIVE_DATE_PATTERNS:
            m = p.search(text)
            if m:
                eff_date = m.group(1)
                break

        results.append({
            "date":           n.get("date", ""),
            "title":          n.get("title", "") or n.get("title_en", ""),
            "title_en":       n.get("title_en", ""),
            "link":           n.get("link", ""),
            "ratio":          ratio,
            "effective_date": eff_date,
        })
    return results

# ════════════════════════════════════════════════════════════════
# 합병 · 인수 · 파산 이벤트 신호
#   뉴스 제목(최근 14일)과 SEC 공시 서식(최근 30일)에서 키워드·서식 종류로 자동 감지한다.
#   키워드 기반이라 다른 회사 소식이 섞이거나 오탐이 있을 수 있어 원문 확인이 필요하다.
# ════════════════════════════════════════════════════════════════
EVENT_NEWS_DAYS = 14
EVENT_SEC_DAYS = 30
EVENT_ORDER = ["bankruptcy", "distress", "target", "merger", "acquisition"]   # 심각도 순
EVENT_LABELS = {          # (신호 토큰, 한글명)
    "bankruptcy":  ("파산", "파산"),
    "distress":    ("파산위험", "파산위험"),
    "target":      ("피인수", "피인수"),
    "merger":      ("합병", "합병"),
    "acquisition": ("인수", "인수"),
}

# 'Foo Acquisition Corp'(SPAC 이름), 'Merger Sub' 같은 상호는 합병·인수 소식이 아니므로 먼저 지운다
_EV_STRIP = re.compile(
    r"\b[\w&.'\-]+\s+(?:acquisition|merger)\s+(?:corp(?:oration)?|co|company|holdings?|ltd|limited|inc|sub(?:sidiary)?)\b\.?",
    re.I)
_EV_BANKRUPT = [re.compile(p, re.I) for p in (
    r"\bbankrupt(?:cy|cies)?\b", r"\bchapter\s*(?:7|11)\b", r"\binsolven(?:cy|t)\b",
    r"\breceivership\b", r"\bvoluntary liquidation\b", r"\bplan of (?:complete )?liquidation\b",
    r"\bliquidat(?:e|ing) (?:the )?company\b")]
_EV_DISTRESS = [re.compile(p, re.I) for p in (
    r"\bgoing[\s-]concern\b", r"\bsubstantial doubt\b", r"\bdelist(?:ing|ed|s)?\b",
    r"\bwind(?:ing)?[\s-]*(?:down|up)\b", r"\bcease[sd]? operations\b")]
_EV_TARGET = [re.compile(p, re.I) for p in (
    r"\bto be (?:acquired|bought|purchased|taken private)\b", r"\bacquired by\b",
    r"\btake[\s-]private\b", r"\bgo(?:ing)?[\s-]private\b", r"\bbuyout\b", r"\btender offer\b",
    r"\bunsolicited (?:offer|proposal|bid)\b")]
_EV_MERGER = [re.compile(p, re.I) for p in (
    r"\bmerg(?:e|er|ers|es|ed|ing)\b", r"\bbusiness combination\b")]
_EV_ACQ_ACTIVE = re.compile(
    r"\b(?:to|will|agrees to|agreed to|completes?|completed|completing|announces?|announced)\s+(?:the\s+)?acquir(?:e|es|ing|ed)\b"
    r"|\bacquires\b|\bacquisition of\b", re.I)
_EV_ACQ_ANY = re.compile(r"\bacquir(?:e|es|ed|ing)\b|\bacquisitions?\b|\btakeover\b", re.I)


def classify_event_text(text) -> list:
    """뉴스 제목 한 줄에서 이벤트 종류(bankruptcy/distress/target/merger/acquisition)를 찾는다."""
    t = _EV_STRIP.sub(" ", str(text or ""))
    cats = []
    if any(p.search(t) for p in _EV_BANKRUPT):
        cats.append("bankruptcy")
    elif any(p.search(t) for p in _EV_DISTRESS):          # 파산이 확정이면 위험 표시는 생략
        cats.append("distress")
    is_target = any(p.search(t) for p in _EV_TARGET)
    if is_target:
        cats.append("target")
    if any(p.search(t) for p in _EV_MERGER):
        cats.append("merger")
    if _EV_ACQ_ACTIVE.search(t) or (not is_target and _EV_ACQ_ANY.search(t)):
        cats.append("acquisition")
    return cats


def classify_sec_form(form_type):
    """SEC 공시 서식 종류로 이벤트를 분류한다. 해당 없으면 None.
    · 합병: S-4/F-4(합병 주식 등록), PREM14A/DEFM14A(합병 위임장), 425(합병 관련 커뮤니케이션)
    · 피인수: 공개매수(SC TO-T/TO-C), 대상회사 의견(SC 14D9), 비상장 전환(SC 13E3)
    · 파산위험: Form 25(상장폐지 통지), Form 15(등록 말소)"""
    t = re.sub(r"[\s\-_/]", "", str(form_type or "").upper())
    if not t:
        return None
    if t.startswith(("S4", "F4", "DEFM14", "PREM14", "425")):
        return "merger"
    if t.startswith(("SCTOT", "SCTOC", "SC14D9", "SC13E3", "SCHEDULETOT", "SCHEDULETOC",
                     "SCHEDULE14D9", "SCHEDULE13E3")):
        return "target"
    if t in {"25", "25NSE", "25NSEA"} or t.startswith(("1512", "1515", "15F")):
        return "distress"
    return None


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_sec_filings(ticker: str) -> list:
    """야후가 제공하는 최근 SEC 공시 목록을 (date, type, title, url)로 정리해 캐싱."""
    try:
        filings = yf.Ticker(ticker).sec_filings or []
    except Exception as _e:
        _log_err("fetch_sec_filings:" + ticker, _e)
        return []
    out = []
    for f in filings:
        exhibits = f.get("exhibits") or []
        url = f.get("edgarUrl") or (exhibits[0].get("url") if exhibits else "") or ""
        out.append({"date": f.get("date"), "type": f.get("type") or "",
                    "title": f.get("title") or "", "url": url})
    return out


def _news_dt(raw):
    """yfinance 뉴스 항목의 게재 시각(UTC Timestamp). 알 수 없으면 None."""
    try:
        content = raw.get("content", raw) if isinstance(raw, dict) else {}
        v = content.get("pubDate") or content.get("displayTime")
        if v:
            return pd.to_datetime(v, utc=True)
        ts = raw.get("providerPublishTime") or content.get("providerPublishTime")
        if ts:
            return pd.to_datetime(int(ts), unit="s", utc=True)
    except Exception:
        pass
    return None


def detect_corporate_events(ticker: str, news_days: int = EVENT_NEWS_DAYS,
                            sec_days: int = EVENT_SEC_DAYS) -> dict:
    """최근 뉴스 제목 + SEC 공시 서식에서 합병·인수·피인수·파산·파산위험 이벤트를 감지한다.
    반환: {"signals": ["파산", ...], "counts": {카테고리: 건수}, "items": [{category, date, title, source, link}]}"""
    now = pd.Timestamp.now(tz="UTC")
    epoch = pd.Timestamp("1970-01-01", tz="UTC")
    items = []
    try:
        for raw in fetch_yahoo_news(ticker) or []:
            p = parse_yahoo_news_item(raw)
            dt = _news_dt(raw)
            if dt is not None and (now - dt) > pd.Timedelta(days=news_days):
                continue
            for cat in classify_event_text(p.get("title", "")):
                items.append({"category": cat, "date": dt.strftime("%Y-%m-%d") if dt is not None else "",
                              "title": p.get("title", ""), "source": "뉴스",
                              "link": p.get("link", ""), "_dt": dt})
    except Exception as _e:
        _log_err("detect_events_news:" + ticker, _e)
    try:
        for f in fetch_sec_filings(ticker) or []:
            cat = classify_sec_form(f.get("type"))
            if not cat:
                continue
            dt = pd.to_datetime(f.get("date"), utc=True, errors="coerce")
            dt = None if pd.isna(dt) else dt
            if dt is not None and (now - dt) > pd.Timedelta(days=sec_days):
                continue
            ftype = str(f.get("type") or "").strip()
            title = f"SEC {ftype}" + (f" — {f.get('title')}" if f.get("title") else "")
            items.append({"category": cat, "date": dt.strftime("%Y-%m-%d") if dt is not None else "",
                          "title": title, "source": "SEC 공시", "link": f.get("url", ""), "_dt": dt})
    except Exception as _e:
        _log_err("detect_events_sec:" + ticker, _e)

    seen, uniq = set(), []
    for it in sorted(items, key=lambda x: x["_dt"] if x["_dt"] is not None else epoch, reverse=True):
        key = (it["category"], it["title"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    for it in uniq:
        it.pop("_dt", None)
    counts = {c: sum(1 for i in uniq if i["category"] == c) for c in EVENT_ORDER}
    counts = {c: n for c, n in counts.items() if n}
    return {"signals": [EVENT_LABELS[c][0] for c in EVENT_ORDER if c in counts],
            "counts": counts, "items": uniq}


def build_event_banner_html(ev: dict) -> str:
    """이벤트가 감지됐을 때 상단 배너(HTML). 없으면 빈 문자열."""
    if not ev or not ev.get("signals"):
        return ""
    chips = "".join(
        f'<span class="signal-chip">{_html_lib.escape(EVENT_LABELS[c][0])} {ev["counts"][c]}건</span>'
        for c in EVENT_ORDER if c in ev["counts"])
    return (f'<div class="alert-banner"><div class="alert-icon">!</div><div>'
            f'<div class="alert-title">이벤트 감지 — 합병·인수·파산</div>'
            f'<div class="alert-signals">{chips}</div></div></div>')


def render_event_signals(ev: dict):
    """합병·인수·파산 이벤트 목록 카드 (감지된 뉴스/공시 제목과 링크)."""
    ui_section_header(mono_icon_badge("fire", color="#2E7CF6"),
                      "합병·인수·파산 이벤트 신호", "icon-rose", "title-rose")
    if not ev or not ev.get("items"):
        st.caption(f"최근 뉴스 {EVENT_NEWS_DAYS}일 · SEC 공시 {EVENT_SEC_DAYS}일 안에 "
                   "합병·인수·파산 관련 키워드는 감지되지 않았습니다.")
        return
    dots = {"bankruptcy": "dot-down", "distress": "dot-yellow", "target": "dot-blue",
            "merger": "dot-blue", "acquisition": "dot-blue"}
    rows = ""
    for it in ev["items"][:8]:
        title = _html_lib.escape(str(it.get("title", "")))
        link = str(it.get("link") or "")
        if link.startswith(("http://", "https://")):
            title = (f'<a href="{_html_lib.escape(link, quote=True)}" target="_blank" rel="noopener" '
                     f'style="color:inherit;text-decoration:underline;">{title}</a>')
        label = _html_lib.escape(EVENT_LABELS[it["category"]][1])
        rows += (f"<div class='status-item'><div class='status-dot {dots[it['category']]}'></div>"
                 f"<div class='status-text'><strong>{label}</strong> · {it.get('date') or '날짜 미상'} · "
                 f"{_html_lib.escape(it.get('source', ''))} — {title}</div></div>")
    st.markdown(
        '<div class="glass-card"><div class="status-row" '
        f'style="flex-direction:column;align-items:stretch;gap:0.5rem;">{rows}</div></div>',
        unsafe_allow_html=True)
    st.caption("키워드·공시 서식 기반 자동 감지입니다. 다른 회사 소식이 섞이거나 오탐일 수 있으니 원문을 확인하세요.")


# ════════════════════════════════════════════════════════════════
# #개선 번역 결과 영구 캐시
# 기존엔 st.cache_data(ttl=3600)라서 1시간마다 캐시가 사라져
# 같은 뉴스 제목도 계속 재번역 요청을 보냈음 (구글 번역 비공식 API라
# 요청이 잦아질수록 차단/실패 위험이 커짐). 영어 뉴스 제목은 번역
# 결과가 바뀔 일이 없으므로, 파일(translate_cache.json)에 영구
# 저장해 앱을 재시작해도 동일 문장은 다시 번역하지 않도록 한다.
# ════════════════════════════════════════════════════════════════
def _load_translate_cache() -> dict:
    try:
        if os.path.exists(TRANSLATE_CACHE_FILE):
            with open(TRANSLATE_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as _e:
        _log_err("_load_translate_cache", _e)
        pass
    return {}

def _save_translate_cache(cache: dict) -> None:
    try:
        with open(TRANSLATE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception as _e:
        _log_err("_save_translate_cache", _e)
        pass

def _needs_translation(text: str) -> bool:
    """티커($XXX)·URL을 뺀 뒤 영어 단어가 남아 있고 한글이 없을 때만 번역 대상."""
    plain = re.sub(r"\$[A-Za-z.\-]+|https?://\S+", " ", text or "")
    return bool(re.search(r"[A-Za-z]{3,}", plain)) and not re.search(r"[가-힣]", plain)

def _translate_via_gemini(texts: list, api_key: str) -> dict:
    """구글/마이메모리 번역이 모두 실패했을 때의 최후 수단 — Gemini로 한 번에 일괄 번역."""
    if not texts or not api_key:
        return {}
    prompt = ("다음 영어 투자자 글 목록을 자연스러운 한국어로 번역하세요. "
              "티커($XXX), 숫자, 고유명사는 그대로 두세요. "
              "입력과 같은 길이·순서의 JSON 문자열 배열만 출력하세요.\n"
              + json.dumps(texts, ensure_ascii=False))
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "maxOutputTokens": 4000,
                             "thinkingConfig": {"thinkingBudget": 0}},
    }
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           f"{CHART_ANALYSIS_MODEL}:generateContent")
    try:
        r = requests.post(url, json=payload, timeout=40,
                          headers={"x-goog-api-key": api_key})
        if r.status_code != 200:
            return {}
        parts = r.json()["candidates"][0]["content"]["parts"]
        arr = json.loads("".join(p.get("text", "") for p in parts))
        if isinstance(arr, list) and len(arr) == len(texts):
            return {t: str(k).strip() for t, k in zip(texts, arr) if str(k).strip()}
    except Exception as _e:
        _log_err("_translate_via_gemini", _e)
        pass
    return {}

@st.cache_resource
def _get_translate_store() -> dict:
    """번역 캐시 저장소 — 세션이 아닌 프로세스 전역(스레드에서도 접근 가능)."""
    loaded = _load_translate_cache()
    data = {k: v for k, v in loaded.items() if not (k == v and _needs_translation(k))}
    return {"data": data, "lock": threading.Lock()}


def translate_texts_batch(texts: list, api_key=None) -> dict:
    """
    여러 문장을 병렬 번역하고 {원문: 번역문}을 반환합니다.
    워커 스레드에서도 호출되므로 st.session_state를 쓰지 않습니다.
    api_key는 호출부(메인 스레드)에서 넘겨주세요. None이면 세션에서 읽기를 시도합니다.

    번역 API가 실패해도 원문을 성공한 번역처럼 캐시하지 않습니다.
    구글 번역 → MyMemory → (Gemini 키가 있으면) Gemini 순으로 폴백.
    """
    if api_key is None:
        try:
            api_key = st.session_state.get("gemini_api_key", "")
        except Exception:
            api_key = ""

    store = _get_translate_store()
    cache, lock = store["data"], store["lock"]

    unique_texts = list(dict.fromkeys(t for t in texts if t))
    with lock:
        to_translate = [t for t in unique_texts if t not in cache and _needs_translation(t)]

    if to_translate:
        def _do(t: str):
            try:
                out = GoogleTranslator(source='en', target='ko').translate(t)
                if out and out.strip() and out.strip() != t.strip():
                    return t, out
            except Exception as _e:
                _log_err("translate_texts_batch", _e)
            if len(t) <= 480:
                try:
                    out = MyMemoryTranslator(source='en-US', target='ko-KR').translate(t)
                    if out and out.strip() and out.strip() != t.strip():
                        return t, out
                except Exception as _e:
                    _log_err("translate_texts_batch", _e)
            return t, None

        results, failed = {}, []
        with ThreadPoolExecutor(max_workers=min(8, len(to_translate))) as ex:
            for original, translated in ex.map(_do, to_translate):
                if translated:
                    results[original] = translated
                else:
                    failed.append(original)
        if failed:
            results.update(_translate_via_gemini(failed, api_key or ""))

        with lock:
            cache.update(results)
            snapshot = dict(cache)
        _save_translate_cache(snapshot)   # 배치당 1회 저장

    with lock:
        return {t: cache.get(t, t) for t in unique_texts}

def translate_text(text: str) -> str:
    """단일 문장 번역 — 내부적으로 translate_texts_batch()를 재사용합니다."""
    if not text:
        return text
    return translate_texts_batch([text]).get(text, text)

# ════════════════════════════════════════════════════════════════
# 이벤트 빔(병합빔 / 인수빔 / 파산빔) 감지
# strong = 확정적 표현, weak = 관련 가능성(주체 확인 필요)
# ════════════════════════════════════════════════════════════════
_BEAM_RULES = {
    "병합빔": {
        "desc": "주식병합(리버스 스플릿)",
        "strong": [r"reverse\s+(?:stock\s+)?split", r"share\s+consolidation",
                   r"주식\s*병합", r"역병합", r"리버스\s*스플릿"],
        "weak": [],
    },
    "인수빔": {
        "desc": "인수·합병·공개매수",
        "strong": [r"to\s+be\s+acquired", r"acquired\s+by", r"merger\s+agreement",
                   r"tender\s+offer", r"take[-\s]?private", r"\bbuyout\b",
                   r"go(?:ing)?\s+private", r"공개매수"],
        "weak": [r"\bacquisition\b", r"\bto\s+acquire\b", r"\bacquires?\b", r"takeover",
                 r"definitive\s+agreement", r"business\s+combination", r"\bmerger\b",
                 r"인수", r"합병"],
    },
    "파산빔": {
        "desc": "파산·회생 절차",
        "strong": [r"chapter\s+(?:7|11)\b", r"files?\s+for\s+bankruptcy",
                   r"\bbankruptcy\b", r"파산", r"법정관리", r"회생\s*절차"],
        "weak": [r"insolvency", r"receivership", r"\bbankrupt\b", r"liquidation"],
    },
}
_BEAM_COMPILED = {
    k: {"desc": v["desc"],
        "strong": [re.compile(p, re.I) for p in v["strong"]],
        "weak":   [re.compile(p, re.I) for p in v["weak"]]}
    for k, v in _BEAM_RULES.items()
}


def get_beam_news(ticker: str) -> list:
    """빔 감지용 뉴스 수집: 스톡타이탄(최대 3건) + 야후 헤드라인(최대 10건, 14일 이내)."""
    items, seen = [], set()
    for n in (get_stock_titan_data(ticker) or []):
        key = (n.get("title_en") or "").lower()
        if key and key not in seen:
            seen.add(key)
            items.append({"title": n.get("title", ""), "title_en": n.get("title_en", ""),
                          "link": n.get("link", ""), "date": n.get("date", "")})
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    for raw in (fetch_yahoo_news(ticker) or [])[:10]:
        p = parse_yahoo_news_item(raw)
        title = p["title"]
        if not title or title == "제목 없음" or title.lower() in seen:
            continue
        pub = (raw.get("content", raw) or {}).get("pubDate") or ""
        try:
            if pub and datetime.fromisoformat(pub.replace("Z", "+00:00")) < cutoff:
                continue
        except Exception:
            pass
        seen.add(title.lower())
        items.append({"title": title, "title_en": title, "link": p["link"], "date": pub[:10]})
    return items


def detect_event_beams(news_items: list) -> list:
    """뉴스 제목에서 병합/인수/파산 이슈를 찾는다. 종류별로 가장 확실한(strong 우선) 1건씩 반환."""
    found = {}
    for n in news_items:
        text = " ".join(filter(None, [n.get("title", ""), n.get("title_en", "")]))
        if not text:
            continue
        for kind, rule in _BEAM_COMPILED.items():
            strong = any(p.search(text) for p in rule["strong"])
            weak = (not strong) and any(p.search(text) for p in rule["weak"])
            if not (strong or weak):
                continue
            cur = found.get(kind)
            if cur is None or (strong and not cur["strong"]):
                found[kind] = {"kind": kind, "desc": rule["desc"], "strong": strong,
                               "title": n.get("title") or n.get("title_en", ""),
                               "link": n.get("link", ""), "date": n.get("date", "")}
    return list(found.values())


def fetch_beam_titles(ticker: str) -> list:
    """스캔용 경량 뉴스 수집: 야후 헤드라인만(14일 이내). 워커 스레드에서도 호출 가능."""
    items = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    for raw in (fetch_yahoo_news(ticker) or [])[:10]:
        p = parse_yahoo_news_item(raw)
        title = p["title"]
        if not title or title == "제목 없음":
            continue
        pub = (raw.get("content", raw) or {}).get("pubDate") or ""
        try:
            if pub and datetime.fromisoformat(pub.replace("Z", "+00:00")) < cutoff:
                continue
        except Exception:
            pass
        items.append({"title": title, "title_en": title, "link": p["link"], "date": pub[:10]})
    return items


def beam_signal_text(ticker: str) -> str:
    """종목 하나의 빔 신호 문자열. 없으면 ''. 예: '병합빔 파산빔(?)'  (?)=관련 가능성"""
    try:
        evs = detect_event_beams(fetch_beam_titles(ticker))
    except Exception as _e:
        _log_err("beam_signal_text:" + ticker, _e)
        return ""
    return " ".join(f"{e['kind']}" + ("" if e["strong"] else "(?)") for e in evs)


def is_surge_candidate(pct: float, vol_ma20_r: float, gap_pct: float = 0.0) -> bool:
    return pct >= 5 or vol_ma20_r >= 200 or gap_pct >= 5


def attach_beams(rows: list, ticker_key: str, signal_key: str, cand_flags: list,
                 max_workers: int = 6, limit: int = 40) -> None:
    """cand_flags[i]가 True인 행만 병렬로 뉴스를 조회해 rows[i][signal_key]에 빔 문자열을 덧붙인다."""
    idxs = [i for i, f in enumerate(cand_flags) if f][:limit]
    if not idxs:
        return

    def _one(i):
        t = str(rows[i][ticker_key]).strip()
        return i, beam_signal_text(t)

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for i, txt in ex.map(_one, idxs):
            if txt:
                cur = rows[i].get(signal_key, "—")
                rows[i][signal_key] = txt if cur in ("—", "", None) else f"{cur} {txt}"
# ════════════════════════════════════════════════════════════════
# 재료(촉매) 분류 + 뉴스 신선도 — 단타는 "재료가 있는 종목"만 후보로 본다
# 야후 뉴스 제목의 영어 키워드로 종류를 나누고, 몇 시간 전 뉴스인지 함께 계산합니다.
# 키워드 기반 자동 분류라 오분류가 있을 수 있어 원문 확인이 필요합니다.
# ════════════════════════════════════════════════════════════════
# (분류 키, 표시 이름, 호재 여부, 정규식 목록) — 위에 있을수록 우선순위가 높다(오퍼링은 악재라 맨 앞)
_CATALYST_RULES = [
    ("offering", "오퍼링", False, [r"\boffering\b", r"\bregistered direct\b", r"\bprivate placement\b",
                                    r"\bat[\s-]the[\s-]market\b", r"\bwarrants?\b.*\bpric", r"\bpricing of\b",
                                    r"\bshelf (?:registration|offering)\b"]),
    ("fda", "FDA·임상", True, [r"\bFDA\b", r"\bclinical (?:trial|data|study)\b", r"\bphase\s*(?:1|2|3|I|II|III)\b",
                                r"\btopline\b", r"\bPDUFA\b", r"\bNDA\b", r"\bBLA\b", r"\borphan drug\b",
                                r"\bbreakthrough therapy\b", r"\bfast track\b"]),
    ("contract", "계약·수주", True, [r"\bcontracts?\b", r"\bawarded?\b", r"\bpurchase order\b", r"\bagreement\b",
                                      r"\bpartnership\b", r"\bcollaborat", r"\blicens(?:e|ing) (?:deal|agreement)\b",
                                      r"\bsecures?\b", r"\bwins?\b.*\b(?:order|contract)\b"]),
    ("earnings", "실적", True, [r"\bearnings\b", r"\bquarter(?:ly)? (?:results|revenue)\b", r"\bQ[1-4]\b",
                                r"\bguidance\b", r"\brevenue (?:grew|rose|jumps|up)\b", r"\bEPS\b"]),
    ("analyst", "애널리스트", True, [r"\bupgrad", r"\bprice target\b", r"\binitiates? coverage\b"]),
]
_CATALYST_COMPILED = [(k, label, good, [re.compile(p, re.I) for p in pats])
                      for k, label, good, pats in _CATALYST_RULES]


def classify_catalyst(text: str):
    """뉴스 제목 한 줄 → (분류 키, 표시 이름, 호재 여부). 해당 없으면 None."""
    t = str(text or "")
    for key, label, good, pats in _CATALYST_COMPILED:
        if any(p.search(t) for p in pats):
            return key, label, good
    return None


def _age_text(hours: float) -> str:
    """몇 시간 전인지 사람이 읽기 쉬운 문자열로 (예: 3시간 전, 2일 전)."""
    if hours < 1:
        return "1시간 이내"
    if hours < 48:
        return f"{hours:.0f}시간 전"
    return f"{hours / 24:.0f}일 전"


def _titan_headline_dt(link_tag):
    """StockTitan 목록의 게재 시각(UTC Timestamp). datetime 속성이 있으면 시각까지, 날짜만 있으면 그날 ET 0시로 본다."""
    parent = link_tag.parent
    for _ in range(4):
        if parent is None:
            break
        el = parent.find(attrs={"datetime": True}) or parent.find(class_=lambda x: x and any(
            kw in x.lower() for kw in ("date", "time", "published", "when")))
        if el:
            raw = (el.get("datetime") or el.text or "").strip()
            dt = pd.to_datetime(raw, errors="coerce")
            if pd.notna(dt):
                return dt.tz_convert("UTC") if dt.tzinfo else dt.tz_localize("America/New_York").tz_convert("UTC")
        parent = parent.parent
    return None


@st.cache_data(ttl=600, show_spinner=False)
def _fetch_titan_headlines_cached(ticker: str) -> list:
    url = f"https://www.stocktitan.net/overview/{ticker}/"
    resp = get_http_session().get(url, headers=_random_headers(), timeout=6)
    if resp.status_code != 200:
        raise RuntimeError(f"StockTitan HTTP {resp.status_code}")       # 실패는 캐시하지 않는다
    soup = BeautifulSoup(resp.text, "html.parser")
    pat = re.compile(rf"/news/{re.escape(ticker)}/(?!page-)[^/]+\.html$", re.IGNORECASE)
    out, seen = [], set()
    for a in soup.find_all("a", href=pat):
        title, href = a.text.strip(), a["href"]
        link = href if href.startswith("http") else "https://www.stocktitan.net" + href
        if not title or link in seen:
            continue
        seen.add(link)
        dt = _titan_headline_dt(a)
        out.append({"title": title, "link": link, "dt": dt})
        if len(out) >= 10:
            break
    return out


def fetch_titan_headlines(ticker: str) -> list:
    """StockTitan 헤드라인 [{title, link, dt}] — 번역·상세 조회 없이 목록만 (스캐너용, 가볍다). 실패하면 []."""
    try:
        return _fetch_titan_headlines_cached(ticker)
    except Exception as _e:
        _log_err("fetch_titan_headlines:" + ticker, _e)
        return []



# ════════════════════════════════════════════════════════════════
# 보도자료 와이어 RSS + SEC 8-K 피드 (재료 판정 보조 소스)
#  · 와이어: GlobeNewswire·PR Newswire 공개 RSS. 피드 하나에 최근 20건 안팎만 있어서 앱이 켜져 있는 동안
#    계속 모아 두고(7일 보관), 본문의 "(NASDAQ: XXXX)" 표기로 종목에 연결한다. 앱을 재시작하면 모은 기록은 비워진다.
#  · SEC: 종목별 8-K Atom 피드. 공시 항목 번호(Item 2.02 등)로 재료 종류를 가른다.
#    SEC 정책상 연락처가 든 User-Agent 가 필요하다 → 환경변수/Secrets 의 SEC_USER_AGENT 에 "이름 이메일" 설정.
# ════════════════════════════════════════════════════════════════
import xml.etree.ElementTree as _ET

# Business Wire 는 고정 공개 주소를 확인하지 못해 뺐다. 주소를 알면 이 목록에 추가하면 된다.
_WIRE_FEEDS = [
    ("GlobeNewswire", "https://www.globenewswire.com/RssFeed/orgclass/1"),            # 상장사 뉴스
    ("GlobeNewswire", "https://www.globenewswire.com/RssFeed"),                       # 전체
    ("GlobeNewswire", "https://www.globenewswire.com/RssFeed/subjectcode/90"),        # 임상 시험
    ("PR Newswire", "https://www.prnewswire.com/rss/news-releases-list.rss"),
    ("PR Newswire", "https://www.prnewswire.com/rss/financial-services-latest-news/financial-services-latest-news-list.rss"),
    ("PR Newswire", "https://www.prnewswire.com/rss/health-latest-news/health-latest-news-list.rss"),
]
_WIRE_KEEP_DAYS = 8
_WIRE_MIN_INTERVAL = 120          # 초 — 이보다 자주 피드를 다시 받지 않는다
_WIRE_TICKER_RE = re.compile(
    r"(?i:\b(?:NASDAQ(?:\s*(?:CM|GM|GS|Capital Market|Global Market|Global Select Market))?|NYSE(?:\s*(?:American|MKT|Arca))?"
    r"|NYSEAMERICAN|AMEX|OTCQB|OTCQX|OTC\s*(?:Pink|Markets)?))\s*[:：]\s*([A-Z]{1,5}(?:[.\-][A-Z])?)\b")


@st.cache_resource
def _wire_store() -> dict:
    return {"lock": threading.Lock(), "items": {}, "last": 0.0, "fail": [], "ok": 0}


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _norm_ticker(t: str) -> str:
    return str(t or "").upper().replace("-", ".").strip()


def parse_feed_entries(xml_bytes: bytes) -> list:
    """RSS(<item>)·Atom(<entry>) 공통 파서 → [{title, link, desc, cats, date}]. XML 이 아니면 ParseError."""
    root = _ET.fromstring(xml_bytes)
    out = []
    for el in root.iter():
        if _xml_local(el.tag) not in ("item", "entry"):
            continue
        d = {"title": "", "link": "", "desc": "", "cats": [], "date": ""}
        for ch in el:
            k = _xml_local(ch.tag)
            txt = (ch.text or "").strip()
            if k == "title":
                d["title"] = txt
            elif k == "link":
                d["link"] = (ch.get("href") or txt).strip()
            elif k in ("description", "summary", "content"):
                d["desc"] = d["desc"] or txt
            elif k == "category":
                d["cats"].append(txt or ch.get("term") or "")
            elif k in ("pubdate", "published", "updated", "date") and not d["date"]:
                d["date"] = txt
        if d["title"]:
            out.append(d)
    return out


def extract_wire_tickers(title: str, desc: str, cats: list) -> set:
    """제목·카테고리에서 찾은 티커를 우선 쓰고, 없으면 본문 첫 번째 표기(보통 발행사)만 쓴다."""
    head = " ".join([title] + [c for c in cats if c])
    found = {_norm_ticker(m) for m in _WIRE_TICKER_RE.findall(head)}
    if not found:
        body = re.sub(r"<[^>]+>", " ", _html_lib.unescape(desc or ""))
        m = _WIRE_TICKER_RE.search(body)
        if m:
            found = {_norm_ticker(m.group(1))}
    return found


def _wire_fetch_one(name: str, url: str) -> list:
    resp = get_http_session().get(url, headers=_random_headers(), timeout=8)
    if resp.status_code != 200:
        raise RuntimeError(f"{name} HTTP {resp.status_code}")
    out = []
    for e in parse_feed_entries(resp.content):
        dt = pd.to_datetime(e["date"], errors="coerce", utc=True) if e["date"] else None
        if dt is None or pd.isna(dt):
            continue
        tks = extract_wire_tickers(e["title"], e["desc"], e["cats"])
        if tks:
            out.append({"title": _html_lib.unescape(e["title"]), "link": e["link"], "dt": dt,
                        "tickers": tks, "src": name})
    return out


def _wire_refresh() -> None:
    """피드를 (최대 2분에 한 번) 받아 저장소에 누적한다. 여러 스레드가 불러도 한 번만 받는다."""
    stt = _wire_store()
    with stt["lock"]:
        if time.time() - stt["last"] < _WIRE_MIN_INTERVAL:
            return
        stt["last"] = time.time()          # 실패해도 곧바로 재시도하지 않는다
        fails, ok = [], 0
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_wire_fetch_one, n, u): (n, u) for n, u in _WIRE_FEEDS}
            for fu in as_completed(futs):
                n, u = futs[fu]
                try:
                    for it in fu.result():
                        stt["items"][it["link"] or it["title"]] = it
                    ok += 1
                except Exception as _e:
                    fails.append(f"{n}({u.rsplit('/', 1)[-1] or 'RssFeed'})")
                    _log_err("wire_feed:" + u, _e)
        cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=_WIRE_KEEP_DAYS)
        stt["items"] = {k: v for k, v in stt["items"].items() if v["dt"] >= cutoff}
        stt["fail"], stt["ok"] = fails, ok


def fetch_wire_items(ticker: str) -> list:
    """보도자료 와이어에서 모아 둔 이 종목의 헤드라인 [{title, link, dt, src}]."""
    try:
        _wire_refresh()
        t = _norm_ticker(ticker)
        return [v for v in _wire_store()["items"].values() if t in v["tickers"]]
    except Exception as _e:
        _log_err("fetch_wire_items:" + str(ticker), _e)
        return []


def wire_status_text() -> str:
    """피드 일부/전체가 실패했을 때 화면에 보여 줄 한 줄 안내(정상이면 빈 문자열)."""
    stt = _wire_store()
    if not stt["fail"]:
        return ""
    return ("보도자료 피드 " + ("전체" if stt["ok"] == 0 else "일부") + " 조회 실패: " + ", ".join(stt["fail"][:4])
            + " — 재료 판정에서 이 소스는 빠졌습니다.")


# ── SEC 8-K ──────────────────────────────────────────────
def _sec_headers() -> dict:
    ua = os.environ.get("SEC_USER_AGENT", "")
    if not ua:
        try:
            ua = str(st.secrets.get("SEC_USER_AGENT", ""))
        except Exception:
            ua = ""
    return {"User-Agent": ua or "QuantApp/1.0 (set SEC_USER_AGENT: name email)", "Accept": "application/atom+xml,text/xml,*/*"}


_SEC_THROTTLE = {"lock": threading.Lock(), "t": 0.0}


def _sec_throttle(gap: float = 0.15) -> None:
    """SEC 공정 이용 한도(초당 10회)를 지키기 위해 요청 사이에 간격을 둔다."""
    with _SEC_THROTTLE["lock"]:
        wait = _SEC_THROTTLE["t"] + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _SEC_THROTTLE["t"] = time.time()


# 8-K 항목 번호 → (분류 키, 표시 이름, 호재 여부). 7.01·8.01·9.01·5.xx 는 내용을 알 수 없어 제외(본문은 와이어·뉴스가 담당).
_SEC_ITEM_RULES = {
    "2.02": ("earnings", "실적(8-K 2.02)", True),
    "1.01": ("contract", "계약(8-K 1.01)", True),
    "2.01": ("contract", "인수완료(8-K 2.01)", True),
    "3.02": ("offering", "지분 발행(8-K 3.02)", False),
    "2.03": ("offering", "채무·자금조달(8-K 2.03)", False),
    "3.03": ("offering", "주주권리 변경(8-K 3.03)", False),
    "3.01": ("negative", "상장유지 통보(8-K 3.01)", False),
    "1.03": ("negative", "파산(8-K 1.03)", False),
    "1.02": ("negative", "계약 해지(8-K 1.02)", False),
    "4.02": ("negative", "재무제표 정정(8-K 4.02)", False),
    "2.06": ("negative", "손상차손(8-K 2.06)", False),
}


def classify_8k_items(items: list):
    """8-K 항목 번호 목록 → (키, 라벨, 호재) 또는 None. 자금조달 성격 항목이 하나라도 있으면 계약(1.01)도 악재로 본다."""
    codes = [c for c in items if c in _SEC_ITEM_RULES]
    if not codes:
        return None
    for c in ("3.02", "2.03", "3.03", "3.01", "1.03", "4.02", "2.06", "1.02"):      # 악재 우선
        if c in codes:
            return _SEC_ITEM_RULES[c]
    for c in ("2.02", "1.01", "2.01"):
        if c in codes:
            return _SEC_ITEM_RULES[c]
    return None


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_sec_8k_cached(ticker: str) -> list:
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=" + requests.utils.quote(ticker)
           + "&type=8-K&dateb=&owner=include&count=20&output=atom")
    _sec_throttle()
    resp = get_http_session().get(url, headers=_sec_headers(), timeout=8)
    if resp.status_code != 200:
        raise RuntimeError(f"SEC HTTP {resp.status_code}")           # 429·403 등은 캐시하지 않는다
    try:
        entries = parse_feed_entries(resp.content)
    except _ET.ParseError:
        return []                                                     # 없는 티커 등은 HTML 안내 페이지 → 공시 없음으로 처리
    out = []
    for e in entries:
        body = re.sub(r"<[^>]+>", "\n", _html_lib.unescape(e["desc"] or ""))
        items = re.findall(r"Item\s+(\d\.\d{2})", body)
        cls = classify_8k_items(items)
        dt = pd.to_datetime(e["date"], errors="coerce", utc=True) if e["date"] else None
        if not cls or dt is None or pd.isna(dt):
            continue
        out.append({"title": "8-K " + ", ".join(f"Item {c}" for c in items if c in _SEC_ITEM_RULES),
                    "link": e["link"], "dt": dt, "cls": cls})
    return out


def fetch_sec_8k_catalysts(ticker: str) -> list:
    """종목의 최근 8-K 중 재료로 볼 수 있는 항목 [{title, link, dt, cls}]. 실패하면 []."""
    try:
        return _fetch_sec_8k_cached(_norm_ticker(ticker).replace(".", "-"))
    except Exception as _e:
        _log_err("fetch_sec_8k_catalysts:" + str(ticker), _e)
        return []


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(t or "").lower())[:60]


def detect_catalysts(ticker: str, days: int = 7) -> list:
    """최근 days일 야후 뉴스 + StockTitan 헤드라인에서 재료를 분류해 최신순으로 반환(같은 제목은 1건으로).
    각 항목: {key, label, good, hours(몇 시간 전), age(문자열), title, link, src}"""
    now = pd.Timestamp.now(tz="UTC")
    out, seen = [], set()

    def _add(title, link, dt, src, cls=None):
        if dt is None or not title:
            return
        hours = (now - dt).total_seconds() / 3600
        if hours < 0:                       # 날짜만 있는 항목이 '오늘'로 해석돼 미래가 되는 경우
            hours = 0.5
        if hours > days * 24:
            return
        c = cls or classify_catalyst(title)
        k = _norm_title(title)
        if not c or k in seen:
            return
        seen.add(k)
        out.append({"key": c[0], "label": c[1], "good": c[2], "hours": hours,
                    "age": _age_text(hours), "title": title, "link": link, "src": src})

    try:
        for raw in fetch_yahoo_news(ticker) or []:
            p = parse_yahoo_news_item(raw)
            _add(p.get("title", ""), p.get("link", ""), _news_dt(raw), "Yahoo")
    except Exception as _e:
        _log_err("detect_catalysts:yahoo:" + ticker, _e)
    try:
        for h in fetch_wire_items(ticker) or []:
            _add(h["title"], h["link"], h["dt"], h["src"])
    except Exception as _e:
        _log_err("detect_catalysts:wire:" + ticker, _e)
    try:
        for h in fetch_sec_8k_catalysts(ticker) or []:
            _add(h["title"], h["link"], h["dt"], "SEC 8-K", cls=h["cls"])
    except Exception as _e:
        _log_err("detect_catalysts:sec:" + ticker, _e)
    try:
        for h in fetch_titan_headlines(ticker) or []:
            _add(h["title"], h["link"], h["dt"], "StockTitan")
    except Exception as _e:
        _log_err("detect_catalysts:titan:" + ticker, _e)
    out.sort(key=lambda x: x["hours"])
    return out


def attach_catalysts(rows: list, limit: int = 30, max_workers: int = 6) -> None:
    """검색 결과 상위 limit개에 재료 정보를 병렬로 붙인다.
    - r["catalyst"]       : "FDA·임상 3시간 전 · 계약·수주 1일 전" 형태 요약 (없으면 "—")
    - r["catalyst_ok"]    : 최근 48시간 안에 '호재성' 재료가 있으면 True (재료 필터용)
    - r["offering_days"]  : 가장 최근 오퍼링 관련 SEC 공시가 며칠 전인지 (없으면 None)
    - 종합점수 보정       : 오퍼링 공시가 7일 이내면 -10점, 30일 이내면 -5점 (희석 리스크)
    오퍼링 공시 일자는 SEC 서식 기반 추정이며 실제 공모 여부·규모는 원문 확인이 필요합니다."""
    targets = rows[:limit]

    def _one(r):
        t = str(r.get("ticker", "")).strip()
        cats = detect_catalysts(t)
        off_days = None
        try:
            offs = fetch_offering_history(t)
            if offs:
                d = pd.to_datetime(offs[0].get("date"), errors="coerce", utc=True)
                if pd.notna(d):
                    off_days = max((pd.Timestamp.now(tz="UTC") - d).days, 0)
        except Exception as _e:
            _log_err("attach_catalysts:offering:" + t, _e)
        return r, cats, off_days

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for r, cats, off_days in ex.map(_one, targets):
            # 종류별로 가장 최신 1건만 남기고, 최신 2종류만 요약에 표시
            seen, pick = set(), []
            for c in cats:
                if c["key"] not in seen:
                    seen.add(c["key"])
                    pick.append(c)
            r["catalyst"] = " · ".join(f"{c['label']} {c['age']}" for c in pick[:2]) or "—"
            r["catalyst_ok"] = any(c["good"] and c["hours"] <= 48 for c in cats)
            r["catalyst_hours"] = min((c["hours"] for c in cats if c["good"]), default=None)  # 가장 최근 호재가 몇 시간 전인지
            r["offering_days"] = off_days
            r["catalyst_checked"] = True
            # 재료 품질(0~1) = 종류 가중치 × 신선도 가중치 중 가장 높은 호재. 호재가 없으면 0.
            # 오퍼링은 이제 점수 차감이 아니라 '게이트(점수 상한)'로 처리한다 (calc_trade_setup 참고)
            tier = {"fda": 1.0, "contract": 1.0, "earnings": 0.85, "analyst": 0.65}
            def _fresh(h):
                return 1.0 if h <= 6 else 0.9 if h <= 24 else 0.75 if h <= 48 else 0.6 if h <= 72 else 0.4
            good_scores = [tier.get(c["key"], 0.6) * _fresh(c["hours"]) for c in cats if c["good"]]
            r["catalyst_score"] = max(good_scores) if good_scores else 0.0
            r["catalyst_offering_news"] = any((not c["good"]) and c["hours"] <= 72 for c in cats)


def catalyst_summary_text(ticker: str, top: int = 2) -> str:
    """종목 하나의 재료 요약 문자열 (예: 'FDA·임상 3시간 전 · 계약·수주 1일 전'). 없으면 '—'.
    스캔(엑셀·즐겨찾기)처럼 종목별로 한 줄 요약만 필요할 때 사용합니다."""
    seen, pick = set(), []
    for c in detect_catalysts(ticker):
        if c["key"] not in seen:
            seen.add(c["key"])
            pick.append(c)
    return " · ".join(f"{c['label']} {c['age']}" for c in pick[:top]) or "—"


def calc_float_turnover(ticker: str, volume: float):
    """플로트 회전율(%) = 당일 거래량 ÷ 유통주식수 × 100. 유통주식수를 모르면 None."""
    try:
        fl = fetch_ticker_info(ticker).get("floatShares")
        return round(float(volume) / float(fl) * 100, 1) if fl else None
    except Exception as _e:
        _log_err("calc_float_turnover:" + ticker, _e)
        return None


def parse_yahoo_news_item(raw_item: dict) -> dict:
    """
    yfinance .news 응답 구조를 안전하게 파싱합니다.
    최신 yfinance는 title/publisher/link가 최상위가 아니라
    'content' 키 안에 한 번 더 감싸진 구조로 옵니다.
    """
    content   = raw_item.get("content", raw_item)
    title     = content.get("title", "제목 없음")
    publisher = (
        content.get("publisher")
        or (content.get("provider") or {}).get("displayName")
        or "출처 미확인"
    )
    link = (
        content.get("link")
        or (content.get("canonicalUrl") or {}).get("url")
        or ""
    )
    return {"title": title, "publisher": publisher, "link": link}

# ════════════════════════════════════════════════════════════════
# 기술적 지표 계산
# ════════════════════════════════════════════════════════════════
def calc_indicators(df: pd.DataFrame) -> pd.DataFrame:
    c = df['Close']

    # 이동평균선
    df['MA5']   = c.rolling(5,   min_periods=1).mean()
    df['MA20']  = c.rolling(20,  min_periods=1).mean()
    df['MA120'] = c.rolling(120, min_periods=1).mean()

    # #8 거래량 20일 이동평균
    df['VOL_MA20'] = df['Volume'].rolling(20, min_periods=1).mean()

    # RSI (14일, Wilder 방식 — EWM alpha=1/14)
    delta = c.diff()
    gain  = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss  = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs    = gain / loss.replace(0, float('nan'))
    df['RSI'] = 100 - (100 / (1 + rs))

    # 볼린저밴드 (20일, ±2σ)
    mid            = c.rolling(20, min_periods=1).mean()
    std            = c.rolling(20, min_periods=1).std()
    df['BB_MID']   = mid
    df['BB_UPPER'] = mid + 2 * std
    df['BB_LOWER'] = mid - 2 * std
    df['BB_WIDTH'] = (df['BB_UPPER'] - df['BB_LOWER']) / mid * 100

    # MACD (12/26 EMA, Signal 9)
    ema12           = c.ewm(span=12, adjust=False).mean()
    ema26           = c.ewm(span=26, adjust=False).mean()
    df['MACD']      = ema12 - ema26
    df['MACD_SIG']  = df['MACD'].ewm(span=9, adjust=False).mean()
    df['MACD_HIST'] = df['MACD'] - df['MACD_SIG']

    # 전고점(누적 최고가) 대비 낙폭 — 항상 0 이하 값 (%)
    running_peak  = c.cummax()
    df['Drawdown'] = (c - running_peak) / running_peak * 100

    return df


def calc_ma20_breakout(df, vol_mult: float = 1.5, recent_days: int = 3) -> dict:
    """일봉(calc_indicators 적용 결과)에서 20일선 돌파 상태를 판정한다.

    · breakout   : 오늘 종가가 MA20 위로 올라선 날 (전일 종가 <= 전일 MA20 → 오늘 종가 > 오늘 MA20)
    · breakdown  : 반대로 오늘 MA20 아래로 내려온 날 (이탈)
    · recent     : 돌파 후 아직 MA20 위에 머물고 있고, 돌파한 지 1~recent_days일 이내
    · days_since : 가장 최근 돌파일로부터 지난 봉 수 (오늘=0, 돌파 이력 없으면 None)
    · days_above : 종가가 MA20 위에 연속으로 머문 봉 수
    · gap_pct    : 20일선 이격도 (종가/MA20 - 1) × 100
    · vol_confirm: 돌파일 거래량이 20일 평균의 vol_mult배 이상인지
    · ma20_rising: MA20이 5봉 전보다 높은지
    MA20은 min_periods=1로 계산돼 초반 19개 값은 20일 평균이 아니므로, 21봉 미만이면 valid=False."""
    n = 0 if df is None else len(df)
    out = {"valid": False, "breakout": False, "breakdown": False, "recent": False,
           "days_since": None, "days_above": 0, "gap_pct": None, "vol_confirm": False,
           "ma20_rising": False, "ma20": None, "close": None, "n": n}
    if df is None or n < 21 or "MA20" not in df.columns:
        return out

    close = df["Close"].astype(float).to_numpy()
    ma20 = df["MA20"].astype(float).to_numpy()
    pos = np.arange(n)
    above = (close > ma20) & (pos >= 19)               # NaN 비교는 False
    prev_above = np.concatenate(([False], above[:-1]))
    cross_up = above & ~prev_above & (pos >= 20)
    cross_dn = (~above) & prev_above & (close < ma20)

    idx = np.flatnonzero(cross_up)
    days_since = int(n - 1 - idx[-1]) if len(idx) else None
    days_above = 0
    for v in above[::-1]:
        if v:
            days_above += 1
        else:
            break

    last_close, last_ma = float(close[-1]), float(ma20[-1])
    ref = int(idx[-1]) if len(idx) else n - 1          # 거래량은 (가장 최근) 돌파일 기준
    vol_confirm = False
    if "VOL_MA20" in df.columns and "Volume" in df.columns:
        vm = float(df["VOL_MA20"].iloc[ref])
        vol_confirm = bool(vm > 0 and float(df["Volume"].iloc[ref]) >= vm * vol_mult)

    out.update({
        "valid": True,
        "breakout": bool(cross_up[-1]),
        "breakdown": bool(cross_dn[-1]),
        "recent": bool(above[-1] and days_since is not None and 1 <= days_since <= recent_days),
        "days_since": days_since, "days_above": days_above,
        "gap_pct": (last_close / last_ma - 1) * 100 if last_ma else None,
        "vol_confirm": vol_confirm,
        "ma20_rising": bool(n >= 25 and last_ma > float(ma20[-6])),
        "ma20": last_ma, "close": last_close,
    })
    return out


def ma20_status(m: dict) -> tuple:
    """20일선 판정 결과를 (상태등 클래스, HTML 문구)로 변환."""
    if not m.get("valid"):
        return "dot-blue", f"20일선: 데이터 부족 ({m.get('n', 0)}일 / 최소 21일 필요)"
    gap, ma = m["gap_pct"], m["ma20"]
    trend = "MA20 상승 중" if m["ma20_rising"] else "MA20 하락·횡보"
    vol = "거래량 동반" if m["vol_confirm"] else "거래량 부족"
    heat = " · 이격 과대(추격 주의)" if gap is not None and gap >= 20 else ""
    if m["breakout"]:
        return "dot-up", f"<strong>20일선 돌파!</strong> 이격 {gap:+.1f}% · {vol} · {trend}{heat}"
    if m["breakdown"]:
        return "dot-down", f"<strong>20일선 이탈</strong> — 종가가 MA20({ma:,.2f}) 아래로 내려옴 ({gap:+.1f}%)"
    if m["recent"]:
        return "dot-up", (f"20일선 돌파 {m['days_since']}일 경과 · 이격 {gap:+.1f}% · "
                             f"돌파일 {vol} · {trend}{heat}")
    if gap is not None and gap > 0:
        if gap >= 20:
            return "dot-yellow", f"20일선 위 {gap:+.1f}% — 이격 과대, 단기 과열·눌림 주의"
        return "dot-blue", f"20일선 위 {m['days_above']}일째 유지 · 이격 {gap:+.1f}% · {trend}"
    need = (ma / m["close"] - 1) * 100 if m["close"] else 0.0
    return "dot-yellow", f"20일선 아래 ({gap:+.1f}%) — 돌파까지 +{need:.1f}% 필요 (MA20 {ma:,.2f})"

# ════════════════════════════════════════════════════════════════
# 악성매물대(거래량 프로파일 기반 저항 구간) 분석
# ════════════════════════════════════════════════════════════════
@st.cache_data(ttl=300, show_spinner=False)
def calc_supply_zones(hist: pd.DataFrame, current_price: float,
                       n_bins: int = 40, lookback_days: int = 252,
                       heavy_mult: float = 1.3, max_zones: int = 4) -> dict:
    """
    최근 lookback_days(기본 1년) 동안의 일별 High~Low 구간에 그날의 거래량을
    균등 분산시켜 '거래량 프로파일(Volume Profile)'을 만든 뒤, 현재가보다 위쪽에서
    평균 대비 거래량이 몰려있는 가격대(=매물대, 이전 매수자들의 평단가 밀집구간)를
    현재가에 가까운 순으로 추출한다.

    #개선 render_technical_analysis()와 render_chart_interpretation()이
    동일한 (hist, current_price, 파라미터) 조합으로 매번 이 함수를 중복 호출하고
    있었음 → st.cache_data로 캐싱해 같은 화면 렌더링 내 중복 계산을 제거.
    """
    df = hist.tail(lookback_days).dropna(subset=["High", "Low", "Volume"])
    if df.empty or len(df) < 10 or current_price <= 0:
        return {"zones": [], "total_volume": 0.0, "has_data": False}

    price_min = float(df["Low"].min())
    price_max = float(df["High"].max())
    if price_max <= price_min:
        return {"zones": [], "total_volume": 0.0, "has_data": False}

    bin_edges = np.linspace(price_min, price_max, n_bins + 1)
    bin_vols  = np.zeros(n_bins)

    lows  = df["Low"].to_numpy()
    highs = df["High"].to_numpy()
    vols  = df["Volume"].to_numpy()

    for lo, hi, vol in zip(lows, highs, vols):
        if vol <= 0:
            continue
        if hi <= lo:
            idx = min(int((lo - price_min) / (price_max - price_min) * n_bins), n_bins - 1)
            bin_vols[idx] += vol
            continue
        overlap_lo = np.maximum(bin_edges[:-1], lo)
        overlap_hi = np.minimum(bin_edges[1:], hi)
        overlap    = np.clip(overlap_hi - overlap_lo, 0, None)
        total_overlap = overlap.sum()
        if total_overlap > 0:
            bin_vols += vol * (overlap / total_overlap)

    total_volume = float(bin_vols.sum())
    if total_volume <= 0:
        return {"zones": [], "total_volume": 0.0, "has_data": False}

    bin_mids = (bin_edges[:-1] + bin_edges[1:]) / 2
    avg_vol  = bin_vols.mean()

    above_mask = bin_mids > current_price
    heavy_mask = above_mask & (bin_vols >= avg_vol * heavy_mult)

    if not heavy_mask.any() and above_mask.any():
        above_idx = np.where(above_mask)[0]
        top_n = min(max_zones, len(above_idx))
        top_idx = above_idx[np.argsort(bin_vols[above_idx])[::-1][:top_n]]
        heavy_mask = np.zeros_like(heavy_mask)
        heavy_mask[top_idx] = True

    zones = []
    idx_list = np.where(heavy_mask)[0]
    if len(idx_list) > 0:
        group = [idx_list[0]]
        for i in idx_list[1:]:
            if i == group[-1] + 1:
                group.append(i)
            else:
                zones.append(group)
                group = [i]
        zones.append(group)

    zone_infos = []
    for group in zones:
        g_low  = bin_edges[group[0]]
        g_high = bin_edges[group[-1] + 1]
        g_vol  = bin_vols[group].sum()
        g_mid  = float((bin_mids[group] * bin_vols[group]).sum() / g_vol) if g_vol > 0 else float(np.mean([g_low, g_high]))
        pct_of_total = g_vol / total_volume * 100
        gap_pct = (g_mid - current_price) / current_price * 100
        avg_bin_in_zone = avg_vol * len(group)
        ratio = g_vol / avg_bin_in_zone if avg_bin_in_zone > 0 else 1
        if ratio >= 2.0:
            strength = "매우 강함"
        elif ratio >= 1.5:
            strength = "강함"
        else:
            strength = "보통"
        zone_infos.append({
            "low": float(g_low), "high": float(g_high), "mid": g_mid,
            "volume": float(g_vol), "pct_of_total": pct_of_total,
            "gap_pct": gap_pct, "strength": strength, "ratio": ratio,
        })

    zone_infos.sort(key=lambda z: z["mid"])
    zone_infos = zone_infos[:max_zones]

    return {"zones": zone_infos, "total_volume": total_volume, "has_data": True}


def render_supply_zones(current_price: float, supply_data: dict):
    """현재가 위쪽 악성매물대(저항 구간) — 카드 그리드로 표시 (최대 4개)"""
    ui_section_header(mono_icon_badge("wall", color="#2E7CF6"), "악성매물대 분석 (돌파 저항선)", "icon-rose", "title-rose")

    zones = supply_data.get("zones", [])
    if not supply_data.get("has_data") or not zones:
        st.markdown("""
        <div class="glass-card">
            <div class="status-row">
                <div class="status-item"><div class="status-dot dot-blue"></div>
                <div class="status-text">데이터가 부족하여 매물대를 산출할 수 없습니다</div></div>
            </div>
        </div>
        """, unsafe_allow_html=True)
        return

    # 강도별 카드 색상/딜타 색상 매핑 — 강할수록 경고성이 짙은 톤(rose)을 사용
    strength_style = {
        "매우 강함": ("mc-rose",  "delta-down"),
        "강함":     ("mc-amber", "delta-neu"),
        "보통":     ("mc-cyan",  "delta-up"),
    }

    # #버그수정 여러 줄(들여쓰기 포함) f-string으로 카드를 만들면 metric-grid에
    # 끼워 넣을 때 빈 줄이 생겨 마크다운이 HTML 블록을 코드블록으로 오인식하는
    # 문제가 있었음(종합점수 카드에서 동일 이슈 발견/수정). 한 줄짜리 HTML로
    # 만들어 그 여지를 원천적으로 없앰.
    cards_html = ""
    for i, z in enumerate(zones, start=1):
        mc_cls, delta_cls = strength_style.get(z["strength"], ("mc-cyan", "delta-neu"))
        cards_html += (
            f'<div class="metric-card {mc_cls}">'
            f'<div class="metric-label">저항 구간 {i} &nbsp;·&nbsp; 현재가 대비 +{z["gap_pct"]:.1f}%</div>'
            f'<div class="metric-value" style="font-size:1.05rem;">${z["low"]:.2f} ~ ${z["high"]:.2f}</div>'
            f'<div class="metric-delta {delta_cls}">{z["strength"]} &nbsp;|&nbsp; 거래량 {z["volume"]:,.0f}주</div>'
            f'</div>'
        )

    st.markdown(f'<div class="metric-grid">{cards_html}</div>', unsafe_allow_html=True)


# ════════════════════════════════════════════════════════════════
# 실시간 악성매물대 돌파 가능성 점검
# ════════════════════════════════════════════════════════════════
def calc_breakout_probability(current_price: float, supply_data: dict,
                               rsi_val: float, vol_ma20_ratio: float,
                               macd_val: float, macd_sig_val: float,
                               macd_cross: bool) -> dict:
    """가장 가까운 악성매물대(저항 구간)를 현재 수급/모멘텀 지표로 얼마나
    돌파할 가능성이 있는지 0~100점 게이지로 환산한다.

    절대적인 매매 신호가 아니라 "저항까지 얼마나 가깝고, 그 저항이 얼마나
    두꺼우며, 지금 그걸 밀어붙일 힘(거래량·모멘텀)이 있는가"를 종합한
    참고용 점수이며, 4개 구성요소로 나눠 근거를 함께 보여준다.
      · 근접도(0~30) : 저항 하단까지 남은 거리가 가까울수록 高
      · 매물벽 두께(0~25, 역가중) : 매물대가 평균 대비 얼마나 두꺼운지 — 두꺼울수록 低
      · 수급 압력(0~30) : 거래량 MA20 대비 비율 + RSI 모멘텀 구간
      · MACD 흐름(0~15) : 골든크로스=만점, 상승 배열=절반, 그 외=0
    """
    zones = supply_data.get("zones", []) if supply_data else []
    if not zones or current_price <= 0:
        return {"has_zone": False}

    zone = zones[0]  # mid 기준 오름차순 정렬이므로 첫 번째가 현재가와 가장 가까운 저항
    gap_low_pct = (zone["low"] - current_price) / current_price * 100
    gap_low_pct = max(gap_low_pct, 0.0)  # 이미 저항 구간 내부/돌파 중이면 근접도 만점 처리

    # 1) 근접도 — 0%면 만점, 15% 이상 벌어지면 0점
    proximity_score = max(0.0, 30.0 * (1 - gap_low_pct / 15.0))

    # 2) 매물벽 두께 — ratio(평균 거래량 대비 배수) 1.0=만점, 3.0 이상=0점
    ratio = zone.get("ratio", 1.3)
    strength_score = max(0.0, 25.0 * (1 - (ratio - 1.0) / 2.0))

    # 3) 수급 압력 — 거래량(15점) + RSI 모멘텀(15점)
    vol_score = min(max((vol_ma20_ratio - 80.0) / 220.0, 0.0), 1.0) * 15.0
    # 급등주는 일봉 RSI 75 초과도 정상이라 과매수 감점을 없앴다 (50 이상이면 만점)
    if rsi_val >= 50:
        rsi_score = 15.0
    else:
        rsi_score = 15.0 * max(0.0, rsi_val / 50.0)
    pressure_score = vol_score + rsi_score

    # 4) MACD 흐름
    if macd_cross:
        macd_score = 15.0
    elif macd_val > macd_sig_val:
        macd_score = 8.0
    else:
        macd_score = 0.0

    total = round(min(100.0, proximity_score + strength_score + pressure_score + macd_score))

    if total >= 70:
        label, tier = "돌파 가능성 높음", "high"
    elif total >= 45:
        label, tier = "돌파 가능성 보통 — 관망", "mid"
    else:
        label, tier = "매물대 저항 우세 — 돌파 어려움", "low"

    return {
        "has_zone": True,
        "score": total,
        "label": label,
        "tier": tier,
        "gap_low_pct": gap_low_pct,
        "zone_low": zone["low"],
        "zone_high": zone["high"],
        "zone_strength": zone["strength"],
        "factors": [
            ("저항까지 거리", proximity_score, 30.0, f"매물대 하단까지 +{gap_low_pct:.1f}%"),
            ("매물벽 두께",   strength_score, 25.0, f"강도: {zone['strength']} (평균 대비 {ratio:.1f}배)"),
            ("수급 압력",     pressure_score, 30.0, f"거래량 MA20 대비 {_fmt_vol_ratio(vol_ma20_ratio)} · RSI {rsi_val:.0f}"),
            ("MACD 흐름",     macd_score,     15.0, "골든크로스" if macd_cross else ("상승 배열" if macd_val > macd_sig_val else "약세 배열")),
        ],
    }


def render_breakout_probability(calc: dict):
    """돌파 가능성 게이지 카드 — 점수 막대 + 4개 구성요소 근거를 함께 표시."""
    ui_section_header(mono_icon_badge("target", color="#9CA3AF"), "실시간 악성매물대 돌파 가능성 점검", "icon-amber", "title-amber")

    if not calc.get("has_zone"):
        st.markdown("""
        <div class="glass-card">
            <div class="status-row">
                <div class="status-item"><div class="status-dot dot-up"></div>
                <div class="status-text">현재가 위쪽에 감지된 악성매물대가 없습니다 — 저항 없이 신고가 경신 가능 구간입니다</div></div>
            </div>
        </div>
        """, unsafe_allow_html=True)
        return

    tier_style = {
        "high": ("#FF3B30", "dot-up"),
        "mid":  ("#9CA3AF", "dot-yellow"),
        "low":  ("#2E7CF6", "dot-down"),
    }
    fill_color, dot_cls = tier_style.get(calc["tier"], ("#9CA3AF", "dot-yellow"))
    score = calc["score"]

    factors_html = ""
    for name, val, max_val, note in calc["factors"]:
        pct = round(val / max_val * 100) if max_val else 0
        factors_html += (
            f'<div style="margin-bottom:0.55rem;">'
            f'<div style="display:flex;justify-content:space-between;font-size:0.72rem;margin-bottom:0.2rem;">'
            f'<span style="color:rgba(156,163,175,0.75);font-weight:600;">{name}</span>'
            f'<span style="color:rgba(156,163,175,0.6);">{val:.0f} / {max_val:.0f}</span></div>'
            f'<div class="sentiment-bar-track" style="height:6px;">'
            f'<div class="sentiment-bar-fill" style="width:{pct}%;background:{fill_color};"></div></div>'
            f'<div style="font-size:0.68rem;color:rgba(156,163,175,0.55);margin-top:0.2rem;">{note}</div>'
            f'</div>'
        )

    st.markdown(f"""
    <div class="glass-card">
        <div class="status-row" style="margin-bottom:0.6rem;">
            <div class="status-item"><div class="status-dot {dot_cls}"></div>
            <div class="status-text"><strong>{calc['label']}</strong> &nbsp;·&nbsp; 가장 가까운 저항 ${calc['zone_low']:.2f} ~ ${calc['zone_high']:.2f} ({calc['zone_strength']})</div></div>
        </div>
        <div class="sentiment-bar-wrap" style="padding:0.7rem 0.9rem;margin-bottom:0.7rem;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.35rem;">
                <span style="font-size:0.72rem;font-weight:700;color:rgba(156,163,175,0.7);letter-spacing:0.8px;text-transform:uppercase;">돌파 가능성 종합 점수</span>
                <span style="font-size:1.1rem;font-weight:800;color:{fill_color};">{score:.0f}점</span>
            </div>
            <div class="sentiment-bar-track" style="height:10px;">
                <div class="sentiment-bar-fill" style="width:{score}%;background:{fill_color};"></div>
            </div>
        </div>
        {factors_html}
        <div style="font-size:0.68rem;color:rgba(156,163,175