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
    [style*="color:#FF3B30"],  [style*="color: #FF3B30"]  { color: #DC2626 !important; }
    [style*="color:#FF3B30"],  [style*="color: #FF3B30"]  { color: #DC2626 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#9CA3AF"],  [style*="color: #9CA3AF"]  { color: #6B7280 !important; }
    [style*="color:#2E7CF6"],  [style*="color: #2E7CF6"]  { color: #1D4ED8 !important; }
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
# 앱 아이콘: 256x256 PNG를 base64로 내장 (외부 파일 없이 동작, GitHub 단일 파일 업로드용)
_APP_ICON_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAMAAABrrFhUAAADAFBMVEUoh2YtlHAXaU4cdFbruDlCinEhe1xGk3j+/v4AAACOmEX+"
    "1zsbh2yNpFGjqEsmgV4AAAAvfWIHXUkWe2LZszz+2UR6jUIzo3wAf39PnIJtlFBQilTo6egCVVPMs0IshWYXZUpqpGRpqJPLrTwf"
    "kHNQekQAqlUlg2IA/wC11MknakcQFhQA//+Yw7XW19b+4nH+9c60tkvQ49pQoYWEuKYkhWMyonu2t7bc6ub+6I8TYkc0bFhDinEg"
    "e1u3pD3C3NMzonoYNSsTY0kohWZakldVqlUJCQoqVUZGSkjIycn+7asVKSMhelszonxXoWmEhYSZmZkVSDYXY0gAfz8egF4jRDk1"
    "qIBwc3H+8bcUY0kUZEglh2VVqqqkyrnSyUglKCYxYk8vlm9kaWcAfwAzOjgifls/f386fGQlhWQzonpBhm5/f3+AjkGlnT6rzsLF"
    "xsUQIxsTZ0wjelw7eGNXWlp3pVzT0dEbVEEbW0UffV0ecVQhfVwhfVwhfVwliGgwnXgzo3x1sJukpaTArEH/40MVQDAAqqohfmAw"
    "nXgxnngwoXhFkXZ+gIB//3+doZ+foaH33GHg398APz8VXUgafFsfeFsA/38zZmYihF0hgF8ynXgxnHYyoXo/v398taGfmz+MrGD/"
    "4zrw5+oAAP8UPzAXRkMXVT8UVT4PX0IAZmYfe1sfeloee2Qeg2QnRzoiX0okbVsgaE8/fz8kf2Evf2Mohl0jgF0jgF8znXdMNz5d"
    "YGBV/6piVVtjYE9ijF1qn2qBcXeBgXqWxMK7pUG9wFDCsTrb1U7mxTHpzjrg7un/8J/x8/0AAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABlooJKAAABAHRSTlP+/v7+"
    "//7+/v4A//7+///+N/7+///+//wC/v//zQX/sK///////wNxAf//RAH/sv/+//3//zKyi///cYnNtf/+cFUw0f8DQm5Pov5N1C7/"
    "a3VujgT/XP9e/0/PTgP//0N7ElwCTRMEmZJPtAL///+WShSSp1X/nX2QMMgrT28WMsv/ff//XwNQjdYV0msCfX3/uAQqF3sCBSu2"
    "UHuXBP///P+1AWRieIqoBVmgISFgjQ6mBHDYE2XDoElaA0tasv9Tav+I/7T/sNP//90AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAm4/64QAAFLtJREFUeNrlnYd/G8eVxx92uLtYiMACXJAmAItFjCSKokxSlGRT1RYp"
    "KaJl2SpO1KyzTpHcZFt2zol9cUls3zlxmtPrJZdcSa733nv7p262zO7M7sxiAWzDevyx+SFFUvh95703v5l9GIMWaUzeXjQ/3Hjk"
    "mR/89YEvlJIYMPhYn57eeXX/LfOVLt6ejKYMInzP4u15U/wzn8fS78Ejr/pdDE9ffdN83X86HwuAyWv4P488eCA57fHqt8f0zv34"
    "ZZ+YHBiA+StuPHjgno8lpz0J/TYDHAeTWwcCMImD6K0fJjnzyWJ4GofB/GTfABbxjz5zYGD1H6HGaMIjGAZX8TQu9gcA5/4jHPnq"
    "2dnZV6o5GZVqxR3t9kYHIEBhGkfBjj4A4OgPyFdnq7Wp5kiOR3OqVmnrwEKY/m5IHogAnNB+40FW/tnq1MiQjHeqG2DQDHbOC4OA"
    "D2DxOe2Rz35sONU7oVDtjBqUN9ivPbcYHcAJTWOm/5UhU2+PWhsIggYOAk3bGhXAbe39A9T0V4dSvhUGHgJcCW5pk9EAXGPCf3jl"
    "swh0Mw12RAFwTXvGC//ZKV6lnVqp5W5U8b9Nzgo1teEQUACumsndDcCv0ulf82tfqc6qfXm80RQGVtlpV2t+CjXd0N1CsKMbAKzf"
    "Df9Z9ldNVWdz739NDvpGtenLAwNMBLrOIeADsAPPv5v9LMfZIdj/OBQM2GBjt9qwgkBRggQgEP/E9a0wq6paGhr95jAMvdL0p4Gu"
    "cAgAu/658X+2Scsfjv2vLwwYBM2OYeq3CFwQAfg77ftk/mdpeuoQ6rfCQKez2CXwurnN4wHA9pfUf0r/1NnSkOo3o6BDLeNtQmA/"
    "7Yg8AIuL7382qL9aGl79ZhBANUAA1v9icZED4JpG/C+lf3a49ePVz2jTWWCHwDRliMDbAJECeNYLf3XI9ZsIDL0ZIPBn3saIAPiy"
    "9pYT/6r7/Sul4ddvEXBNQVNHNoHPuGXAATB/4gYpAO76XyuEfpOA4hKoOQD+6jtbWQBeAlQLp1/RFcMlUHGS4A3ih8A5ACQr4Gyx"
    "4h/AXvq8GJiwCei/7xwT2gC+rR1wEoAUgKlC6deRWwmdMgBHNArAl7EF8u1/1ULNv4IroZvaBmOHwPaAB3wJMFss/Xh4fqDDhAA4"
    "Z0D2S5wqhv/j6McEKo64OYXsCXY4ANwAqCZZADLWj8eca4mpEADaA5EAOFtI/UaH1EHFdgOWGwLTA/yQDYBaIfVjAkRg264CL5uG"
    "2EyB99kAaKrF1K+4ayEJgVvaPAbwa+QY7JXkKmAu9FN10AmBN7QLGMAiKYEkAAqr3wsBe0ugHzEjYJKYoLOJBUBe9FMh0CFl8Ca4"
    "GVBNygPmRz8OAbIncnMAnvNlQK3A+jGBGl0GsRW4CdoN9hxotsj6FdRhc+CbuAh+n8mAqULrx/PeZHLgdQzg80wGVAutHxNwJvod"
    "EwDCXgicEqAmkgG50+/lgHUsgBdCuFG6h9oINwuu37MCdhFAL8FbzFHgSsH1e+uAXQSU18A5CqjFXwJyqV9BFeZ8+HfhB0wNnC26"
    "fgVN0Mci+rfAXgTI0xC16PrdKujsCF8GexE4G3cNzKt+zwnYVfAIfIE+DZ0qvH7vZMwGcAZKSQDIs36yDLSdp2Ql+jBkpfj6fQAQ"
    "MDagVnz9rhk2jQBCSQDIt34aAEoEQAb6cwUgff1m/6P9IQ8AstAPYCpBip4DAFnkP5avfm7fvhYYkXIhUQAZzL8OSN1VNsfelRVk"
    "j8wAZKO/ZcnfXBr/yXWvKmQCIJv6Z+pfXhvfgselfwXVGjKgDABksv6B+kD50hIWP47/uVRuyTYBVUwgMQBZ6EcAT/zvuCXfHMvl"
    "PU4IhBBICkAG+g1Dn72OpY/b8reMl8u7XAByyhGQfvHD8qvX3cl3AOwlKSAOgWQAZDD57ZUtvrFULh+DbABkNPnMGDcB7OkGACUC"
    "IOXJh43A5FsA1srl1S4pgBIBkKZ+7uQ7ADbLT3gBwAWAEgGQpv5Ge2WLcCzv8uafCwAlAiDV/DdeEet/d6+qhgJAiQBIuf4b+nUR"
    "gPF/OBUKACUCIH33owuS4N3/rh8KA4ASAZCB/2sYVT6A//qtsBRALoBKjACyOP/QdWOD9n9k/OQ/1kMAoEQAZHT+i9PgA04I/DqI"
    "AaBEAGR1/g1oX3ktGASzYgAoEQDZ6TfPQC6N+wmosggASgRAdvrBOgNb9hEYV1UBAJQIgMz0K+hY2R5LTABcZwJA9gCgRABk9vwL"
    "0J4yGZt0Ifh3ugTIHgAkAiANAiBD/dvK3qDTYAVo/S4AlAiADPWrZWYs8VZB2QOAEgGQnX4FHmABlNfeDayCsgcAJQIgu+ffgHb5"
    "9Jf/79/8q6DsAUCJAMhS/z6//vK/1P/xP+1VUKb1WwBQIgCy1N8K6L/f3AKuUKugnDQAyLAAQkD/ffU/ND1P1V0E5KQBZDf/Dc8B"
    "uePe3XcPW67vnxwActIA0nrkz+n/oR0QGX9bn7ZTH1RrEZAjAJAGAZDWrPtsvSoDNBgHZI/HcAEgqe/TnwyAdNSXVN4ANaD/dP0U"
    "iylpANnMPhkPBApA/WGgt8AyO+IHAFkCgIADKn+0/sslVag/fgDZ6g8WwC/V/wRArL83AB/pDiCllhc+ANjGcUCfxsZArD9uAGk9"
    "+uJXwBbHAT1kdjqL9ccMIDXbwwewN1AAf2H3GfAAyEkDSM/28QDAC4EA+MX6DHgRIMcHADL2vzwAENwCfqX+KiguALlPACgqAMgU"
    "AKcAnq6fs4+7QKxfBoT6iIDRjPc/SimaA1I8AHLSACBbAHwHBC4AOWkAkC0ArgOaATcC5KQBQLYABA5ISQ0AZAxA4IBSAwBZAxA4"
    "oLQApH/+xe4FhA4odgCjXABZnP9BJAeUDoBMzj8hkgMaAACKDCCb81+I5IDSAJDR+TdEckDxAZBEADLrf4jkgOIBYH4iApDd459Q"
    "B+R7X+DAACQRgAyf/0VyQDEBkEQAstNPAMgcB3T3z9MCkKF+BwDXAT0bbH9OBkCW+m0AHAf01fohNSUAmeq3AHAd0CleAzzI8QPI"
    "Vr8dARwH9JAc7P8ecgA6T78JgOuADtOtj+77n3IO4OLFsAdeThuAb2kHngN6tP5JVQ72f+cbADIP7OAiCnnga9794L/yQOY6oCe5"
    "/d+DApCSBIBWrUA+9iP6AV6QQODKB+A5oMdV6zG4v/871wCeIC9/rwqtXgDwzoAOO30wyP/+p/wCMNuZLq2tbS7jj9vUkBBgRwM9"
    "wXFAdh9QsP87vwBMGct2F/MaltCKCoDXB/RVpw+I0/+dCIBYqj/O42Xzbf3mG/vX6Df1hwNoIEEfkMzv/+4HgJQGALOhl/Sxj2/B"
    "WbAragTwHZAs6P/uA4CUBgCzoXeZ9PFbb2ovP7ANIgBALwgckKD/u3cAUhoArH7GTe+NDOOWkj1dAfA6oR0HJOj/7hmAlAoAa/1f"
    "8wMo712FUAANbif0k2H9370CkEQAIE4Adj/vJTYFrLEPwgBwO6EtByTHBEASAYD4ACDXx3hF8JIraJdaCgFwTOCAwno/QwFIPP14"
    "+AFAfACQt5G9ZN1uM04FAK8WgpcAewQOSI4JgCQCAPEBYLJ4c5zc7EKPPfw3N4LQAckxAZBSAOAXsba0tLbsl7W3BRwAQgck9w+g"
    "IfH1JwYAfa4caezjXXQicEBxAZC6AIAYAHBWccHYpfov/BI5oK6NbxEBSCkA4BQx4fBqoQVA6IAGA+DVACkNALt4St++T4Bgj+wB"
    "EDkgOS4AUhoAjvFkPlqv3y8g4NRCy9zyHNAn1IEBkBSQkgeAgsc45vh4/eTJ+sfvDauFFgCBA4oJgJQ8ABQ8xzdV/FJ995Hz9fru"
    "T4XUQsyO64A+GbH/uzsAKXkAnBQ29X+i/tAZgCN36/XHxLUQeA7obdMBxQRASh4AR4GZxbvrvwLQ0AHO1esf/ZqoFkIkB9Q/ACl5"
    "AHz7c1+9fg7rtx7/vHxSXAuPcRoBgw6obwBS8gD49ufFev23nWdfuqJ+8fG6uBZGckDCHX44ACl5AHz7c3+9fp5qfWyph0JqYRQH"
    "lF8AXPvzGK3fan5tTT8sroURHFBOAVwU2p8j/u7flnoqpBb6z4CGBUBJZH+O8Nqfn+LVws2l8fGlTdoBrffU85EhAFXlLn/Y/tw9"
    "w+3/bh0O1kLnCpgPqE7okjwUAEqt0rYQ+8Pt/w7WQufo2D02e7v+qg7DEQGt0o9C7I+o/9tXC5e9+2CXSSc0Gg4ArdI+sf0J6f9m"
    "a+Gad3S+RjqhhwNASd0jsD9PWl0f4v5vphZSD0+WSCf0kETACwL7c6ilur1PnP5vXy1kAXzFeTPsMBRBkf15qqUyEeDr/yaD1ELq"
    "6RFeCf/mXB+df9kAENmf6VWVAeDr//YGqYXjZBUYxxXgrjIcAMSnP8+uqgwAf/+3rxY+ajeRWP9zBLwIvH3FfvgdKikHAISnPw8f"
    "XlUZAP7+b3Y8tbt+GhOwnNAHWP9Pfw5DEQHi058vrqoMAH//t3/gWmgeGS9vWn1UP/2jKN2/2UeA8PTncbWlMgD8/d+Bm5HMWvgi"
    "+Q2f+k3UFwBJ/N2QBADh6c8pV78DwN//zR3Pnvz7F/F6eO/pf96NFNL/1NsT/0aqAISnP0/62l85/d+iILDGOar/sbcISBWA8PTn"
    "UCu0/1cYAbLagplXfzbjvhcY5RtAmP1hAAT6v8UE7P0i3f+ZXwCh9ies/VcMgHf/d04BXOxif8Tdv5EBoDwD6Gp/BgeA8gwAbetm"
    "f/oDwLv/O48AItifvgBw7//OI4BSd/vTDwD+/d/pAWhHBcB5D0PA/vQBQHD/d3oAJiJHwP90tz+9AxDd/50/ABfVCPanZwDC+7+H"
    "AgC2P8+uqoMA6LPzL6MUiGB/egQgDxUA3432XPvTG4BYml+t/hchAIgTwDa//QnRHwWAHBMASQwAIMZlkFkHrYdfasTtDXXpIf/+"
    "34EASGIAAHFGAN7fuwROnzQffg0EINb+74ZQf6wAcBZYm8FjePn7NOYxCIB4+78bQv3xAgCkq6urMDpj974MACDm/u+GUH/MAMx3"
    "w6OLAGdgMABxNcBLYgCQEAC2O6RPADG1P3v9fw2h/u4A7qQPIP7+74YMAv29RkAlBQAJ9H/7AUAvAMZSjoAk+r99AKB/AMlHQCL9"
    "3ywAyDOAmNqfff3PDADIJwAl/P7vwfq/aQCQZwBJPfGnAEBeAfR4/3e/AAIvUlbyA0BOHgB8yAHAhxwAfMgBQE8AxgYGoOcMAEAM"
    "EdCODkDPGQDoFcDRMACR7n/MFQAYFMC6BWDD/mIz0v2XEBuAYOdfIwRAUJLSD4A5W+t2C8AVmLYAdCIC0Lu0PMiBU/FwScHb78Pe"
    "D98LABDpX2jaWm1AM/C0/e3OVzujUe4/7cUJh4UA77Yr6OlRT6P3EqA4c71gfXYedto/MOU8LRiNoF8cAhz9Cp5UtYfrzhSIHgBi"
    "AuKdwJgT7HP2pwfhql0Fa/aXq6MR9AsJBB8L2QRA7eHCPwEBkaIG7zRIrN+1Ac/bNfAy7I9sBNj+T97/GBUpfAIIIHh4qSDRUIJ/"
    "d0MY0ZLS8H9vI+S73UXgjg3gONxi1sGmHk0/nlbz7/HpFOlHwT9CIUPiX4MWzyA10F4EpK2gTdvy7C+PbIxG0h99ONee9Tik2IWT"
    "DNjuCLVr4IwGmrMMvOMUASMB/f0OKQEATq4ftT89jwFcZc6Fm8XWL0lOBlScGogB3ADaC45sGEXW72aAUwJe0mDSKQLECtWMIs//"
    "2POMC5jRbsJtzbZChpMDI/pocfVLCyNMBhzULuAIcJxAh/yZUVz9Y3fYDDiOI0BbdHKAmEG/FSiQftcEHB1zMmARF8FJkgNtbggU"
    "Sf/YxAhzFoAzAAOY194Epgw29YLqdwPAKYF4DdAwAG2r44XcEKDMUKH0ExNEAuA8lm4CIGXQDYGRjqEXUT/xACQAjmPpJgCNWAE3"
    "BOaKOP/uWRgJgBlTvwVgh2OH3WMRnAR64fS7CUAC4LKZARYALwSIHx5pYwIF008SgHgAOwBsAN8mVcCoke/SjYLFP/GAIz8eoyqA"
    "A8ANAdBJHZzSUaH0uwWgucAEAAEw/wfA1sGRWrH0H/UlAAkABwCug7Yd1N09Ed4WKnpR9JNNoLsLwiZwq0YD0HZ8Z905Uqx5MWAU"
    "Zf5d/c4mQLryO45+F4Dlhsy1z3DLwEhNNwoW/6QASN9wEsADYCWBtfgbZF9s7gqMAqx/C3OuIMWfABQA7QReCRQfAewHirP+ewVw"
    "xtNPAVhcfHPdIdD2fqYSuRDk0/+Tdgha/5WX5uc5AEgZ0BWGwFzHQEO8/5kL6ndXQD8A7Zr2nn2hBZMFI1U9AoJcnn8sUNPv6b+M"
    "6x0fgHYBF0LFIdD0frRZ6Yogj+d/CxO0BlL/cAH8uiYCYC0FtiJDr40wCBBCCQFIRP3Ywh1K/shRZ/0boxcADgCKAEJ0/GBT0FFQ"
    "6OPP/OgfG5O2/5h58ZUxb/5Z/X4AFAHFaDeZ39KsdnTuk944vEKM4he2V+bYF+6mf1B/AIBtiHhpYP2qWmWiE3nGpTSHNccLSqdy"
    "tOl70c8vhOgPAsCG6D1yuREyOnMjgdGcq9Wq3FHJdBw9OtcMvtq57W74O2dA3QDgGNi/7t5upbQ5v3R4xtyE5Mq/cpyjnwcA24Rb"
    "0267jzHECGj50sxWvMxHA2CC2knd8aW0a8Mo/ygtH6c/b/4FALTFSe276/QtZ53KkIXBXIXKfSv8J+e16ABMWvNUEJgNUJ3KO0Mz"
    "95XtEi1fOP0hAMz9wmemdWBWcL1Tqc3lOhSac8/f2b7AqpdmvqHR25+IAMzVQNv/PQCfi1GUTqfdzmyta09Yw/5wZ4Id2xVT+xhr"
    "EGaOi6c/HIBZCbSr0wr06HvTtT/sCHzDzGVNlP3dAdg/+trTSt8PibyFhEswcT7nj2sh0R8BAA4e/OO3/vKIYqYCGoLzT3ryD76k"
    "aTe3dhHYDQAGaB4fvPbG95RAOciz/pmDx53pGxiAps1bDuqb77185IziPCzJs/4rM+cvW/P+9QjaIgEww2By0fzwx6+9/q3fwxhy"
    "qv/KzMzBy8ftoL9wM5qy/wdog+7JOqGTdAAAAABJRU5ErkJggg=="
)
try:
    import base64 as _base64
    _page_icon = _base64.b64decode(_APP_ICON_B64)
except Exception:
    _page_icon = "📈"
st.set_page_config(page_title="급등주 검증기 V5",
                   page_icon=_page_icon,
                   layout="wide", initial_sidebar_state="auto")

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
    try:
        import yfinance.screener.screener as _scr_mod  # 호스트 전환용
    except Exception as _ie:                            # 버전에 따라 모듈 구조가 다르면 호스트 전환만 건너뛴다
        _scr_mod = None
        _log_err("_yf_screen:import_screener_module", _ie)
    _q1 = getattr(_scr_mod, "_SCREENER_URL_", None) if _scr_mod is not None else None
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
                if _host == "query2" and _q2 and _scr_mod is not None:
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
                if _switched and _q1 and _scr_mod is not None:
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


@st.cache_resource
def _fallback_store() -> dict:
    return {"t": 0.0}


def _mark_nasdaq_fallback() -> None:
    """야후 대신 Nasdaq 데이터로 후보를 만든 시각을 기록한다(캐시된 결과가 쓰이는 동안에도 안내가 뜨도록)."""
    _fallback_store()["t"] = time.time()


def data_source_notice() -> str:
    """최근 5분 안에 Nasdaq 폴백으로 만든 후보가 쓰였으면 화면에 보여 줄 안내문, 아니면 빈 문자열."""
    if time.time() - _fallback_store()["t"] > 300:
        return ""
    return ("야후 스크리너가 응답하지 않아 Nasdaq 공개 데이터로 후보를 대체했습니다. "
            "나스닥 상장 종목만 포함되고(NYSE·아멕스 제외), 지연 시세이며, 시총 상한은 적용되지 않습니다. "
            "프리마켓은 거래량 상위 종목 기준이라 평소 거래가 적던 갭 종목은 빠질 수 있습니다.")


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
            try:
                _nrows = _nasdaq_screener_rows()
            except Exception as _ne:
                raise RuntimeError(f"야후·Nasdaq 모두 실패 — 야후: {_redact(_se)} / Nasdaq: {_redact(_ne)}") from _ne
            _mark_nasdaq_fallback()
            _nq = [q for q in _nrows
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
      pm_active60(최근 60분 중 거래가 있었던 분 수), prev_close
    주의: 야후 프리마켓 봉은 1분봉·30분봉 모두 Volume=0으로 내려온다(2026-12-03 직접 확인).
    pm_volume·pm_vol_30·pm_active60은 그래서 사실상 항상 0이며, 거래량 기준 판단에는 쓸 수 없다.
    갭·가격·고가는 정상이다.
    반환에 pm_date(30분봉 최신일)도 담는다 — 티커 변경·상장폐지 등으로
    당일 프리마켓 봉이 없는 종목은 latest가 과거 날짜로 멈추고, 그 날짜의
    프리마켓 갭을 오늘 갭인 양 내놓는다(2026-12-10 OMH 건: 일봉은 OMSW
    데이터로 이어붙여져 최신이지만 30분봉은 12/7에서 멈춤). 호출 측에서
    후보군 최빈 pm_date보다 오래된 행을 stale로 제외한다."""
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
        "pm_date": latest,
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
      2단계) 후보마다 프리마켓 30분봉을 받아 '전일 종가 대비 갭 %'와 '프리마켓 누적 거래량'을 직접 계산
             (2026-12-03부터 1분봉 대신 30분봉 사용 — 호출량 절감. 야후 프리마켓 봉은
             어느 간격이든 Volume=0이라 거래량은 참고값일 뿐이다.)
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
                if cand:
                    _mark_nasdaq_fallback()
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
            return compute_pm_stats(yf.Ticker(sym).history(period="5d", interval="30m", prepost=True))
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
        # 프리마켓 현재가가 요청한 가격 범위 안인 종목만, 갭 기준 통과만.
        # 주의: 야후 프리마켓 봉은 1분봉·30분봉 모두 Volume=0으로 내려온다(2026-12-03 직접 확인).
        # 그래서 프리마켓 거래량 하한(min_pm_volume)으로는 아무 종목도 통과할 수 없어
        # 프리마켓 스캔이 항상 0건이었다. 거래량 게이트를 빼고 갭 기준으로만 고른다.
        # min_pm_volume 인자는 호환성을 위해 남겨두며, 현재는 적용하지 않는다.
        if not (min_price <= st_["pm_price"] <= max_price):
            continue
        if st_["pm_gap"] < min_gap:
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
            "pm_date": str(st_["pm_date"]),   # stale 호가 가드용: 30분봉 최신일(ISO 문자열)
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
            try:
                _nrows = _nasdaq_screener_rows()
            except Exception as _ne:
                raise RuntimeError(f"야후·Nasdaq 모두 실패 — 야후: {_redact(_se)} / Nasdaq: {_redact(_ne)}") from _ne
            _mark_nasdaq_fallback()
            _nq = [q for q in _nrows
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

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(_enrich_one, tickers))

    return {r["ticker"]: r for r in results}


def batch_vol_surge_ratios(tickers, max_workers: int = 16) -> dict:
    """거래량 급증 비율(최근 3일 평균 거래량 / 최근 3개월 평균 거래량)만 가볍게 계산.
    enrich_screener_results와 같은 공식이지만 일봉(Volume)만 쓰고 .info는 조회하지 않는다.
    마감 후 스캔은 거래량 급증 후보를 최대 250개까지 받아오는데, 후보 전부를 풍부하게 조회하면
    .info 250번이 나가 스캔이 느려진다. 그래서 이 경량 버전으로 먼저 걸러내고,
    살아남은 종목만 뒤에서 enrich_screener_results로 정식 조회한다.
    일봉은 fetch_history 캐시(ttl 300초)를 공유하므로, 살아남은 종목의 일봉은 뒤에서 다시 안 받는다.
    반환: {티커: 비율(float), 실패하면 None}"""
    def _one(t):
        try:
            hist = fetch_history(t)
            if hist is None or hist.empty or len(hist) < 2:
                return t, None
            v = hist.dropna()["Volume"]
            if len(v) < 2:
                return t, None
            vol_3d = float(v.tail(3).mean())
            vol_3m_window = v.tail(63) if len(v) >= 20 else v
            vol_3m = float(vol_3m_window.mean())
            return t, (round(vol_3d / vol_3m, 2) if vol_3m > 0 else 0.0)
        except Exception as _e:
            _log_err("batch_vol_surge_ratios:" + t, _e)
            return t, None
    out = {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for t, r in ex.map(_one, tickers):
            out[t] = r
    return out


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

@st.cache_data(ttl=60, show_spinner=False)
def fetch_display_quote(ticker: str) -> dict:
    """종목 카드 표시 전용 최신가 — 프리마켓/애프터/데이장 시간외 체결까지 반영한다.

    분석·점수 입력(hist)은 건드리지 않는다. 소스는 Yahoo 1분봉(prepost)의
    마지막 체결 + info의 pre/postMarketPrice. 야간 ATS(토스 데이마켓,
    20:00~04:00 ET) 체결은 Yahoo에 안 잡히므로, 그 시간대에는 마지막
    애프터 체결가와 시각을 '데이장 미반영' 라벨과 함께 돌려준다.
    반환: {price, base, pct, label, asof, note} 또는 {} (실패 시)."""
    try:
        tk = yf.Ticker(ticker)
        info = tk.info or {}
        bars = tk.history(period="5d", interval="1m", prepost=True)
    except Exception as _e:
        _log_err("fetch_display_quote:" + ticker, _e)
        return {}
    try:
        now_et = pd.Timestamp.now(tz="America/New_York")
        reg = float(info.get("regularMarketPrice") or 0)
        prev = float(info.get("regularMarketPreviousClose") or 0)
        pre = float(info.get("preMarketPrice") or 0)
        post = float(info.get("postMarketPrice") or 0)
        state = str(info.get("marketState") or "").upper()

        bar_px, bar_ts = 0.0, None
        if bars is not None and not bars.empty:
            bars = bars.dropna(subset=["Close"])
            if not bars.empty:
                bar_px = float(bars["Close"].iloc[-1])
                bar_ts = pd.Timestamp(bars.index[-1])
                if bar_ts.tzinfo is None:
                    bar_ts = bar_ts.tz_localize("America/New_York")
                else:
                    bar_ts = bar_ts.tz_convert("America/New_York")

        def _session_of(ts):
            m = ts.hour * 60 + ts.minute
            if 240 <= m < 570:
                return "프리마켓"
            if 570 <= m < 960:
                return "정규장"
            if 960 <= m < 1200:
                return "애프터"
            return "데이장"

        now_m = now_et.hour * 60 + now_et.minute
        price, base, label, note = 0.0, 0.0, "", ""
        if state == "REGULAR" or (now_et.weekday() < 5 and 570 <= now_m < 960):
            price = bar_px if (bar_ts is not None and bar_ts.date() == now_et.date()) else reg
            base, label = prev, "정규장"
        elif 240 <= now_m < 570 and now_et.weekday() < 5:
            # 프리마켓: info preMarketPrice 우선, 없으면 마지막 프리마켓 봉
            price = pre or (bar_px if bar_ts is not None and _session_of(bar_ts) == "프리마켓"
                            and bar_ts.date() == now_et.date() else 0.0)
            base, label = reg, "프리마켓"
            if not price:
                price, label = reg, "전일 종가"
                note = "프리마켓 체결 없음"
        elif 960 <= now_m < 1200 and now_et.weekday() < 5:
            price = post or bar_px
            base, label = reg, "애프터"
        else:
            # 야간(데이장)·주말: Yahoo는 야간 ATS 체결을 주지 않는다.
            # 마지막 봉이 야간 시간대면 데이장 체결로 보고, 아니면 애프터 종가로 정직하게 라벨링.
            if bar_ts is not None and _session_of(bar_ts) == "데이장" and bar_px > 0:
                price, base, label = bar_px, reg, "데이장"
            elif post > 0 or bar_px > 0:
                price = post or bar_px
                base, label = reg, "애프터 종가"
                note = "데이장(야간) 미반영" if now_et.weekday() < 5 else "주말 · 마지막 체결"
            else:
                price, base, label = reg, prev, "전일 종가"
        if price <= 0:
            return {}
        # 데이장 미반영 고지 자동화(2026-12-30 보완): 정규장 외 시간에 표시 가격이
        # 전일 종가와 같으면 야간 ATS(데이장) 체결이 반영 안 된 가격일 수 있음을 알린다.
        if label != "정규장" and prev > 0 and abs(price - prev) < 1e-9 and "데이장" not in note:
            note = (note + " · " if note else "") + "데이장 미반영 가능"
        pct = (price / base - 1) * 100 if base > 0 else None
        asof = ""
        if bar_ts is not None and label != "정규장":
            asof = bar_ts.tz_convert("Asia/Seoul").strftime("%m/%d %H:%M KST")
        return {"price": price, "base": base, "pct": pct, "label": label,
                "asof": asof, "note": note}
    except Exception as _e:
        _log_err("fetch_display_quote:" + ticker, _e)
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
        f'<span class="v5d-chip">{_html_lib.escape(EVENT_LABELS[c][0])} {ev["counts"][c]}건</span>'
        for c in EVENT_ORDER if c in ev["counts"])
    return (f'<div class="v5d-row"><div class="v5d-dot v5d-dot-down"></div><div>'
            f'<strong>이벤트 감지 — 합병·인수·파산</strong>'
            f'<div class="v5d-chips" style="margin-top:6px;">{chips}</div></div></div>')


def render_event_signals(ev: dict):
    """합병·인수·파산 이벤트 카드. 없으면 한 줄로만 표시한다."""
    if not ev or not ev.get("items"):
        st.markdown(_v5d_card("합병·인수·파산 신호",
                              _v5d_row("neu", f"감지된 신호 없음 · 최근 뉴스 {EVENT_NEWS_DAYS}일 · "
                                              f"SEC 공시 {EVENT_SEC_DAYS}일 기준")),
                    unsafe_allow_html=True)
        return
    dots = {"bankruptcy": "down", "distress": "neu", "target": "neu",
            "merger": "neu", "acquisition": "neu"}
    rows = ""
    for it in ev["items"][:8]:
        title = _html_lib.escape(str(it.get("title", "")))
        link = str(it.get("link") or "")
        if link.startswith(("http://", "https://")):
            title = (f'<a href="{_html_lib.escape(link, quote=True)}" target="_blank" '
                     f'rel="noopener">{title}</a>')
        label = _html_lib.escape(EVENT_LABELS[it["category"]][1])
        rows += _v5d_row(dots[it["category"]],
                         f"<strong>{label}</strong> · {it.get('date') or '날짜 미상'} · "
                         f"{_html_lib.escape(it.get('source', ''))} — {title}")
    rows += ('<div class="v5d-foot">키워드·공시 서식 기반 자동 감지입니다. '
             '다른 회사 소식이 섞이거나 오탐일 수 있으니 원문을 확인하세요.</div>')
    st.markdown(_v5d_card("합병·인수·파산 신호", rows, risk=True), unsafe_allow_html=True)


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


# ── 재료 소스 재시도 + 조회 실패 표시 (2026-12-06 개정) ──
# StockTitan이 병렬 스캔 때 403/429를 간헐적으로 뱉어(매 라운드 ~30%) 촉매가 0점이 되던 일을 막는다.
# fetch_* 함수는 실패해도 []를 반환하므로, "조회 실패"와 "뉴스 없음"을 구분하려고 실패 여부를 따로 기록한다.
_fetch_failed = {}
_fetch_failed_lock = threading.Lock()


def _call_with_retry(fn, *args, **kwargs):
    """403/429/타임아웃/연결 오류 시 최대 2회 재시도 (백오프 + 지터, 간격 1~3초).
    404는 종목별 사유라 재시도하지 않는다. 끝까지 실패하면 마지막 예외를 다시 던진다."""
    last_exc = None
    for attempt in range(3):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_exc = e
            if "404" in str(e):
                break
            if attempt < 2:
                time.sleep(min(3.0, random.uniform(1.0, 2.0) * (2 ** attempt)))
    raise last_exc


def _fetch_mark_failed(src: str, ticker: str):
    with _fetch_failed_lock:
        _fetch_failed[(src, str(ticker or "").upper())] = True


def _fetch_mark_ok(src: str, ticker: str):
    with _fetch_failed_lock:
        _fetch_failed.pop((src, str(ticker or "").upper()), None)


def _fetch_take_failed(src: str, ticker: str) -> bool:
    with _fetch_failed_lock:
        return bool(_fetch_failed.pop((src, str(ticker or "").upper()), False))


def _fetch_clear_marks(ticker: str):
    with _fetch_failed_lock:
        for src in ("titan", "sec8k"):
            _fetch_failed.pop((src, str(ticker or "").upper()), None)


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
    """StockTitan 헤드라인 [{title, link, dt}] — 번역·상세 조회 없이 목록만 (스캐너용, 가볍다). 실패하면 [].
    403/429/타임아웃/연결 오류 시 2회 재시도한다 (2026-12-06 개정: 병렬 스캔 시 Titan 403/429 간헐 발생)."""
    try:
        out = _call_with_retry(_fetch_titan_headlines_cached, ticker)
        _fetch_mark_ok("titan", ticker)
        return out
    except Exception as _e:
        _fetch_mark_failed("titan", ticker)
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


@st.cache_data(ttl=86400, show_spinner=False)
def _sec_ticker_to_cik() -> dict:
    """티커 → 숫자 CIK 매핑 (SEC company_tickers.json). 실패하면 {}.
    browse-edgar CGI는 CIK에 티커를 넣으면 Atom이 아닌 HTML 회사 페이지를
    돌려줘서 8-K 조회가 빈손으로 끝나므로, 숫자 CIK으로 바꿔서 조회한다."""
    try:
        resp = get_http_session().get(
            "https://www.sec.gov/files/company_tickers.json",
            headers=_sec_headers(), timeout=15)
        if resp.status_code != 200:
            return {}
        out = {}
        for v in resp.json().values():
            t = str(v.get("ticker", "")).upper()
            if t:
                out[t] = str(v.get("cik_str", "")).zfill(10)
        return out
    except Exception as _e:
        _log_err("_sec_ticker_to_cik", _e)
        return {}


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_sec_8k_cached(ticker: str) -> list:
    cik = _sec_ticker_to_cik().get(ticker.upper(), ticker)
    url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=" + requests.utils.quote(cik)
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
    """종목의 최근 8-K 중 재료로 볼 수 있는 항목 [{title, link, dt, cls}]. 실패하면 [].
    403/429/타임아웃/연결 오류 시 2회 재시도한다 (2026-12-06 개정)."""
    try:
        out = _call_with_retry(_fetch_sec_8k_cached, _norm_ticker(ticker).replace(".", "-"))
        _fetch_mark_ok("sec8k", ticker)
        return out
    except Exception as _e:
        _fetch_mark_failed("sec8k", ticker)
        _log_err("fetch_sec_8k_catalysts:" + str(ticker), _e)
        return []


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(t or "").lower())[:60]


# ── 재료 소스 차단기: 한 스캔 안에서 Titan/SEC 8-K가 403·429로 막히면 남은 종목은 건너뛴다 ──
# 공용 클라우드 IP가 차단된 경우, 종목마다 왕복만 하고 결과는 안 나오는 낭비를 막는다.
# attach_catalysts 시작 시 10분짜리 스캔 창을 열고 실패 횟수를 0으로 초기화한다.
# 스캔 창 밖(단건 조회)에서는 차단기가 동작하지 않는다.
_CIRCUIT_TRIP = 2
_circuit = {"active_until": 0.0, "titan": 0, "sec8k": 0}
_circuit_lock = threading.Lock()


def _circuit_scan_begin():
    with _circuit_lock:
        _circuit["active_until"] = time.time() + 600
        _circuit["titan"] = 0
        _circuit["sec8k"] = 0


def _circuit_open(src: str) -> bool:
    with _circuit_lock:
        if time.time() > _circuit["active_until"]:
            return False
        return _circuit.get(src, 0) >= _CIRCUIT_TRIP


def _circuit_note(src: str, exc: Exception):
    # 403·429만 차단 대상으로 삼는다. 404(해당 종목 헤드라인 없음) 등은 종목별 사유라 제외한다.
    if "403" in str(exc) or "429" in str(exc):
        with _circuit_lock:
            _circuit[src] = _circuit.get(src, 0) + 1


# ── 촉매 결과 디스크 캐시: 조회 실패 시 직전 스캔 결과로 폴백 (2026-12-06 개정) ──
# StockTitan이 병렬 스캔 때 403/429를 간헐적으로 뱉어(매 라운드 ~30%) 촉매가 0점이 되는 일을 막는다.
# 조회에 실패한 종목에 한해서만 TTL(12시간) 안의 캐시를 쓴다. 소스가 살아 있을 때는 항상 실시간 조회를 쓴다.
# 캐시가 없는 종목·빈손이 정상인 종목은 캐시를 쓰지 않는다. 쓰기 실패 시 조용히 무시하고 기존 동작을 유지한다.
_CATALYST_CACHE_TTL = 12 * 3600  # 초


def _catalyst_cache_path() -> str:
    try:
        base = os.path.dirname(os.path.realpath(__file__))
    except Exception:
        base = os.getcwd()
    return os.path.join(base, "catalyst_cache.json")


def _catalyst_cache_load() -> dict:
    """디스크 캐시 읽기. 실패·파손 시 빈 dict (기존 동작 유지)."""
    try:
        with open(_catalyst_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _catalyst_cache_save(entries: dict) -> None:
    """신규 항목을 기존 캐시에 합쳐 저장 (원자적 교체, 만료 항목 정리). 실패 시 조용히 무시한다."""
    if not entries:
        return
    try:
        path = _catalyst_cache_path()
        merged = _catalyst_cache_load()
        merged.update(entries)
        now = time.time()
        merged = {k: v for k, v in merged.items()
                  if isinstance(v, dict) and now - float(v.get("saved_at", 0)) <= _CATALYST_CACHE_TTL}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _catalyst_cache_lookup(ticker: str, cache: dict):
    """TTL 안의 캐시 항목을 detect_catalysts 결과 형태로 되돌린다. 없거나 만료되면 None.
    hours는 저장 시점 기준이므로 경과 시간만큼 보정하고, 7일 윈도우를 벗어난 항목은 버린다."""
    ent = cache.get(str(ticker or "").upper())
    if not isinstance(ent, dict):
        return None
    saved_at = ent.get("saved_at")
    cats = ent.get("cats")
    if not saved_at or not isinstance(cats, list) or not cats:
        return None
    try:
        elapsed_h = (time.time() - float(saved_at)) / 3600
    except Exception:
        return None
    if elapsed_h > _CATALYST_CACHE_TTL / 3600:
        return None
    out = []
    for c in cats:
        if not isinstance(c, dict):
            continue
        try:
            h = float(c.get("hours", 0)) + elapsed_h
        except Exception:
            continue
        if h > 7 * 24:
            continue
        d = dict(c)
        d["hours"] = h
        d["age"] = _age_text(h)
        out.append(d)
    if not out:
        return None
    out.sort(key=lambda x: x["hours"])
    return out


# ── 과거 분석 이력 DB: research_notes 딥리서치 축적본 (2026-12-29 추가) ──
# analysis_history.json(앱 파일과 같은 폴더)을 읽어 입력 티커의 과거 판정·확인/파기 레벨을 보여준다.
# 파일이 없거나 파손돼도 조용히 건너뛴다(기존 동작 유지).
def _analysis_history_load() -> dict:
    try:
        base = os.path.dirname(os.path.realpath(__file__))
    except Exception:
        base = os.getcwd()
    try:
        with open(os.path.join(base, "analysis_history.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def render_analysis_history(ticker: str):
    """과거 딥리서치 이력이 있는 티커면 최신 판정과 이력을 접이식으로 표시한다."""
    t = str(ticker or "").strip().upper()
    if not t:
        return
    hist = (_analysis_history_load().get("tickers") or {}).get(t)
    if not hist:
        return
    last = hist[-1]
    with st.expander(f"과거 분석 이력 {len(hist)}건 · 최신 {last.get('date', '')} — {last.get('verdict', '')}", expanded=False):
        for h in reversed(hist):
            bits = [f"**{h.get('date', '')}**", h.get("verdict", "")]
            if h.get("price"):
                bits.append(f"분석가 {h['price']}")
            if h.get("confirm"):
                bits.append(f"확인 {h['confirm']}")
            if h.get("invalidate"):
                bits.append(f"파기 {h['invalidate']}")
            if h.get("catalyst"):
                bits.append(f"촉매 {h['catalyst']}")
            st.markdown(" · ".join(b for b in bits if b))
            if h.get("risk"):
                st.caption(f"리스크: {h['risk']}")
            if h.get("upside"):
                st.caption(f"상승 렌즈: {h['upside']}")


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
        if not _circuit_open("sec8k"):
            for h in fetch_sec_8k_catalysts(ticker) or []:
                _add(h["title"], h["link"], h["dt"], "SEC 8-K", cls=h["cls"])
    except Exception as _e:
        _circuit_note("sec8k", _e)
        _log_err("detect_catalysts:sec:" + ticker, _e)
    try:
        if not _circuit_open("titan"):
            for h in fetch_titan_headlines(ticker) or []:
                _add(h["title"], h["link"], h["dt"], "StockTitan")
    except Exception as _e:
        _circuit_note("titan", _e)
        _log_err("detect_catalysts:titan:" + ticker, _e)
    out.sort(key=lambda x: x["hours"])
    return out


def _set_catalyst_fields(r: dict, cats: list, off_days) -> None:
    """detect_catalysts 결과(cats)를 행(r)의 촉매 필드로 펼친다. 실시간 조회와 캐시 폴백이 같은 경로를 쓴다."""
    # 종류별로 가장 최신 1건만 남기고, 최신 2종류만 요약에 표시
    seen, pick = set(), []
    for c in cats:
        if c["key"] not in seen:
            seen.add(c["key"])
            pick.append(c)
    # 2026-12-30 보완: 키워드 자동 분류는 오분류가 잦아(예: 매출 가이던스를
    # '계약·수주', 라이선스 갱신을 'FDA·임상'으로 표시) 표시용 문자열에서는
    # 종류를 단정하지 않는다. 자동 분류 라벨은 catalyst_label_auto에 남겨
    # 딥리서치·디버깅에서만 참고하고, 화면·요약에는 '확인 중'으로 낸다.
    r["catalyst_label_auto"] = " · ".join(f"{c['label']} {c['age']}" for c in pick[:2]) or "—"
    if pick:
        _head = "촉매 있음·확인 중" if any(c["good"] for c in cats) else "뉴스 있음·확인 중"
        r["catalyst"] = f"{_head} ({pick[0]['age']})"
    else:
        r["catalyst"] = "—"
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


def attach_catalysts(rows: list, limit: int = 30, max_workers: int = 10) -> None:
    """검색 결과 상위 limit개에 재료 정보를 병렬로 붙인다.
    - r["catalyst"]       : "촉매 있음·확인 중 (3시간 전)" 형태 요약 (없으면 "—").
                            종류 자동 분류는 r["catalyst_label_auto"]에만 남긴다(2026-12-30)
    - r["catalyst_ok"]    : 최근 48시간 안에 '호재성' 재료가 있으면 True (재료 필터용)
    - r["offering_days"]  : 가장 최근 오퍼링 관련 SEC 공시가 며칠 전인지 (없으면 None)
    - r["catalyst_cached"]: 조회 실패로 직전 스캔 캐시를 쓴 경우 True, 라벨에 "(이전 결과)" 표시 (2026-12-06 개정)
    - 종합점수 보정       : 오퍼링 공시가 7일 이내면 -10점, 30일 이내면 -5점 (희석 리스크)
    오퍼링 공시 일자는 SEC 서식 기반 추정이며 실제 공모 여부·규모는 원문 확인이 필요합니다."""
    targets = rows[:limit]
    _circuit_scan_begin()  # 이번 스캔에서만 Titan/SEC 8-K 차단기를 동작시킨다.
    cache = _catalyst_cache_load()  # 조회 실패 시에만 쓰는 폴백용 (실시간 조회가 우선)
    fresh_entries = {}

    def _one(r):
        t = str(r.get("ticker", "")).strip()
        _fetch_clear_marks(t)  # 이번 조회에서 생긴 실패 표시만 읽는다
        cats = detect_catalysts(t)
        used_cache = False
        if not cats and (_fetch_take_failed("titan", t) or _fetch_take_failed("sec8k", t)):
            # 조회 실패로 빈손인 경우에만 TTL 안의 캐시로 폴백한다 (2026-12-06 개정)
            cached = _catalyst_cache_lookup(t, cache)
            if cached is not None:
                cats = cached
                used_cache = True
        off_days = None
        try:
            offs = fetch_offering_history(t)
            if offs:
                d = pd.to_datetime(offs[0].get("date"), errors="coerce", utc=True)
                if pd.notna(d):
                    off_days = max((pd.Timestamp.now(tz="UTC") - d).days, 0)
        except Exception as _e:
            _log_err("attach_catalysts:offering:" + t, _e)
        return r, cats, off_days, used_cache

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for r, cats, off_days, used_cache in ex.map(_one, targets):
            _set_catalyst_fields(r, cats, off_days)
            r["catalyst_cached"] = bool(used_cache)
            if used_cache and r.get("catalyst") and r["catalyst"] != "—":
                r["catalyst"] = r["catalyst"] + " (이전 결과)"
            if cats and not used_cache:
                tk = str(r.get("ticker", "")).strip().upper()
                if tk:
                    fresh_entries[tk] = {
                        "saved_at": time.time(),
                        "cats": cats,
                        "score": r.get("catalyst_score", 0.0),
                        "label": r.get("catalyst", "—"),
                    }
    _catalyst_cache_save(fresh_entries)


def catalyst_summary_text(ticker: str, top: int = 2) -> str:
    """종목 하나의 재료 요약 문자열 (예: '촉매 있음·확인 중 (3시간 전)'). 없으면 '—'.
    종류는 자동 분류 오분류 때문에 단정하지 않는다(2026-12-30 보완).
    스캔(엑셀·즐겨찾기)처럼 종목별로 한 줄 요약만 필요할 때 사용합니다."""
    cats = detect_catalysts(ticker)
    if not cats:
        return "—"
    head = "촉매 있음·확인 중" if any(c["good"] for c in cats) else "뉴스 있음·확인 중"
    return f"{head} ({cats[0]['age']})"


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
    """현재가 위쪽 악성매물대(저항 구간) — 카드 1장 안 스탯 그리드 (최대 4개)"""
    zones = supply_data.get("zones", [])
    if not supply_data.get("has_data") or not zones:
        st.markdown(_v5d_card("매물대 저항",
                              _v5d_row("neu", "데이터가 부족하여 매물대를 산출할 수 없습니다")),
                    unsafe_allow_html=True)
        return

    # 강도별 수치 색상 — 강할수록 경고(파랑), 약할수록 상승(빨강) 톤
    strength_cls = {"매우 강함": "v5d-down", "강함": "", "보통": "v5d-up"}
    cells = ""
    for i, z in enumerate(zones, start=1):
        cells += _v5d_stat(
            f'저항 구간 {i} · 현재가 대비 +{z["gap_pct"]:.1f}%',
            f'${z["low"]:.2f} ~ ${z["high"]:.2f}',
            f'<span class="{strength_cls.get(z["strength"], "")}">{z["strength"]}</span>'
            f' · 거래량 {z["volume"]:,.0f}주')
    grid_cls = "v5d-grid v5d-grid-2" if len(zones) <= 2 else "v5d-grid"
    st.markdown(_v5d_card("매물대 저항", f'<div class="{grid_cls}">{cells}</div>',
                          sub="돌파 저항선"),
                unsafe_allow_html=True)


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
    """돌파 가능성 카드 — 점수·판정·게이지만 먼저 보이고, 구성요소 근거는 접이식으로."""
    if not calc.get("has_zone"):
        st.markdown(_v5d_card("돌파 가능성",
                              _v5d_row("up", "현재가 위쪽에 감지된 악성매물대가 없습니다 — "
                                             "저항 없이 신고가 경신 가능 구간입니다")),
                    unsafe_allow_html=True)
        return

    tier_style = {"high": ("#E63946", "up"), "mid": ("#8A8A8A", "neu"), "low": ("#1D3557", "down")}
    fill_color, dot = tier_style.get(calc["tier"], ("#9CA3AF", "neu"))
    score = calc["score"]
    body = (
        _v5d_row(dot, f"<strong>{calc['label']}</strong> · 가장 가까운 저항 "
                      f"<strong>${calc['zone_low']:.2f} ~ ${calc['zone_high']:.2f}</strong> "
                      f"({calc['zone_strength']})")
        + f'<div style="display:flex;justify-content:space-between;align-items:baseline;margin:10px 0 4px;">'
          f'<span class="v5d-label">돌파 가능성 종합 점수</span>'
          f'<span style="font-size:20px;font-weight:700;color:{fill_color};">{score:.0f}점</span></div>'
          f'<div class="v5d-bar"><div class="v5d-bar-fill" '
          f'style="width:{score}%;background:{fill_color};"></div></div>'
    )
    st.markdown(_v5d_card("돌파 가능성", body, sub="악성매물대 기준"), unsafe_allow_html=True)

    with st.expander("돌파 점수 구성 보기", expanded=False):
        factors_html = ""
        for name, val, max_val, note in calc["factors"]:
            pct = round(val / max_val * 100) if max_val else 0
            factors_html += (
                f'<div style="margin-bottom:10px;">'
                f'<div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">'
                f'<span style="color:#9CA3AF;font-weight:600;">{name}</span>'
                f'<span style="color:#9CA3AF;">{val:.0f} / {max_val:.0f}</span></div>'
                f'<div class="v5d-bar" style="height:6px;">'
                f'<div class="v5d-bar-fill" style="width:{pct}%;background:{fill_color};"></div></div>'
                f'<div class="v5d-note">{note}</div></div>'
            )
        st.markdown(factors_html
                    + '<div class="v5d-foot">절대적 매수·매도 신호가 아닌 참고 지표이며, '
                      '매물대·거래량·RSI·MACD를 단순 가중 합산한 값입니다.</div>',
                    unsafe_allow_html=True)


# ════════════════════════════════════════════════════════════════
# 급등주 검색기 / 즐겨찾기 스캔 공용 — 종합 점수(스코어 랭킹) 계산
# ════════════════════════════════════════════════════════════════
    # ════════════════════════════════════════════════════════════════
# Part 5 / 스톡타이탄 크롤링 ~ 소셜 미디어 렌더링
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 스톡타이탄 크롤링 함수
# #3 render_news_section 위로 이동 / #13 User-Agent 랜덤 순환
# ════════════════════════════════════════════════════════════════
_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
]

def _random_headers() -> dict:
    """#13 매 요청마다 무작위 User-Agent 사용"""
    return {"User-Agent": random.choice(_USER_AGENTS)}

@st.cache_resource
def get_http_session() -> requests.Session:
    """전역에서 재사용할 HTTP 세션 생성 (Keep-Alive 유지로 성능 향상).

    매 요청마다 새 TCP/TLS 연결을 맺는 대신 커넥션 풀을 재사용해
    스톡타이탄 크롤링의 반복 호출 성능을 개선한다.
    """
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=20)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

def _extract_titan_date(link_tag) -> str:
    """#4 날짜 파싱 로직을 별도 함수로 캡슐화.

    링크 태그의 부모 요소를 최대 4단계까지 탐색하며 datetime 속성이나
    날짜 관련 class를 가진 요소를 찾아 'MMM DD, YYYY' 형식으로 반환한다.
    찾지 못하면 '날짜 미확인'을 반환한다.
    """
    parent = link_tag.parent
    for _ in range(4):                     # 최대 4단계 상위 탐색
        if parent is None:
            break
        date_el = parent.find(attrs={"datetime": True})
        if not date_el:
            date_el = parent.find(class_=lambda x: x and any(
                kw in x.lower() for kw in ("date", "time", "published", "when")
            ))
        if date_el:
            raw_date = date_el.get("datetime") or date_el.text.strip()
            try:
                # 1차: ISO 형식 파싱 시도 (2024-05-01T12:34:56...)
                dt = datetime.fromisoformat(raw_date[:19])
                return dt.strftime("%b %d, %Y")
            except Exception:
                # 2차 폴백: 정규식으로 YYYY-MM-DD 또는 유사 패턴 추출
                _m = re.search(
                    r'(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})'   # YYYY-MM-DD 계열
                    r'|(\w{3,9})\s+(\d{1,2}),?\s+(\d{4})',       # "May 1, 2024" 계열
                    raw_date or ""
                )
                if _m:
                    try:
                        if _m.group(1):   # YYYY-MM-DD 계열 매칭
                            dt2 = datetime(int(_m.group(1)), int(_m.group(2)), int(_m.group(3)))
                            return dt2.strftime("%b %d, %Y")
                        else:             # "May 1, 2024" 계열 매칭
                            raw_eng = f"{_m.group(4)} {_m.group(5)} {_m.group(6)}"
                            dt2 = datetime.strptime(raw_eng, "%B %d %Y") if len(_m.group(4)) > 3 \
                                  else datetime.strptime(raw_eng, "%b %d %Y")
                            return dt2.strftime("%b %d, %Y")
                    except Exception:
                        return raw_date[:20] if raw_date else "날짜 미확인"
                else:
                    # 3차 최후 폴백: 원문 앞부분을 그대로 사용
                    return raw_date[:20].strip() if raw_date else "날짜 미확인"
        parent = parent.parent
    return "날짜 미확인"

def _fetch_detail(link: str, headers: dict):
    """상세 페이지에서 감성·임팩트를 병렬로 가져오는 내부 함수"""
    sentiment, impact = "Unknown", "Normal"
    try:
        detail_resp = get_http_session().get(link, headers=headers, timeout=5)
        if detail_resp.status_code == 200:
            detail_soup = BeautifulSoup(detail_resp.text, 'html.parser')
            sentiment_box = detail_soup.find(class_=lambda x: x and 'sentiment' in x.lower())
            if sentiment_box:
                text = sentiment_box.text.lower()
                if 'positive' in text:   sentiment = "Positive"
                elif 'negative' in text: sentiment = "Negative"
                elif 'neutral' in text:  sentiment = "Neutral"
            if 'high impact' in detail_soup.text.lower():
                impact = "High Impact"
    except Exception as _e:
        _log_err("_fetch_detail", _e)
        pass
    return sentiment, impact

@st.cache_data(ttl=300, show_spinner=False)
def get_stock_titan_data(ticker: str) -> list:
    url     = f"https://www.stocktitan.net/overview/{ticker}/"
    session = get_http_session()  # 커넥션 풀 재사용
    headers = _random_headers()   # #13

    try:
        response = session.get(url, headers=headers, timeout=8)
        if response.status_code != 200:
            return []

        soup    = BeautifulSoup(response.text, 'html.parser')
        pattern = re.compile(
            rf"/news/{re.escape(ticker)}/(?!page-)[^/]+\.html$", re.IGNORECASE
        )
        link_tags = soup.find_all('a', href=pattern)

        # 1단계: 기사 목록 파싱 (번역은 여기서 하지 않음 — 2단계와 동시 실행)
        raw_list   = []
        seen_links = set()
        for link_tag in link_tags:
            title = link_tag.text.strip()
            href  = link_tag['href']
            if not title or not href:
                continue
            link = href if href.startswith('http') else "https://www.stocktitan.net" + href
            if link in seen_links:
                continue
            seen_links.add(link)

            # #4 날짜 파싱 — 부모 태그에서 날짜 요소 탐색 (별도 함수로 캡슐화)
            date_str = _extract_titan_date(link_tag)

            raw_list.append({"date": date_str, "title_en": title, "link": link})
            if len(raw_list) >= 3:
                break

        # 2단계: 상세 페이지 병렬 요청 + 제목 번역을 "동시에" 실행
        # 서로 의존관계가 없으므로 같은 스레드풀에 번역 작업도 함께 제출해 병렬로 겹쳐 실행.
        # 번역 API 키는 메인 스레드(여기)에서 읽어 인자로 넘긴다(워커 스레드에서 session_state 접근 금지).
        api_key = st.session_state.get("gemini_api_key", "")
        detail_results = {}
        with ThreadPoolExecutor(max_workers=6) as executor:
            future_to_link = {
                executor.submit(_fetch_detail, item["link"], _random_headers()): item["link"]
                for item in raw_list
            }
            translate_future = executor.submit(
                translate_texts_batch, [item["title_en"] for item in raw_list], api_key
            )
            for future in as_completed(future_to_link):
                link = future_to_link[future]
                detail_results[link] = future.result()
            translations = translate_future.result()

        # 3단계: 결합
        news_list = []
        for item in raw_list:
            sentiment, impact = detail_results.get(item["link"], ("Unknown", "Normal"))
            title_ko = translations.get(item["title_en"], item["title_en"])
            news_list.append({**item, "title": title_ko, "sentiment": sentiment, "impact": impact})

        return news_list
    except Exception as _e:
        _log_err("get_stock_titan_data", _e)
        return []

# ════════════════════════════════════════════════════════════════
# 소셜 미디어 — StockTwits
# ════════════════════════════════════════════════════════════════
@st.cache_data(ttl=300, show_spinner=False)
def fetch_stocktwits(ticker: str) -> dict:
    """
    StockTwits 공개 API → 실패 시 yfinance 뉴스 감성 분석으로 자동 대체.
    반환: { "bull": int, "bear": int, "messages": list[dict], "source": str }
    """
    # ── 1차: StockTwits API ─────────────────────────────────────
    url = f"https://api.stocktwits.com/api/2/streams/symbol/{ticker}.json"
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
            "Accept": "application/json",
            "Referer": "https://stocktwits.com/",
        }
        resp = requests.get(url, headers=headers, timeout=6)
        if resp.status_code == 200:
            data = resp.json()
            messages_raw = data.get("messages", [])
            bull = sum(1 for m in messages_raw
                       if (m.get("entities", {}).get("sentiment") or {}).get("basic") == "Bullish")
            bear = sum(1 for m in messages_raw
                       if (m.get("entities", {}).get("sentiment") or {}).get("basic") == "Bearish")
            messages = []
            for m in messages_raw[:8]:
                raw_body = (m.get("body") or "").strip()
                if not raw_body:
                    continue
                body = BeautifulSoup(raw_body, "html.parser").get_text(separator=" ").strip()
                # body에 여전히 HTML 태그가 남아 있으면 건너뜀
                if not body or "<" in body:
                    continue
                sentiment = (m.get("entities", {}).get("sentiment") or {}).get("basic", "")
                likes_obj = m.get("likes", {})
                likes     = likes_obj.get("total", 0) if isinstance(likes_obj, dict) else 0
                username  = (m.get("user") or {}).get("username", "익명")
                created   = (m.get("created_at") or "")[:10]
                msg_id    = m.get("id", "")
                link = (f"https://stocktwits.com/{username}/message/{msg_id}"
                        if msg_id else f"https://stocktwits.com/{username}")
                messages.append({
                    "user": username, "body_en": body, "sentiment": sentiment,
                    "likes": likes, "date": created, "link": link,
                })
            if messages:
                # 원문 보기 클릭 없이 바로 한글로 보이도록 StockTwits 본문도 일괄 번역
                _translations = translate_texts_batch([m["body_en"] for m in messages])
                for m in messages:
                    m["body"] = _translations.get(m["body_en"], m["body_en"])
                return {"bull": bull, "bear": bear, "messages": messages, "source": "stocktwits"}
    except Exception as _e:
        _log_err("fetch_stocktwits", _e)
        pass

    # ── 2차 fallback: yfinance 뉴스 + 키워드 감성 분류 ──────────
    POS_KW = {"beat", "bullish", "surge", "soar", "rally", "up", "gain", "buy",
              "upgrade", "strong", "growth", "profit", "record", "positive"}
    NEG_KW = {"miss", "bearish", "drop", "fall", "decline", "cut", "downgrade",
              "loss", "weak", "lawsuit", "fraud", "sell", "negative", "concern"}

    try:
        raw_news = yf.Ticker(ticker).news or []
    except Exception as _e:
        _log_err("fetch_stocktwits", _e)
        raw_news = []

    # 후보를 모두 추린 뒤 한 번에 병렬 번역 (배치 캐시 저장도 배치당 1회).
    entries    = []
    bull, bear = 0, 0
    for item in raw_news[:10]:
        parsed  = parse_yahoo_news_item(item)
        title   = parsed["title"]
        if not title or title == "제목 없음":
            continue
        words   = set(title.lower().split())
        is_bull = bool(words & POS_KW)
        is_bear = bool(words & NEG_KW)
        if is_bull and not is_bear:
            sentiment = "Bullish"; bull += 1
        elif is_bear and not is_bull:
            sentiment = "Bearish"; bear += 1
        else:
            sentiment = ""
        entries.append({
            "user": parsed["publisher"], "title_en": title,
            "sentiment": sentiment, "likes": 0,
            "date": "", "link": parsed["link"],
        })
        if len(entries) >= 8:
            break

    translations = translate_texts_batch([e["title_en"] for e in entries])
    messages = [
        {
            "user": e["user"], "body": translations.get(e["title_en"], e["title_en"]),
            "body_en": e["title_en"], "sentiment": e["sentiment"], "likes": e["likes"],
            "date": e["date"], "link": e["link"],
        }
        for e in entries
    ]

    return {"bull": bull, "bear": bear, "messages": messages, "source": "yahoo"}


def render_social_section(ticker_input: str):
    """소셜 미디어 의견 탭 — StockTwits"""
    ui_section_header(mono_icon_badge("chat", color="#9CA3AF"), "소셜 미디어 투자자 의견")

    with st.spinner("StockTwits 실시간 데이터 수집 중..."):
        st_data = fetch_stocktwits(ticker_input)

    # ── StockTwits / Yahoo Finance fallback ─────────────────────
    src = st_data.get("source", "") if st_data else ""
    if src == "stocktwits":
        src_icon_key = "quote"
        src_label = "StockTwits"
        src_color = "#9CA3AF"
        src_badge_cls = "platform-badge"
    else:
        src_icon_key = "news"
        src_label = "Yahoo Finance 뉴스 감성 분석"
        src_color = "#9CA3AF"
        src_badge_cls = "platform-badge"

    st.markdown(
        f'''<div class="section-header" style="margin-top:0.3rem;">
            {mono_icon_badge(src_icon_key, color=src_color, size=26, glyph_size=13)}
            <div class="section-title" style="color:{src_color};font-size:0.88rem;">{src_label}</div>
        </div>''',
        unsafe_allow_html=True,
    )

    if src == "yahoo" and st_data and st_data.get("messages"):
        st.markdown(
            '''<div class="glass-card"><div class="status-row"><div class="status-item">
                <div class="status-dot dot-yellow"></div>
                <div class="status-text">StockTwits API 연결 불가 — Yahoo Finance 최신 뉴스 헤드라인으로 감성을 분석합니다.</div>
            </div></div></div>''',
            unsafe_allow_html=True,
        )

    if not st_data or not st_data.get("messages"):
        st.markdown(
            '''<div class="glass-card"><div class="status-row"><div class="status-item">
                <div class="status-dot dot-yellow"></div>
                <div class="status-text">소셜 데이터를 불러올 수 없습니다.</div>
            </div></div></div>''',
            unsafe_allow_html=True,
        )
    else:
        bull  = st_data.get("bull", 0)
        bear  = st_data.get("bear", 0)
        total = bull + bear
        bull_pct = round(bull / total * 100) if total else 50

        bar_label = "투자 심리 게이지" if src == "stocktwits" else "뉴스 감성 분포"
        st.markdown(f"""
        <div class="sentiment-bar-wrap">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.4rem;">
                <span style="font-size:0.72rem;font-weight:700;color:rgba(156,163,175,0.7);letter-spacing:0.8px;text-transform:uppercase;">{bar_label}</span>
                <span style="font-size:0.72rem;color:rgba(156,163,175,0.6);">총 {total}건 &nbsp;·&nbsp; Bull {bull} &nbsp;Bear {bear}</span>
            </div>
            <div class="sentiment-bar-track">
                <div class="sentiment-bar-fill" style="width:{bull_pct}%;"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:0.7rem;color:rgba(156,163,175,0.5);margin-top:0.25rem;">
                <span>Bullish {bull_pct}%</span>
                <span>Bearish {100 - bull_pct}%</span>
            </div>
        </div>""", unsafe_allow_html=True)

        for msg in st_data["messages"]:
            sent = msg["sentiment"]
            if sent == "Bullish":
                card_cls = "social-card social-bull"
                badge    = '<span class="bull-badge">Bullish</span>'
            elif sent == "Bearish":
                card_cls = "social-card social-bear"
                badge    = '<span class="bear-badge">Bearish</span>'
            else:
                card_cls = "social-card"
                badge    = ""

            likes_val  = msg.get("likes", 0)
            likes_html = f'<span>좋아요 {likes_val}</span>' if likes_val else ""
            user_name  = _safe_html(msg["user"])
            msg_date   = _safe_html(msg.get("date", ""))
            msg_body   = _safe_html(msg["body"])
            msg_body_en = _safe_html(msg.get("body_en", ""))
            msg_link   = _safe_url(msg["link"])

            # 날짜 표시 (yahoo fallback은 date 없음)
            date_html = f'<span>·</span><span>{msg_date}</span>' if msg_date else ""
            # yahoo fallback은 영문 원제목도 표시
            body_en_html = (f'<div style="font-size:0.75rem;color:rgba(156,163,175,0.45);margin-top:0.25rem;font-style:italic;">{msg_body_en}</div>'
                            if msg_body_en and msg_body_en != msg_body else "")
            # 출처 표시: stocktwits면 @username, yahoo면 뉴스사명
            if src == "stocktwits":
                source_html = f'<span class="platform-badge">StockTwits</span>{badge}<span>@{user_name}</span>{date_html}'
            else:
                source_html = f'<span class="{src_badge_cls}" style="background:rgba(255,255,255,0.12);color:#9CA3AF;border-color:rgba(255,255,255,0.25);">Yahoo Finance</span>{badge}<span>{user_name}</span>'

            card_html = (
                f'<div class="{card_cls}">' +
                f'<div class="social-meta">{source_html}</div>' +
                f'<div class="social-body">{msg_body}</div>' +
                body_en_html +
                f'<div class="social-stats">' +
                likes_html +
                (f'<a href="{msg_link}" target="_blank" style="color:rgba(156,163,175,0.4);text-decoration:none;font-size:0.72rem;">원문 보기 →</a>' if msg_link else "") +
                f'</div></div>'
            )
            st.markdown(card_html, unsafe_allow_html=True)


# ════════════════════════════════════════════════════════════════
# Part 6 / AI 차트 해석 (5분봉·1시간봉 추세, Gemini 호출, 탭 렌더링)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# #신규 AI 차트 해석 — 5분봉 + 1시간봉 단기추세 자동 분석 (진입 여부 / 저항선 돌파 가능성)
# ════════════════════════════════════════════════════════════════
CHART_ANALYSIS_MODEL = "gemini-2.5-flash"

CHART_ANALYSIS_SYSTEM_PROMPT = """당신은 단타/스윙 트레이더를 돕는 숙련된 기술적 분석가입니다.
사용자가 제공하는 '당일 5분봉 데이터', '1시간봉 단기 추세', '악성매물대(저항 구간) 분석 결과'를 근거로
한국어로 짧고 명료하게 답변하세요.

#개선 기존 5개 항목(흐름 요약/모멘텀/진입 판단/저항 돌파 가능성/리스크)을
읽는 데 오래 걸린다는 피드백을 반영해 3개 소제목으로 통합하고,
항목별 분량 상한(글머리 기호 1~2줄)을 명시함.

아래 3개 소제목만 이모지와 함께 사용하고, 각 항목은 글머리 기호 1~2줄로 핵심만 쓰세요.
전체 답변은 250자를 넘기지 마세요.

1. 현재 상황 — 시가 대비 등락률, 5분봉·1시간봉 추세 방향(일치/불일치), 저항 구간 돌파 가능성을 한 줄로
2. 진입 판단 — 매수 / 관망 중 하나를 고르고 핵심 근거 1가지만
3. 리스크 — 가장 중요한 리스크 요인 1가지만 (5분봉 신호가 1시간봉 추세와 반대 방향이면 이를 우선 언급, 합병·인수·파산 이벤트가 있으면 최우선 언급)

숫자는 주어진 데이터 범위 안에서만 근거로 사용하고, 데이터에 없는 값은 추측하지 마세요.
마지막 줄에 반드시 "이 분석은 참고용이며 투자 조언이 아닙니다."
라는 문구만 짧게 포함하세요."""


@st.cache_data(ttl=60, show_spinner=False)
def fetch_intraday_5min(ticker: str) -> pd.DataFrame:
    """당일 1분봉(프리·애프터마켓 포함)을 5분봉으로 리샘플링합니다.
    Session 열: 'REG'=정규장, 'EXT'=프리·애프터마켓 (미국 거래소 시간대일 때만 구분)."""
    try:
        raw = yf.Ticker(ticker).history(period="1d", interval="1m", prepost=True)
    except Exception as _e:
        _log_err("fetch_intraday_5min:" + ticker, _e)
        return pd.DataFrame()
    if raw is None or raw.empty:
        return pd.DataFrame()

    # 거래가 뜸한 종목은 period="1d" 요청에도 며칠치 데이터가 섞여 올 수 있어
    # 가장 최근 거래일 데이터만 남긴다(차트 x축이 늘어지는 문제 방지).
    raw.index = pd.to_datetime(raw.index)
    latest_date = raw.index.date.max()
    raw = raw[raw.index.date == latest_date]
    if raw.empty:
        return pd.DataFrame()

    ohlc = raw.resample("5min").agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum",
    }).dropna(subset=["Open"])

    # 세션 구분: 미국 시간대면 09:30~16:00(ET)만 정규장, 나머지는 프리·애프터마켓
    ohlc["Session"] = "REG"
    if "America/" in str(raw.index.tz):
        mins = ohlc.index.hour * 60 + ohlc.index.minute
        ohlc.loc[(mins < 570) | (mins >= 960), "Session"] = "EXT"
    return ohlc


@st.cache_data(ttl=300, show_spinner=False)
def fetch_hourly(ticker: str) -> pd.DataFrame:
    """최근 약 1개월 1시간봉(정규장). 단기 추세 판단용. 마지막 봉은 진행 중일 수 있음."""
    try:
        raw = yf.Ticker(ticker).history(period="1mo", interval="1h")
    except Exception as _e:
        _log_err("fetch_hourly:" + ticker, _e)
        return pd.DataFrame()
    if raw is None or raw.empty:
        return pd.DataFrame()
    return raw[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])


def calc_short_term_trend(df, fast: int = 9, slow: int = 21) -> dict:
    """봉 데이터(OHLC)로 단기 추세를 규칙 기반으로 판정한다.
    점수(-4~+4) = 종가 vs EMA(fast) ±1 + EMA(fast) vs EMA(slow) ±1
                  + EMA(fast) 3봉 기울기 ±1/0 + 최근 6봉 vs 직전 6봉 고점·저점 구조 ±1/0
    4=강한 상승, 3=상승, -3=하락, -4=강한 하락, 그 외=횡보·혼조. (slow+4봉 미만이면 '데이터 부족')"""
    need = slow + 4
    n = 0 if df is None else len(df)
    if df is None or df.empty or n < need:
        return {"label": "데이터 부족", "score": 0, "n": n, "need": need}

    close = df["Close"].astype(float)
    ema_f = close.ewm(span=fast, adjust=False).mean()
    ema_s = close.ewm(span=slow, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    g, l = float(gain.iloc[-1]), float(loss.iloc[-1])
    rsi = 100.0 if l == 0 and g > 0 else (50.0 if l == 0 else 100 - 100 / (1 + g / l))

    last, ef, es = float(close.iloc[-1]), float(ema_f.iloc[-1]), float(ema_s.iloc[-1])
    ef_prev = float(ema_f.iloc[-4])
    slope_pct = (ef / ef_prev - 1) * 100 if ef_prev else 0.0

    recent, prev = df.tail(6), df.iloc[-12:-6]
    hh = float(recent["High"].max()) > float(prev["High"].max())
    hl = float(recent["Low"].min()) > float(prev["Low"].min())
    lh = float(recent["High"].max()) < float(prev["High"].max())
    ll = float(recent["Low"].min()) < float(prev["Low"].min())
    struct = 1 if (hh and hl) else (-1 if (lh and ll) else 0)
    struct_txt = {1: "고점·저점 상승", -1: "고점·저점 하락", 0: "고점·저점 혼조"}[struct]

    score = (1 if last > ef else -1) + (1 if ef > es else -1) \
            + (1 if slope_pct > 0 else (-1 if slope_pct < 0 else 0)) + struct
    if score >= 4:
        label = "강한 상승"
    elif score == 3:
        label = "상승"
    elif score <= -4:
        label = "강한 하락"
    elif score == -3:
        label = "하락"
    else:
        label = "횡보·혼조"

    hi20, lo20 = float(df["High"].tail(20).max()), float(df["Low"].tail(20).min())
    pos20 = (last - lo20) / (hi20 - lo20) * 100 if hi20 > lo20 else 50.0
    return {"label": label, "score": score, "n": n, "fast": fast, "slow": slow,
            "close": last, "ema_fast": ef, "ema_slow": es, "rsi": rsi,
            "slope_pct": slope_pct, "structure": struct_txt,
            "hi20": hi20, "lo20": lo20, "pos20": pos20}


def _trend_line(name: str, t: dict) -> str:
    """추세 판정 결과를 한 줄 문장으로."""
    if t.get("label") == "데이터 부족":
        return f"{name}: 데이터 부족 ({t.get('n', 0)}봉 / 최소 {t.get('need', 25)}봉 필요)"
    rel = ">" if t["ema_fast"] > t["ema_slow"] else "<"
    return (f"{name}: {t['label']} · EMA{t['fast']} {rel} EMA{t['slow']} · "
            f"RSI {t['rsi']:.0f} · {t['structure']}")


def _trend_alignment(t5: dict, t1h: dict) -> str:
    """5분봉과 1시간봉의 방향이 맞는지 한 줄로."""
    def d(t):
        lab = t.get("label", "")
        if lab == "데이터 부족":
            return None
        return 1 if "상승" in lab else (-1 if "하락" in lab else 0)
    a, b = d(t5), d(t1h)
    if a is None or b is None:
        return ""
    if a == b == 1:
        return "5분봉·1시간봉 모두 상승 — 단기 방향 일치"
    if a == b == -1:
        return "5분봉·1시간봉 모두 하락 — 단기 방향 일치(약세)"
    if a == 1 and b == -1:
        return "1시간봉은 하락 추세인데 5분봉만 반등 — 추세 역행 반등일 수 있음"
    if a == -1 and b == 1:
        return "1시간봉 상승 추세 중 5분봉 눌림 — 조정 구간일 수 있음"
    if b == 0:
        return "1시간봉이 횡보·혼조 — 방향성이 약함"
    if a == 0:
        return "5분봉 횡보·혼조 — 1시간봉 방향 재확인 필요"
    return ""


def build_chart_analysis_prompt(ticker: str, candles: pd.DataFrame, supply_data: dict,
                                 extra_question: str = "", hourly=None, events=None) -> str:
    """5분봉 요약 통계 + 최근 캔들 목록 + 1시간봉 단기 추세 + 저항 구간 정보를 텍스트 프롬프트로 조립."""
    c = candles.copy()
    # 프리·애프터마켓 구분 열(Session)은 지표 계산에서 분리했다가 다시 붙인다
    _sess = c["Session"] if "Session" in c.columns else pd.Series("REG", index=c.index)
    c = calc_indicators(c.drop(columns=["Session"], errors="ignore"))  # RSI/MA 등 재사용 (5분봉 기준)
    c["Session"] = _sess.reindex(c.index).fillna("REG")

    reg = c[c["Session"] == "REG"]
    has_reg = not reg.empty
    ext_now = c["Session"].iloc[-1] == "EXT"
    base = reg if has_reg else c                 # 시가·VWAP 기준: 정규장 (아직 미개장이면 전체)

    day_open   = float(base["Open"].iloc[0])
    day_high   = float(c["High"].max())          # 고가/저가는 프리·애프터 포함
    day_low    = float(c["Low"].min())
    last_close = float(c["Close"].iloc[-1])
    total_vol  = float(c["Volume"].sum())
    base_vol   = float(base["Volume"].sum())
    typical    = (base["High"] + base["Low"] + base["Close"]) / 3
    vwap       = float((typical * base["Volume"]).sum() / base_vol) if base_vol > 0 else last_close
    pct_open   = (last_close - day_open) / day_open * 100 if day_open else 0.0
    last_rsi   = c["RSI"].iloc[-1]
    last_rsi_s = f"{last_rsi:.1f}" if pd.notna(last_rsi) else "N/A"

    session_label = "프리·애프터마켓" if ext_now else "정규장"
    open_label    = "정규장 시가" if has_reg else "프리마켓 첫 가격(정규장 미개장)"
    vwap_label    = "정규장" if has_reg else "프리마켓"
    pre = c[(c["Session"] == "EXT") & (c.index < reg.index[0])] if has_reg else c[c["Session"] == "EXT"]
    if not pre.empty:
        pre_line = (f"프리마켓 구간: 고가 ${pre['High'].max():.2f} / 저가 ${pre['Low'].min():.2f} / "
                    f"거래량 {int(pre['Volume'].sum()):,}주")
    else:
        pre_line = "프리마켓 구간: 거래 없음"

    recent = c.tail(5)
    up_count = int((recent["Close"] > recent["Open"]).sum())

    # 단기 추세: 5분봉(당일) + 1시간봉(최근 1개월) 규칙 기반 판정
    t5 = calc_short_term_trend(c)
    trend5_line = _trend_line("5분봉", t5)
    if hourly is not None and not hourly.empty:
        t1h = calc_short_term_trend(hourly)
        hourly_block = _trend_line("1시간봉", t1h)
        if t1h.get("label") != "데이터 부족":
            hourly_block += (f"\n최근 20개 1시간봉 고점 ${t1h['hi20']:.2f} / 저점 ${t1h['lo20']:.2f} "
                             f"(현재가 위치 {t1h['pos20']:.0f}%)")
        h_lines = [f"[{ts.strftime('%m-%d %H:%M')}] O:{r.Open:.2f} H:{r.High:.2f} L:{r.Low:.2f} C:{r.Close:.2f}"
                   for ts, r in hourly.tail(6).iterrows()]
        hourly_block += "\n최근 6개 1시간봉 (오래된 순, 마지막 봉은 진행 중일 수 있음):\n" + "\n".join(h_lines)
        align_line = _trend_alignment(t5, t1h)
    else:
        hourly_block = "1시간봉 데이터를 가져오지 못했습니다."
        align_line = ""

    lines = [f"[{ts.strftime('%H:%M')}{' 프리/애프터' if row.Session == 'EXT' else ''}] "
             f"O:{row.Open:.2f} H:{row.High:.2f} L:{row.Low:.2f} C:{row.Close:.2f} V:{int(row.Volume):,}"
              for ts, row in c.tail(20).iterrows()]
    candle_block = "\n".join(lines)

    zones = supply_data.get("zones", []) if supply_data else []
    if zones:
        nearest = zones[0]
        resistance_block = (
            f"가장 가까운 저항 구간: ${nearest['low']:.2f} ~ ${nearest['high']:.2f} "
            f"(현재가 대비 +{nearest['gap_pct']:.1f}%, 강도: {nearest['strength']})\n"
            f"전체 저항 구간 수: {len(zones)}개"
        )
    else:
        resistance_block = "감지된 저항 구간 없음 (또는 데이터 부족)"

    if events and events.get("items"):
        ev_lines = [f"[{it.get('date') or '날짜 미상'}] {EVENT_LABELS[it['category']][1]}: {it['title']}"
                    for it in events["items"][:5]]
        events_block = "[최근 이벤트 (뉴스·SEC 공시 키워드 자동 감지, 오탐 가능)]\n" + "\n".join(ev_lines)
    else:
        events_block = "[최근 이벤트] 합병·인수·파산 관련 뉴스/공시는 감지되지 않음"

    prompt = f"""티커: {ticker}
현재 세션: {session_label}
{open_label}: ${day_open:.2f} / 당일 고가(프리·애프터 포함): ${day_high:.2f} / 당일 저가(프리·애프터 포함): ${day_low:.2f}
{pre_line}
현재가(최근 5분봉 종가): ${last_close:.2f} ({open_label} 대비 {pct_open:+.2f}%)
VWAP(거래량가중평균가, {vwap_label} 기준): ${vwap:.2f}
누적 거래량(프리·애프터 포함): {int(total_vol):,}주
5분봉 RSI(14): {last_rsi_s}
최근 5개 5분봉 중 양봉 개수: {up_count}/5

[5분봉 단기 추세 (규칙 기반 판정)]
{trend5_line}

[1시간봉 단기 추세 (규칙 기반 판정, 최근 약 1개월)]
{hourly_block}
{align_line}

{events_block}

[악성매물대(저항 구간) 분석 결과]
{resistance_block}

[최근 5분봉 목록 (오래된 순)]
{candle_block}
"""
    if extra_question and extra_question.strip():
        prompt += f"\n[추가 질문]\n{extra_question.strip()}\n"
    return prompt


def analyze_price_action(prompt_text: str, api_key: str) -> str:
    """조립된 텍스트 프롬프트를 Google Gemini API에 전달해 해석 텍스트를 받아온다."""
    payload = {
        "system_instruction": {"parts": [{"text": CHART_ANALYSIS_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
        "generationConfig": {
            # gemini-2.5-flash는 내부 thinking 토큰을 maxOutputTokens에서 함께 소모하므로
            # thinkingBudget=0으로 끄고 출력 예산을 넉넉히 둔다.
            "maxOutputTokens": 3000,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{CHART_ANALYSIS_MODEL}:generateContent"
    )
    resp = requests.post(url, json=payload, timeout=60,
                         headers={"x-goog-api-key": api_key})
    if resp.status_code != 200:
        try:
            err_msg = resp.json().get("error", {}).get("message", resp.text)
        except Exception:
            err_msg = resp.text
        raise RuntimeError(f"API 오류 ({resp.status_code}): {err_msg}")

    data = resp.json()
    candidates = data.get("candidates", [])
    if not candidates:
        block_reason = data.get("promptFeedback", {}).get("blockReason", "")
        if block_reason:
            raise RuntimeError(f"모델이 응답을 거부했습니다 (사유: {block_reason})")
        raise RuntimeError("모델로부터 응답을 받지 못했습니다.")

    cand = candidates[0]
    parts = cand.get("content", {}).get("parts", [])
    texts = [p.get("text", "") for p in parts if "text" in p]
    result = "\n".join(texts).strip()

    finish_reason = cand.get("finishReason", "")
    if finish_reason == "MAX_TOKENS" and len(result) < 100:
        raise RuntimeError(
            "응답이 토큰 한도 내에서 완성되지 못했습니다. 다시 시도해보시거나, "
            "그래도 반복되면 maxOutputTokens 값을 더 늘려주세요."
        )
    return result


_TV_EXCHANGE_MAP = {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NYQ": "NYSE", "ASE": "AMEX", "PCX": "AMEX", "BTS": "CBOE"}


def tradingview_chart_url(ticker: str, exchange_code: str = "") -> str:
    """TradingView 차트 주소. 거래소 코드(야후 기준: NMS·NYQ·ASE 등)를 NASDAQ:/NYSE:/AMEX: 접두어로 바꾸고,
    클래스주(BRK-B)는 점 표기(BRK.B)로 바꾼다. 거래소를 모르면 접두어 없이 티커만 넘긴다(TradingView가 알아서 찾음).
    로그인한 본인 계정의 실시간 데이터·저장한 지표 템플릿이 그대로 적용된다."""
    from urllib.parse import quote
    sym = (ticker or "").strip().upper().replace("-", ".")
    prefix = _TV_EXCHANGE_MAP.get((exchange_code or "").upper())
    return "https://www.tradingview.com/chart/?symbol=" + quote(f"{prefix}:{sym}" if prefix else sym, safe="")


def render_chart_interpretation(ticker: str, hist_daily: pd.DataFrame, current_price: float):
    """AI 차트 해석 탭 — 5분봉 + 1시간봉 추세를 자동으로 받아 진입 여부·저항선 돌파 가능성을 분석."""
    ui_section_header(mono_icon_badge("camera", color="#9CA3AF"), "AI 차트 해석 (5분봉 + 1시간봉 추세)")

    # TradingView 열기 — 본인 계정(실시간 데이터·지표 템플릿)으로 새 탭에서 차트를 연다. API 키 없이도 사용 가능.
    _tv_url = tradingview_chart_url(ticker, (fetch_ticker_info(ticker) or {}).get("exchange", ""))
    st.link_button(f"TradingView에서 {ticker} 차트 열기", _tv_url, use_container_width=True)

    api_key = st.session_state.get("gemini_api_key", "")
    if not api_key:
        st.markdown(
            '''<div class="glass-card"><div class="status-row"><div class="status-item">
                <div class="status-dot dot-yellow"></div>
                <div class="status-text">AI 차트 해석을 사용하려면 사이드바 하단 "AI 차트 해석 설정"에서
                Google AI(Gemini) API 키를 먼저 입력해주세요. (aistudio.google.com/apikey 에서 무료 발급)</div>
            </div></div></div>''',
            unsafe_allow_html=True,
        )
        return

    with st.spinner("5분봉·1시간봉 데이터를 불러오는 중..."):
        candles = fetch_intraday_5min(ticker)
        hourly = fetch_hourly(ticker)

    if candles.empty or len(candles) < 3:
        st.markdown(
            '''<div class="glass-card"><div class="status-row"><div class="status-item">
                <div class="status-dot dot-blue"></div>
                <div class="status-text">프리·애프터마켓 포함 당일 5분봉 데이터를 가져올 수 없습니다.
                휴장 중이거나 아직 거래가 시작되지 않았거나, 데이터 제공이 제한된 종목일 수 있습니다.</div>
            </div></div></div>''',
            unsafe_allow_html=True,
        )
        return

    # 좌측 컬럼에서 이미 계산된 악성매물대와 동일 기준·파라미터로 저항 구간을 다시 산출
    supply_data = calc_supply_zones(
        hist_daily, current_price,
        n_bins=supply_n_bins, lookback_days=supply_lookback_days,
        heavy_mult=supply_heavy_mult, max_zones=supply_max_zones,
    )

    # 단기 추세 요약 카드 — AI 호출 없이 규칙 기반으로 즉시 표시
    _t5 = calc_short_term_trend(candles)
    _t1 = calc_short_term_trend(hourly)

    def _trend_dot(t: dict) -> str:
        lab = t.get("label", "")
        return "dot-up" if "상승" in lab else ("dot-down" if "하락" in lab else "dot-yellow")

    _rows = ""
    for _nm, _tt in (("5분봉", _t5), ("1시간봉", _t1)):
        _rows += ('<div class="status-row"><div class="status-item">'
                  f'<div class="status-dot {_trend_dot(_tt)}"></div>'
                  f'<div class="status-text">{_html_lib.escape(_trend_line(_nm, _tt))}</div>'
                  '</div></div>')
    _al = _trend_alignment(_t5, _t1)
    if _al:
        _rows += ('<div class="status-row"><div class="status-item">'
                  '<div class="status-dot dot-blue"></div>'
                  f'<div class="status-text">{_html_lib.escape(_al)}</div>'
                  '</div></div>')
    st.markdown(f'<div class="glass-card">{_rows}</div>', unsafe_allow_html=True)

    extra_question = st.text_input(
        "추가로 궁금한 점이 있다면 적어주세요 (선택)",
        key="chart_ai_question",
        placeholder="예: 손절선은 어디로 잡는 게 좋을까?",
    )

    last_ts = candles.index[-1]
    run_clicked = st.button("지금 진입 여부 분석하기", use_container_width=True, key="chart_analysis_run_btn")

    # 결과는 티커 기준으로 보관한다 — 새 5분봉이 생기거나 질문 입력칸을 건드려도 지워지지 않는다.
    if run_clicked:
        with st.spinner("Gemini가 당일 흐름과 저항 구간을 분석하는 중..."):
            try:
                prompt_text = build_chart_analysis_prompt(ticker, candles, supply_data, extra_question, hourly,
                                                          detect_corporate_events(ticker))
                result_text = analyze_price_action(prompt_text, api_key)
                st.session_state["chart_analysis_result"] = result_text
                st.session_state["chart_analysis_error"] = None
            except Exception as e:
                _log_err("chart_analysis", e)
                st.session_state["chart_analysis_result"] = None
                st.session_state["chart_analysis_error"] = _safe_error_text(e)
        st.session_state["chart_analysis_meta"] = {
            "ticker": ticker, "ts": datetime.now().timestamp(),
            "candle": last_ts, "question": (extra_question or "").strip(),
        }

    meta = st.session_state.get("chart_analysis_meta") or {}
    same_ticker = meta.get("ticker") == ticker
    error_msg = st.session_state.get("chart_analysis_error")
    result_txt = st.session_state.get("chart_analysis_result")

    if same_ticker and error_msg:
        st.markdown(
            f'''<div class="glass-card"><div class="status-row"><div class="status-item">
                <div class="status-dot dot-down"></div>
                <div class="status-text">분석 중 오류가 발생했습니다: {error_msg}</div>
            </div></div></div>''',
            unsafe_allow_html=True,
        )
    elif same_ticker and result_txt:
        # 결과 전체를 하나의 st.markdown 안에서 흰 박스 + 검정 글씨로 표시
        # (st.markdown을 나눠 호출하면 div가 분리되어 빈 박스가 생기므로 한 번에 출력)
        _ai_html = ('<div class="ai-result">\n\n'
                    + _safe_html(result_txt)
                    + "\n\n</div>")
        st.markdown(_ai_html, unsafe_allow_html=True)

        age_min = int((datetime.now().timestamp() - meta.get("ts", 0)) // 60)
        age_txt = "방금 전" if age_min < 1 else f"{age_min}분 전"
        try:
            base_ts = meta["candle"]
            new_n = int((candles.index > base_ts).sum())
            base_txt = pd.Timestamp(base_ts).strftime("%H:%M")
        except Exception:
            new_n, base_txt = 0, "?"
        note = f"{age_txt} 분석 (기준 5분봉 {base_txt})"
        if new_n > 0:
            note += f" · 이후 새 5분봉 {new_n}개 — 최신 기준으로 보려면 다시 분석하세요"
        if meta.get("question", "") != (extra_question or "").strip():
            note += " · 질문이 바뀌었습니다. 버튼을 누르면 새 질문으로 분석합니다"
        st.caption(note)
    else:
        st.caption("버튼을 누르면 최신 5분봉(프리·애프터마켓 포함)과 1시간봉 추세를 기준으로 분석합니다.")
        # ════════════════════════════════════════════════════════════════
# Part 7-1 / CSS 템플릿 (CSS_TEMPLATE)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# CSS — 다크/라이트 모드 동적 주입
# ════════════════════════════════════════════════════════════════
CSS_TEMPLATE = r"""<style>
    /* ── 폰트 임포트 ──────────────────────────────────────────────── *
     * 디스플레이 & 본문: Inter (모던/미니멀)                         *
     * 데이터: Inter tabular-nums (가격/티커/지표 — 자릿수 정렬되는 단말기 느낌) */
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');

    :root {
        --font-display: 'Inter', 'Manrope', 'Apple SD Gothic Neo', 'Malgun Gothic', 'Segoe UI', sans-serif;
        --font-body:    'Inter', 'Manrope', 'Apple SD Gothic Neo', 'Malgun Gothic', system-ui, sans-serif;
        --font-mono:    'Inter', 'Consolas', monospace;

        /* ── 섹션별 시그니처 컬러 (순수 색상) ─────────────────────── */
        /* ── 통일 액센트 컬러 (Blobs 목업 참고 — 빨강 단일 강조색) ── */
        --c-accent:     #FF3B30;
        --c-accent-ink: #FFFFFF;   /* 액센트 배경 위 텍스트 (고대비) */
        --c-accent-a15: rgba(255,59,48,0.15);
        --c-accent-a25: rgba(255,59,48,0.25);
        --c-accent-a45: rgba(255,59,48,0.45);
        --c-accent-hov: #FF3B30;

        /* ── 알파 변형 (border-left, 배경, 아이콘 등) ──────────────── */
        /* ── #디자인개선(위젯 스타일 전면 교체): iOS/Apple Watch 잠금화면
           위젯 참고 이미지 톤앤매너 — 벨벳처럼 진한 순검정 카드, 글래스/블러
           없이 완전 불투명, 매우 큰 라운드 코너, 카드 안의 데이터는 채도
           높은 플랫(단색) 네온 블록으로 강조. 아래는 그 시스템의 공통 토큰. */
        --radius-card:   16px;
        --radius-card-sm:12px;
        --radius-pill:   999px;
        --card-solid:    #101010;
        --card-solid-2:  #141414;
        --card-line:     rgba(255,255,255,0.08);
        /* ── 카드 전용 고정 텍스트 컬러 (라이트/다크 토글과 무관) ──────
           #버그수정: metric-card/glass-card/news-card/social-card 등은
           --card-solid(#101010)로 배경이 항상 순검정 고정인데, 기존엔
           그 안의 텍스트(${text_primary} 등)만 라이트 모드 값(짙은 남색)으로
           바뀌어 "어두운 배경 + 어두운 글씨"가 되는 저대비 버그가 있었음.
           → 카드 배경이 절대 안 바뀌므로 카드 안 텍스트도 항상 이 고정
           밝은 색을 쓰도록 분리. (라이트 모드 전용 보정은 LIGHT_MODE_OVERRIDE_CSS
           쪽에서 페이지 배경 위 텍스트에만 계속 적용됨) */
        --card-ink-primary:   #FFFFFF;
        --card-ink-secondary: #D1D5DB;
        --card-ink-label:     #9CA3AF;
        --card-ink-muted:     #9CA3AF;
        --card-ink-dimmed:    #9CA3AF;
        --card-ink-status:    #9CA3AF;
    }

    /* ── 전역 배경 & 폰트 ─────────────────────────────────────────── */
    html, body, [data-testid="stAppViewContainer"] {
        background-image: ${mesh_bg_layers}$mesh_bg_comma ${bg_main} !important;
        background-size: ${mesh_bg_size} !important;
        background-attachment: fixed !important;
        animation: ${mesh_bg_anim};
        font-family: var(--font-body);
    }
    ${mesh_keyframes_css}
    ${particle_overlay_css}
    h1, h2, h3, .app-header h1, .section-title, .glass-card-title,
    .scan-title, .alert-title { font-family: var(--font-display); }
    .metric-value, .metric-delta, .sector-pct, .sector-sub, .sector-ticker,
    [data-testid="stDataFrame"] * {
        font-family: var(--font-mono) !important;
        font-variant-numeric: tabular-nums;
    }
    [data-testid="stAppViewContainer"] > .main { background: transparent !important; }
    .block-container { padding: 1.2rem 1.5rem 2rem 1.5rem !important; max-width: 900px; }

    /* ── 사이드바 ──────────────────────────────────────────────────── */
    [data-testid="stSidebar"] {
        background: ${bg_sidebar} !important;
        border-right: 1px solid rgba(255,255,255, 0.2);
    }
    [data-testid="stSidebar"] .stTextInput input {
        background: ${sidebar_input_bg} !important;
        border: 1px solid ${sidebar_input_bdr} !important;
        border-radius: 10px !important;
        color: ${sidebar_input_clr} !important;
        font-family: var(--font-mono) !important;
        font-size: 1rem !important;
        letter-spacing: 0.5px !important;
        padding: 0.6rem 0.8rem !important;
    }

    /* ── 헤더 배너 ─────────────────────────────────────────────────── */
    /* #디자인개선 시그니처 요소: 앱 전체에서 유일하게 쓰이는 브랜드 강조색
       (--c-accent, 빨강)을 헤더 상단 얇은 바로 다시 보여줘 "이 앱의 색"이라는
       인상을 첫 화면에서부터 각인시킴. 나머지 장식은 절제. */
    .app-header {
        position: relative;
        background: var(--card-solid);
        border: none;
        border-radius: var(--radius-card);
        padding: 1.4rem 1.8rem;
        margin-bottom: 1.4rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
        overflow: hidden;
    }
    .app-header::before {
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0;
        height: 4px;
        background: #FF3B30;
    }
    .app-header h1 {
        margin: 0 0 0.2rem 0;
        font-size: 1.3rem;
        font-weight: 800;
        color: #ffffff;
        letter-spacing: 0;
    }
    .app-header p {
        margin: 0;
        color: var(--card-ink-muted);
        font-size: 0.72rem;
        font-family: var(--font-mono);
        letter-spacing: 0.3px;
    }

    /* ── 글래스 카드 공통 ──────────────────────────────────────────── */
    /* #디자인개선(리퀴드 글래스): iOS 26 스타일 참고 이미지처럼 카드 상단에
       얇은 하이라이트 실선(빛이 유리 위쪽 모서리에 맺히는 느낌)을 추가하고,
       그림자를 outer(띄움) + inset(안쪽 미세 광택) 레이어로 나눠 단순한
       blur보다 훨씬 입체적인 "볼록한 유리판" 인상을 준다. */
    .glass-card {
        position: relative;
        background: var(--card-solid);
        border: 1px solid var(--card-line);
        border-radius: var(--radius-card);
        padding: 1.15rem 1.25rem;
        margin-bottom: 1rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
        transition: border-color 0.2s ease, box-shadow 0.2s ease, transform 0.2s ease;
        overflow: hidden;
    }
    .glass-card:hover {
        border-color: rgba(255,255,255,0.16);
        transform: translateY(-1px);
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .glass-card-title {
        font-size: 0.72rem;
        font-weight: 700;
        letter-spacing: 1.2px;
        text-transform: uppercase;
        color: var(--card-ink-muted);
        margin-bottom: 0.6rem;
    }

    /* ── 메트릭 카드 ──────────────────────────────────────────────── */
    /* #디자인개선: 기존엔 카드마다 좌측 3px 컬러 바 하나로만 구분됐고,
       배경/그림자는 모든 카드가 완전히 동일해 평면적으로 보였음.
       → 카테고리 색을 아주 옅은 배경 그라디언트로도 은은하게 스며들게 하고,
       호버 시 그림자+테두리가 함께 반응하도록 해 입체감과 고급스러움을 더함. */
    .metric-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0.75rem; margin-bottom: 1rem; }
    .metric-card {
        position: relative;
        background: var(--card-solid);
        border: 1px solid var(--card-line);
        border-radius: var(--radius-card-sm);
        padding: 1rem 1.1rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
        transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
        overflow: hidden;
    }
    .metric-card:hover {
        transform: translateY(-3px);
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .metric-card { border-left: 4px solid transparent; }
    .mc-amber  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-violet  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-rose  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-cyan  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-indigo  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-teal  { border-left-color: rgba(255,255,255,0.08) !important; }
    .mc-amber:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .mc-violet:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .mc-rose:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .mc-cyan:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .mc-indigo:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .mc-teal:hover  { border-color: rgba(255,255,255,0.16) !important; }
    .metric-label { font-size: 0.7rem; color: var(--card-ink-label); font-weight: 600; letter-spacing: 0.8px; text-transform: uppercase; margin-bottom: 0.35rem; }
    .metric-value { font-size: 1.6rem; font-weight: 800; color: var(--card-ink-primary); line-height: 1; font-family: var(--font-mono); }
    .metric-delta { font-size: 0.78rem; font-weight: 700; margin-top: 0.3rem; }
    .delta-up   { color: #FF3B30; }
    .delta-down { color: #2E7CF6; }
    .delta-neu  { color: #9CA3AF; }

    /* ── 상단 st.metric 스코어보드 글씨 크기 축소 ─────────────────────── */
    [data-testid="stMetric"] { gap: 0.15rem; }
    [data-testid="stMetricLabel"] { font-size: 0.72rem !important; }
    [data-testid="stMetricValue"] { font-size: 1.3rem !important; line-height: 1.15 !important; }
    [data-testid="stMetricDelta"] { font-size: 0.72rem !important; }
    [data-testid="stMetricValue"] > div {
        overflow: visible !important;
        white-space: nowrap !important;
        text-overflow: clip !important;
    }

    /* ── 신호 알림 배너 ────────────────────────────────────────────── */
    /* #디자인개선(컬러 그라디언트 카드): 참고 이미지(운동 앱 알림 카드 —
       원색 그라디언트 배경 + 좌측 라운드 사각 아이콘 배지 + 흰색 굵은 제목
       + 옅은 흰색 부제 + 투명 흰 필 태그) 톤앤매너를 3종 배너에 그대로
       이식. 배경 자체가 항상 채도 높은 색이라 라이트/다크 모드와 무관하게
       흰색 텍스트가 always-on-brand 대비를 보장한다. */
    .alert-banner {
        position: relative;
        background: #2E7CF6;
        border: none;
        border-radius: var(--radius-card);
        padding: 1.05rem 1.25rem;
        margin-bottom: 1rem;
        display: flex;
        align-items: flex-start;
        gap: 0.85rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
        overflow: hidden;
    }
    .alert-icon {
        width: 40px; height: 40px; border-radius: 14px;
        background: rgba(0,0,0,0.18);
        border: none;
        display: flex; align-items: center; justify-content: center;
        font-size: 1.15rem; line-height: 1;
        flex-shrink: 0;
    }
    .alert-title {
        font-size: 0.95rem; font-weight: 800; letter-spacing: 0;
        text-transform: none; color: #FFFFFF !important;
        font-family: var(--font-display);
        margin-bottom: 0.35rem;
    }
    .alert-signals { display: flex; flex-wrap: wrap; gap: 0.4rem; }
    .signal-chip {
        background: rgba(0,0,0,0.22);
        border: none;
        border-radius: var(--radius-pill);
        padding: 0.22rem 0.75rem;
        font-size: 0.75rem;
        font-weight: 800;
        color: #FFFFFF !important;
    }
    .china-banner {
        background: #2E7CF6;
        border: none;
        border-radius: var(--radius-card);
        padding: 0.9rem 1.2rem;
        margin-bottom: 1rem;
        display: flex;
        align-items: center;
        gap: 0.8rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .china-banner-icon {
        width: 38px; height: 38px; border-radius: 12px;
        background: rgba(0,0,0,0.18);
        border: none;
        display: flex; align-items: center; justify-content: center;
        font-size: 1.05rem; line-height: 1;
        flex-shrink: 0;
    }
    .china-banner-text { font-size: 0.87rem; font-weight: 800; color: #FFFFFF !important; letter-spacing: 0.1px; font-family: var(--font-display); }
    .china-banner-sub { font-size: 0.73rem; font-weight: 600; color: #FFFFFF !important; opacity: 0.8; margin-top: 0.15rem; }
    .split-banner {
        background: #FF3B30 !important;
        border: none;
        border-radius: var(--radius-card);
        padding: 0.95rem 1.2rem;
        margin-bottom: 0.8rem;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .split-banner-title { font-size: 0.9rem; font-weight: 800; letter-spacing: 0; color: #000000 !important; margin-bottom: 0.35rem; font-family: var(--font-display); }
    .split-banner-body  { font-size: 0.8rem; color: #000000 !important; opacity: 0.85; line-height: 1.55; }
    .split-banner-body strong { color: #000000 !important; opacity: 1; }
    .split-banner .news-link { color: #000000 !important; text-decoration: underline; font-weight: 700; }
    .split-banner .news-link:hover { opacity: 0.7; }

    /* ── 섹션 헤더 ─────────────────────────────────────────────────── */
    .section-header {
        display: flex;
        align-items: center;
        gap: 0.5rem;
        margin: 1.3rem 0 0.7rem 0;
    }
    .section-icon {
        position: relative;
        width: 32px; height: 32px;
        background: rgba(255,255,255,0.08);
        border: none;
        border-radius: 11px;
        display: flex; align-items: center; justify-content: center;
        font-size: 0.9rem;
        flex-shrink: 0;
        overflow: hidden;
    }
    /* 섹션별 시그니처 컬러 — 의미별로 구분 (플랫 단색 배경) */
    .icon-amber  { background: #1A1A1A !important; }
    .icon-teal  { background: #1A1A1A !important; }
    .icon-indigo  { background: #1A1A1A !important; }
    .icon-violet  { background: #1A1A1A !important; }
    .icon-cyan  { background: #1A1A1A !important; }
    .icon-rose  { background: #1A1A1A !important; }
    /* ── 아이콘 배지 (mono_icon_badge 출력용) — 플랫 단색 원형, 글로시 효과 제거 ── */
    .liquid-icon {
        position: relative;
        border-radius: 50%;
        display: flex;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
        overflow: hidden;
        border: none;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .liquid-icon svg { position: relative; z-index: 1; }
    /* 테두리형(outline) 배지 — 플랫 카드 위에 라인 아이콘 */
    .liquid-icon-outline {
        background: rgba(255,255,255,0.06);
        border: 1.5px solid rgba(255,255,255,0.14);
        box-shadow: none;
    }


    .title-amber  { color: #FFFFFF !important; }
    .title-teal  { color: #FFFFFF !important; }
    .title-indigo  { color: #FFFFFF !important; }
    .title-violet  { color: #FFFFFF !important; }
    .title-cyan  { color: #FFFFFF !important; }
    .title-rose  { color: #FFFFFF !important; }
    .section-title { font-size: 0.98rem; font-weight: 800; letter-spacing: 0.1px; color: ${text_sec}; }

    /* ── 감성 배지 (플랫 단색 필) ─────────────────────────────────── */
    .sentiment-badge {
        display: inline-flex; align-items: center; gap: 0.3rem;
        padding: 0.18rem 0.6rem;
        border-radius: var(--radius-pill);
        font-size: 0.68rem;
        font-weight: 800;
    }
    .sent-pos { background: #FF3B30;  color: #000000;  border: none; }
    .sent-neg { background: #2E7CF6;    color: #000000;                  border: none; }
    .sent-neu { background: #9CA3AF; color: #000000; border: none; }
    .impact-badge {
        background: #9CA3AF; color: #000000;
        border: none;
        padding: 0.18rem 0.6rem; border-radius: var(--radius-pill);
        font-size: 0.68rem; font-weight: 800;
    }
    .status-row { display: flex; flex-direction: column; gap: 0.55rem; }
    .status-item {
        display: flex;
        align-items: center;
        gap: 0.7rem;
        background: var(--card-solid-2);
        border: 1px solid var(--card-line);
        border-radius: 14px;
        padding: 0.65rem 0.9rem;
    }
    .status-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }
    .dot-up  { background: #FF3B30;  box-shadow: 0 0 6px rgba(255,59,48,0.6); }
    .dot-yellow { background: #9CA3AF; box-shadow: 0 0 6px rgba(156,163,175,0.6); }
    .dot-down    { background: #2E7CF6;    box-shadow: 0 0 6px rgba(46,124,246,0.6); }
    .dot-blue   { background: #9CA3AF;   box-shadow: 0 0 6px rgba(255,255,255,0.5); }
    .status-text { font-size: 0.82rem; color: var(--card-ink-status); flex: 1; line-height: 1.4; }
    .status-text strong { color: var(--card-ink-primary); }

    /* ── 뉴스 카드 ─────────────────────────────────────────────────── */
    .news-card {
        background: var(--card-solid);
        border: 1px solid var(--card-line);
        border-radius: var(--radius-card-sm);
        padding: 1rem 1.1rem;
        margin-bottom: 0.8rem;
        transition: border-color 0.2s;
    }
    .news-card:hover { border-color: rgba(255,255,255,0.18); }
    .pos-card { border-left: 4px solid #FF3B30; }
    .neg-card { border-left: 4px solid #2E7CF6;   }
    .neu-card { border-left: 4px solid #9CA3AF; }
    .news-meta { font-size: 0.7rem; color: var(--card-ink-muted); margin-bottom: 0.4rem; display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; }
    .news-title { font-size: 0.9rem; font-weight: 600; color: var(--card-ink-primary); line-height: 1.45; margin-bottom: 0.35rem; }
    .news-orig  { font-size: 0.72rem; color: var(--card-ink-dimmed); margin-bottom: 0.5rem; font-style: italic; }
    .news-link  { font-size: 0.78rem; color: #9CA3AF; text-decoration: none; font-weight: 700; }
    .news-link:hover { opacity: 0.75; }

    /* ── 소셜 미디어 카드 ─────────────────────────────────────────── */
    .social-card {
        background: var(--card-solid);
        border: 1px solid var(--card-line);
        border-radius: var(--radius-card-sm);
        padding: 0.95rem 1.1rem;
        margin-bottom: 0.7rem;
        transition: border-color 0.2s;
    }
    .social-card:hover { border-color: rgba(255,255,255,0.4); }
    .social-bull { border-left: 4px solid #FF3B30; }
    .social-bear { border-left: 4px solid #2E7CF6;   }
    .social-meta {
        display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap;
        font-size: 0.7rem; color: var(--card-ink-muted); margin-bottom: 0.4rem;
    }
    .social-body { font-size: 0.88rem; color: var(--card-ink-secondary); line-height: 1.5; margin-bottom: 0.4rem; }
    .social-stats { display: flex; gap: 0.9rem; font-size: 0.72rem; color: var(--card-ink-dimmed); }
    .social-selftext {
        font-size: 0.82rem; color: var(--card-ink-dimmed);
        line-height: 1.55; margin: 0.3rem 0 0.4rem 0;
        border-left: 2px solid ${social_selftext_bdr};
        padding-left: 0.7rem;
    }
    .bull-badge {
        background: #FF3B30; color: #000000;
        border: none;
        padding: 0.14rem 0.55rem; border-radius: var(--radius-pill); font-size: 0.68rem; font-weight: 800;
    }
    .bear-badge {
        background: #2E7CF6; color: #000000;
        border: none;
        padding: 0.14rem 0.55rem; border-radius: var(--radius-pill); font-size: 0.68rem; font-weight: 800;
    }
    .platform-badge {
        background: #9CA3AF; color: #000000;
        border: none;
        padding: 0.14rem 0.55rem; border-radius: var(--radius-pill); font-size: 0.68rem; font-weight: 800;
    }
    .reddit-badge {
        background: #2E7CF6; color: #000000;
        border: none;
        padding: 0.14rem 0.55rem; border-radius: var(--radius-pill); font-size: 0.68rem; font-weight: 800;
    }
    .sentiment-bar-wrap {
        background: var(--card-solid-2); border-radius: 18px;
        padding: 0.85rem 1rem; margin-bottom: 0.8rem;
        border: 1px solid var(--card-line);
    }
    .sentiment-bar-track {
        background: rgba(255,255,255,0.08); border-radius: var(--radius-pill);
        height: 10px; overflow: hidden; margin: 0.4rem 0;
    }
    .sentiment-bar-fill {
        height: 100%; border-radius: var(--radius-pill);
        background: #FF3B30;
        transition: width 0.6s ease;
    }

    /* ── 스캔 결과 테이블 ──────────────────────────────────────────── */
    .scan-header {
        background: var(--card-solid);
        border: 1px solid var(--card-line);
        border-left: 4px solid #9CA3AF;
        border-radius: var(--radius-card-sm);
        padding: 1rem 1.2rem;
        margin-bottom: 0.8rem;
        display: flex; align-items: center; justify-content: space-between;
    }
    .scan-title { font-size: 0.95rem; font-weight: 700; color: #9CA3AF; }

    /* ── 메모 영역 ─────────────────────────────────────────────────── */
    .stTextArea textarea {
        background: ${textarea_bg} !important;
        border: 1px solid rgba(255,255,255,0.3) !important;
        border-radius: 12px !important;
        color: ${text_primary} !important;
        font-size: 0.88rem !important;
        resize: vertical;
    }
    .stTextArea textarea:focus {
        border-color: rgba(255,255,255,0.6) !important;
        box-shadow: 0 0 0 2px rgba(255,255,255,0.15) !important;
    }

    /* ── 버튼 (리퀴드 글래스 필 형태 CTA) ─────────────────────────────── *
     * 참고 이미지의 유리 토글/버튼처럼 상단에 옅은 하이라이트 그라디언트를
     * 겹쳐 "볼록한 알약" 느낌을 내고, 안쪽 위/아래 inset으로 두께감 추가. */
    .stButton button {
        background: #FF3B30 !important;
        border: none !important;
        border-radius: var(--radius-pill) !important;
        color: #000000 !important;
        font-weight: 800 !important;
        font-size: 0.88rem !important;
        transition: all 0.2s !important;
        min-height: 2.5rem !important;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .stButton button:hover {
        filter: brightness(1.08);
        transform: translateY(-1px) !important;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }

    /* ── 탭 (Blobs 목업 스타일: 필터 칩) ──────────────────────────────── */
    .stTabs [data-baseweb="tab-list"] {
        background: var(--card-solid-2) !important;
        border-radius: var(--radius-pill) !important;
        padding: 0.3rem !important;
        gap: 0.3rem !important;
        border: 1px solid var(--card-line) !important;
    }
    .stTabs [data-baseweb="tab"] {
        border-radius: var(--radius-pill) !important;
        font-weight: 600 !important;
        font-size: 0.88rem !important;
        color: var(--card-ink-muted) !important;
        padding: 0.55rem 1.1rem !important;
    }
    .stTabs [aria-selected="true"] {
        background: #FF3B30 !important;
        color: #000000 !important;
        border: none !important;
        font-weight: 800 !important;
    }

    /* ── 세그먼트 컨트롤 (뉴스/소셜/기술분석 전환 — 항상 연한 분홍, 선택 시 진한 분홍) ── */
    [data-testid="stSegmentedControl"] {
        background: ${tab_bg} !important;
        border-radius: 999px !important;
        padding: 0.3rem !important;
        gap: 0.3rem !important;
        border: 1px solid ${tab_bdr} !important;
    }
    /* 미선택 세그먼트 버튼 (실제 Streamlit DOM: stBaseButton-segmented_control) */
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"] {
        border-radius: 999px !important;
        font-weight: 600 !important;
        font-size: 0.88rem !important;
        color: #6EA8FF !important;
        background: rgba(46,124,246,0.16) !important;
        background-color: rgba(46,124,246,0.16) !important;
        border: 1px solid rgba(46,124,246,0.32) !important;
        opacity: 1 !important;
    }
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"] *,
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"] p,
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"] [data-testid="stMarkdownContainer"],
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"] [data-testid="stMarkdownContainer"] * {
        color: #6EA8FF !important;
        fill: #6EA8FF !important;
        opacity: 1 !important;
    }
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"]:hover {
        background: rgba(46,124,246,0.32) !important;
        background-color: rgba(46,124,246,0.32) !important;
        border: 1px solid #2E7CF6 !important;
    }
    /* 선택된 세그먼트 버튼 (실제 Streamlit DOM: stBaseButton-segmented_controlActive) */
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"] {
        border-radius: 999px !important;
        font-weight: 700 !important;
        font-size: 0.88rem !important;
        background: #2E7CF6 !important;
        background-color: #2E7CF6 !important;
        color: #000000 !important;
        border: 1px solid #2E7CF6 !important;
    }
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"] *,
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"] p,
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"] [data-testid="stMarkdownContainer"],
    [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"] [data-testid="stMarkdownContainer"] * {
        color: #000000 !important;
        fill: #000000 !important;
    }
    /* 구버전 Streamlit 호환용 폴백 선택자 (label/button/aria-checked 기반) */
    [data-testid="stSegmentedControl"] label,
    [data-testid="stSegmentedControl"] button,
    [data-testid="stSegmentedControl"] div[role="radiogroup"] label,
    [data-testid="stSegmentedControl"] div[data-baseweb="button-group"] > * {
        border-radius: 999px !important;
        font-weight: 600 !important;
        font-size: 0.88rem !important;
        color: #6EA8FF !important;
        background: rgba(46,124,246,0.16) !important;
        background-color: rgba(46,124,246,0.16) !important;
        border: 1px solid rgba(46,124,246,0.32) !important;
        opacity: 1 !important;
    }
    [data-testid="stSegmentedControl"] label *,
    [data-testid="stSegmentedControl"] button *,
    [data-testid="stSegmentedControl"] label p,
    [data-testid="stSegmentedControl"] button p,
    [data-testid="stSegmentedControl"] [data-testid="stMarkdownContainer"],
    [data-testid="stSegmentedControl"] [data-testid="stMarkdownContainer"] * {
        color: #6EA8FF !important;
        fill: #6EA8FF !important;
        opacity: 1 !important;
    }
    [data-testid="stSegmentedControl"] [aria-checked="true"],
    [data-testid="stSegmentedControl"] [aria-selected="true"] {
        background: #2E7CF6 !important;
        background-color: #2E7CF6 !important;
        color: #000000 !important;
        border: 1px solid #2E7CF6 !important;
        font-weight: 700 !important;
    }
    [data-testid="stSegmentedControl"] [aria-checked="true"] *,
    [data-testid="stSegmentedControl"] [aria-selected="true"] *,
    [data-testid="stSegmentedControl"] [aria-checked="true"] p,
    [data-testid="stSegmentedControl"] [aria-selected="true"] p {
        color: #000000 !important;
        fill: #000000 !important;
    }

    /* ── 즐겨찾기 리스트: 티커 칩 (은은한 카드, 좌측 정렬) ───────────── */
    [class*="st-key-fav_ticker_"] button {
        background: var(--card-solid-2) !important;
        border: 1px solid var(--card-line) !important;
        color: var(--card-ink-primary) !important;
        font-weight: 700 !important;
        font-size: 0.85rem !important;
        border-radius: 16px !important;
        box-shadow: none !important;
        justify-content: flex-start !important;
        padding-left: 0.9rem !important;
        min-height: 2.3rem !important;
        transition: all 0.15s !important;
    }
    [class*="st-key-fav_ticker_"] button:hover {
        border-color: #FF3B30 !important;
        color: #FF3B30 !important;
        background: var(--card-solid-2) !important;
        transform: none !important;
        box-shadow: none !important;
    }

    /* ── 즐겨찾기 액션 아이콘(▲▼✕): 고스트 스타일로 시각적 무게 축소 ── */
    [class*="st-key-fav_action_"] button {
        background: transparent !important;
        border: 1px solid var(--card-line) !important;
        color: var(--card-ink-muted) !important;
        font-weight: 600 !important;
        border-radius: 12px !important;
        min-height: 2.3rem !important;
        box-shadow: none !important;
        padding: 0 !important;
    }
    [class*="st-key-fav_action_"] button:hover:not(:disabled) {
        border-color: #FF3B30 !important;
        color: #FF3B30 !important;
        background: var(--card-solid-2) !important;
        transform: none !important;
        box-shadow: none !important;
    }
    [class*="st-key-fav_action_"] button:disabled {
        opacity: 0.3 !important;
    }

    /* ── 폼 제출 버튼 (사이드바 '실시간 정밀 검증 시작' 등, .stButton과 별도 클래스) ── */
    .stFormSubmitButton button,
    [data-testid="stFormSubmitButton"] button {
        background: #FF3B30 !important;
        border: none !important;
        border-radius: var(--radius-pill) !important;
        color: #000000 !important;
        font-weight: 800 !important;
        font-size: 0.88rem !important;
        transition: all 0.2s !important;
        min-height: 2.5rem !important;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }
    .stFormSubmitButton button *,
    [data-testid="stFormSubmitButton"] button * {
        color: #000000 !important;
    }
    .stFormSubmitButton button:hover,
    [data-testid="stFormSubmitButton"] button:hover {
        filter: brightness(1.08);
        transform: translateY(-1px) !important;
        box-shadow: 0 1px 2px rgba(0,0,0,0.25);
    }

    /* ── 섹터 히트맵 ───────────────────────────────────────────────── */
    .sector-grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
        gap: 0.6rem;
        margin-bottom: 1rem;
    }
    .sector-cell {
        border-radius: var(--radius-card-sm);
        padding: 0.85rem 0.9rem;
        text-align: center;
        border: 1px solid rgba(255,255,255,0.08);
        transition: transform 0.15s;
        cursor: default;
    }
    .sector-cell:hover { transform: translateY(-2px); }
    .sector-name { font-size: 0.68rem; font-weight: 700; letter-spacing: 0.6px; text-transform: uppercase; color: ${sector_name_clr}; margin-bottom: 0.3rem; }
    .sector-ticker { font-size: 0.62rem; color: ${sector_ticker_clr}; margin-bottom: 0.4rem; }
    .sector-pct { font-size: 1.25rem; font-weight: 800; line-height: 1; }
    .sector-sub { font-size: 0.68rem; margin-top: 0.25rem; opacity: 1; }
    .sector-legend { display: flex; gap: 1.2rem; align-items: center; flex-wrap: wrap; margin-bottom: 0.9rem; }
    .legend-item { display: flex; align-items: center; gap: 0.35rem; font-size: 0.72rem; color: ${text_muted}; }
    .legend-dot { width: 10px; height: 10px; border-radius: 3px; }

    /* ── 구분선 ────────────────────────────────────────────────────── */
    hr { border-color: ${hr_color} !important; margin: 1rem 0 !important; }

    /* ── 모바일 ────────────────────────────────────────────────────── */
    @media (max-width: 640px) {
        .block-container { padding: 0.8rem 0.9rem 2rem !important; }
        .app-header { padding: 1rem 1.1rem; border-radius: 14px; }
        .app-header h1 { font-size: 1rem; }
        .app-header p { font-size: 0.68rem; }
        .metric-value { font-size: 1.25rem; }
        [data-testid="stMetricValue"] { font-size: 1.05rem !important; }
        [data-testid="stMetricLabel"] { font-size: 0.65rem !important; }
        [data-testid="stMetricDelta"] { font-size: 0.65rem !important; }
        .stButton button { min-height: 2.8rem !important; font-size: 0.95rem !important; }

        /* #개선 모바일 터치 편의성 — 지표 카드/메트릭 그리드는 2열 고정으로
           촘촘하게(한눈에), 대신 탭 가능한 버튼류는 손가락 오차를 감안해
           키우고 간격을 넓힘. "많이 보여주기"와 "누르기 쉽게"를 요소 종류별로
           다르게 적용 (정보 카드=밀도↑, 조작 버튼=터치영역↑). */
        .metric-grid { grid-template-columns: 1fr 1fr; gap: 0.55rem; }
        .metric-card { padding: 0.7rem 0.8rem !important; }
        .metric-label { font-size: 0.62rem; }
        .metric-value { font-size: 1.15rem; }
        .metric-delta { font-size: 0.68rem; }

        /* 세그먼트 컨트롤(뷰 전환) 탭 영역 확대 — 엄지 터치 기준 최소 44px */
        [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_control"],
        [data-testid="stSegmentedControl"] [data-testid="stBaseButton-segmented_controlActive"],
        [data-testid="stSegmentedControl"] label,
        [data-testid="stSegmentedControl"] button,
        [data-testid="stSegmentedControl"] div[role="radiogroup"] label,
        [data-testid="stSegmentedControl"] div[data-baseweb="button-group"] > * {
            min-height: 2.75rem !important;
            font-size: 0.92rem !important;
            padding: 0.55rem 0.4rem !important;
        }

        /* 사이드바 슬라이더/체크박스 등 조작 요소 터치 영역 확대 */
        [data-testid="stSidebar"] [data-baseweb="slider"] { padding: 0.4rem 0 !important; }
        [data-testid="stCheckbox"] label, [data-testid="stRadio"] label { min-height: 2.4rem; display: flex; align-items: center; }
    }

    /* ── 라이트 모드: 저대비 텍스트 색상 전면 보정 ──────────────────── *
     * (버그 수정: 기존 코드는 이 블록이 바깥 f-string 안에 중첩된      *
     * "일반 문자열"인데도 중괄호를 { } 로 이중 이스케이프해서       *
     * 실제로는 깨진 CSS( { ... } )가 출력되어 라이트 모드 보정이    *
     * 하나도 적용되지 않고 있었음. 홑 중괄호로 수정 + 저대비 색상     *
     * 전반(회색 노트, 파스텔 강조색 등)에 대한 보정을 추가함.         */
    $light_mode_overrides
</style>
"""
# ════════════════════════════════════════════════════════════════
# Part 7-2 / MINIMAL_CSS · inject_css() · 헤더 배너 · 즐겨찾기 스캔 결과
# ════════════════════════════════════════════════════════════════

MINIMAL_CSS = r"""
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Noto+Sans+KR:wght@400;500;700&display=swap');
:root{
  --m-bg:#000000; --m-card:#101010; --m-line:rgba(255,255,255,0.08); --m-line-2:rgba(255,255,255,0.06);
  --m-ink:#FFFFFF; --m-sub:#CBD5E1; --m-mute:#9CA3AF;
  --m-accent:#FF3B30;
  --m-up:#FF3B30;  --m-up-bg:rgba(255,59,48,0.12);  --m-up-line:rgba(255,59,48,0.35);
  --m-down:#2E7CF6;--m-down-bg:rgba(46,124,246,0.12);--m-down-line:rgba(46,124,246,0.35);
  --m-warn:#9CA3AF;--m-warn-bg:rgba(255,255,255,0.06);--m-warn-line:rgba(255,255,255,0.12);
  --m-info:#FFFFFF;--m-info-bg:rgba(255,255,255,0.06);--m-info-line:rgba(255,255,255,0.12);
  --font-body:"Inter","Manrope","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
  --font-display:"Inter","Manrope","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
  --radius-card:16px; --radius-card-sm:12px; --radius-pill:999px;
}
/* 배경 · 타이포 */
html,body,.stApp,[data-testid="stAppViewContainer"]{background:var(--m-bg)!important;background-image:none!important;animation:none!important;font-family:var(--font-body);}
[data-testid="stHeader"]{background:transparent!important;}
[data-testid="stMainBlockContainer"],.main .block-container{padding-bottom:3rem!important;}
h1,h2,h3,h4{color:var(--m-ink)!important;font-family:var(--font-display)!important;font-weight:600!important;letter-spacing:-0.01em;}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{color:var(--m-mute)!important;font-weight:400;}
hr{border:0!important;border-top:1px solid var(--m-line)!important;opacity:1!important;}

/* 카드 — 흰 면 + 1px 테두리, 그림자는 거의 없음 */
.glass-card,.metric-card,.news-card,.social-card,.status-item,.sentiment-bar-wrap,.scan-header{
  background:var(--m-card)!important;color:var(--m-ink);
  border:1px solid var(--m-line)!important;border-radius:var(--radius-card)!important;
  box-shadow:0 1px 2px rgba(0,0,0,.04)!important;backdrop-filter:none!important;}
.glass-card:hover,.news-card:hover,.social-card:hover,.metric-card:hover{
  transform:none!important;border-color:#262626!important;box-shadow: 0 1px 2px rgba(0,0,0,0.25);}
.status-item{background:#141414!important;border-radius:var(--radius-card-sm)!important;box-shadow:none!important;}
.metric-card{border-left:1px solid var(--m-line)!important;background-image:none!important;}
.mc-amber,.mc-violet,.mc-rose,.mc-cyan,.mc-indigo,.mc-teal{background-image:none!important;border-left-color:var(--m-line)!important;}
.pos-card,.social-bull{border-left:3px solid var(--m-up)!important;background-image:none!important;}
.neg-card,.social-bear{border-left:3px solid var(--m-down)!important;background-image:none!important;}
.neu-card{border-left:3px solid #9CA3AF!important;background-image:none!important;}
.metric-card .metric-label,.glass-card-title,.news-meta,.social-meta,.social-stats,.news-orig{color:var(--m-mute)!important;}
.metric-label{font-weight:500!important;letter-spacing:.04em!important;}
.metric-value,.news-title,.social-body,.status-text,.status-text strong,.scan-title,.sector-name,.sector-ticker{color:var(--m-ink)!important;}
.metric-value{font-family:var(--font-mono)!important;font-weight:600!important;}
.news-link,.news-link:hover{color:var(--m-info)!important;text-decoration:none;font-weight:600;}
.news-link:hover{text-decoration:underline;}
.scan-header{border-left:1px solid var(--m-line)!important;}
.delta-up{color:var(--m-up)!important;} .delta-down{color:var(--m-down)!important;} .delta-neu{color:var(--m-mute)!important;}
.sector-cell{border:1px solid var(--m-line)!important;border-radius:var(--radius-card-sm)!important;box-shadow:none!important;}

/* 배지 · 칩 — 옅은 틴트 + 얇은 테두리 */
.sentiment-badge,.impact-badge,.bull-badge,.bear-badge,.platform-badge,.signal-chip{
  border:1px solid var(--m-line)!important;border-radius:var(--radius-pill)!important;font-weight:600!important;box-shadow:none!important;}
.sent-pos,.bull-badge{background:var(--m-up-bg)!important;color:var(--m-up)!important;border-color:var(--m-up-line)!important;}
.sent-neg,.bear-badge{background:var(--m-down-bg)!important;color:#5B9BFF!important;border-color:var(--m-down-line)!important;}
.sent-neu{background:var(--m-warn-bg)!important;color:var(--m-warn)!important;border-color:var(--m-warn-line)!important;}
.impact-badge,.platform-badge{background:var(--m-info-bg)!important;color:var(--m-info)!important;border-color:var(--m-info-line)!important;}
.signal-chip{background:#141414!important;color:var(--m-ink)!important;}
.dot-up{background:var(--m-up)!important;box-shadow:none!important;}
.dot-yellow{background:#9CA3AF!important;box-shadow:none!important;}
.dot-down{background:var(--m-down)!important;box-shadow:none!important;}
.dot-blue{background:#9ca3af!important;box-shadow:none!important;}
.status-dot{border:none!important;border-radius:50%!important;width:8px!important;height:8px!important;}

/* 배너 — 채도 낮은 틴트 */
.alert-banner,.china-banner,.split-banner{border:1px solid var(--m-line)!important;border-radius:var(--radius-card)!important;box-shadow:none!important;}
.alert-banner{background:var(--m-down-bg)!important;border-color:var(--m-down-line)!important;}
.china-banner{background:var(--m-warn-bg)!important;border-color:var(--m-warn-line)!important;}
.split-banner{background:var(--m-warn-bg)!important;border-color:var(--m-warn-line)!important;}
.alert-icon,.china-banner-icon{background:#141414!important;border:1px solid var(--m-line)!important;border-radius:10px!important;}
.alert-title{color:#FFFFFF!important;}
.china-banner-text,.china-banner-sub,.split-banner-title,.split-banner-body,.split-banner-body strong{color:var(--m-warn)!important;opacity:1!important;}
.split-banner .news-link{color:var(--m-warn)!important;text-decoration:underline;}

/* 헤더 */
.app-header{background:var(--m-card)!important;border:1px solid var(--m-line)!important;border-radius:var(--radius-card)!important;
  box-shadow:0 1px 2px rgba(0,0,0,.04)!important;overflow:hidden!important;animation:none!important;}
.app-header::before{display:none!important;}
.app-header::after{display:none!important;}
.app-header h1{color:var(--m-ink)!important;-webkit-text-fill-color:var(--m-ink)!important;font-size:1.2rem!important;font-weight:700!important;}
.app-header p{color:var(--m-mute)!important;font-weight:400!important;}
.nb-ticker{display:none!important;}

/* 섹션 헤더 · 아이콘 배지 */
.section-title,.title-amber,.title-teal,.title-indigo,.title-violet,.title-cyan,.title-rose{
  color:var(--m-ink)!important;font-family:var(--font-display)!important;font-weight:600!important;font-size:1rem!important;}
.section-icon,.liquid-icon:not(.liquid-icon-outline){background:#1A1A1A!important;border:1px solid var(--m-line)!important;border-radius:10px!important;box-shadow:none!important;}
.liquid-icon-outline{background:#141414!important;border:1px solid var(--m-line)!important;border-radius:10px!important;box-shadow:none!important;}
.liquid-icon svg{stroke:var(--m-ink)!important;}

/* 버튼 — 옅은 회색 면 + 검정 글씨 */
.stButton button,.stFormSubmitButton button,[data-testid="stFormSubmitButton"] button,[data-testid="stDownloadButton"] button,
[data-testid^="stBaseButton-secondary"],[data-testid^="stBaseButton-primary"],[data-testid="stNumberInput"] button{
  background:#1A1A1A!important;background-color:#1A1A1A!important;background-image:none!important;
  color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;
  border:1px solid #262626!important;border-radius:10px!important;box-shadow:none!important;
  font-family:var(--font-body)!important;font-weight:600!important;font-size:.88rem!important;filter:none!important;
  transition:background .15s,border-color .15s!important;}
.stButton button *,.stFormSubmitButton button *,[data-testid="stFormSubmitButton"] button *,[data-testid="stDownloadButton"] button *,
[data-testid^="stBaseButton-secondary"] *,[data-testid^="stBaseButton-primary"] *,[data-testid="stNumberInput"] button *{
  color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;fill:#FFFFFF!important;opacity:1!important;}
.stButton button:hover,.stFormSubmitButton button:hover,[data-testid="stFormSubmitButton"] button:hover,[data-testid="stDownloadButton"] button:hover,
[data-testid^="stBaseButton-secondary"]:hover,[data-testid^="stBaseButton-primary"]:hover,[data-testid="stNumberInput"] button:hover{
  background:#262626!important;background-color:#262626!important;border-color:#9ca3af!important;transform:none!important;box-shadow:none!important;}
.stButton button:disabled{opacity:.45!important;}
[class*="st-key-fav_ticker_"] button,[class*="st-key-fav_action_"] button{background:#141414!important;background-color:#141414!important;}
[class*="st-key-fav_ticker_"] button:hover,[class*="st-key-fav_action_"] button:hover:not(:disabled){background:#1A1A1A!important;background-color:#1A1A1A!important;}

/* 탭 — 밑줄형 */
.stTabs [data-baseweb="tab-list"]{background:transparent!important;border:none!important;border-bottom:1px solid var(--m-line)!important;
  border-radius:0!important;box-shadow:none!important;padding:0!important;gap:.25rem!important;}
.stTabs [data-baseweb="tab"]{border-radius:0!important;color:var(--m-mute)!important;font-family:var(--font-body)!important;
  font-weight:500!important;border:none!important;background:transparent!important;}
.stTabs [aria-selected="true"]{background:transparent!important;color:var(--m-ink)!important;font-weight:700!important;border:none!important;}
.stTabs [data-baseweb="tab-highlight"]{display:block!important;background:var(--m-accent)!important;height:2px!important;}
.stTabs [data-baseweb="tab-border"]{display:none!important;}

/* 세그먼트 컨트롤 — 흰 필, 선택 시 옅은 회색 + 진한 테두리 (글씨는 항상 검정) */
[data-testid="stSegmentedControl"],[data-testid="stButtonGroup"]{background:transparent!important;border:none!important;box-shadow:none!important;padding:0!important;gap:.4rem!important;flex-wrap:wrap!important;}
[data-testid="stSegmentedControl"] button,[data-testid="stButtonGroup"] button,
[data-testid^="stBaseButton-segmented"],[data-testid^="stBaseButton-pills"],button[kind^="segmented_control"],button[kind^="pills"]{
  background:#141414!important;background-color:#141414!important;background-image:none!important;
  color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;
  border:1px solid #262626!important;border-radius:var(--radius-pill)!important;box-shadow:none!important;opacity:1!important;
  font-family:var(--font-body)!important;font-weight:500!important;font-size:.88rem!important;}
[data-testid="stSegmentedControl"] button *,[data-testid="stButtonGroup"] button *,[data-testid^="stBaseButton-segmented"] *,
[data-testid^="stBaseButton-pills"] *,button[kind^="segmented_control"] *,button[kind^="pills"] *{
  color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;fill:#FFFFFF!important;opacity:1!important;}
[data-testid="stSegmentedControl"] button:hover,[data-testid^="stBaseButton-segmented"]:hover,[data-testid^="stBaseButton-pills"]:hover{
  background:#1A1A1A!important;background-color:#1A1A1A!important;border-color:#9ca3af!important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"],[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"],[data-testid$="Active"],button[kind$="Active"]{
  background:#262626!important;background-color:#262626!important;border-color:#FFFFFF!important;font-weight:700!important;}

/* 입력 · 표 · 알림 · 폼 — 모두 흰 바탕 + 검정 글씨 (폰 다크모드여도 동일) */
[data-baseweb="input"],[data-baseweb="base-input"],[data-baseweb="textarea"],[data-baseweb="select"]>div,
[data-testid="stTextInputRootElement"],[data-testid="stNumberInputContainer"]{
  background:#141414!important;background-color:#141414!important;border-color:#262626!important;}
[data-baseweb="input"],[data-baseweb="textarea"],[data-baseweb="select"]>div,[data-testid="stTextInputRootElement"]{
  border:1px solid #262626!important;border-radius:10px!important;box-shadow:none!important;}
[data-baseweb="base-input"]{border:none!important;}
[data-baseweb="input"]:focus-within,[data-baseweb="textarea"]:focus-within,[data-testid="stTextInputRootElement"]:focus-within{border-color:#FFFFFF!important;}
input,textarea,[data-baseweb="input"] input,[data-baseweb="select"] *,[data-testid="stSidebar"] .stTextInput input,[data-testid="stSidebar"] input{
  background:#141414!important;background-color:#141414!important;color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;caret-color:#FFFFFF!important;}
input::placeholder,textarea::placeholder{color:#9ca3af!important;-webkit-text-fill-color:#9ca3af!important;}
[data-testid="stWidgetLabel"],[data-testid="stWidgetLabel"] *,label{color:#FFFFFF!important;}
.stTextArea textarea{border:1px solid #262626!important;border-radius:10px!important;box-shadow:none!important;}
[data-testid="stForm"]{border:1px solid var(--m-line)!important;border-radius:var(--radius-card)!important;box-shadow:none!important;background:transparent!important;}
[role="slider"]{background:#FFFFFF!important;border:2px solid #FFFFFF!important;border-radius:50%!important;box-shadow:0 0 0 1px #FFFFFF!important;}
[data-testid="stSliderThumbValue"],[data-testid="stSliderTickBarMin"],[data-testid="stSliderTickBarMax"]{color:#FFFFFF!important;}
[data-testid="stExpander"] details{background:#141414!important;border:1px solid var(--m-line)!important;border-radius:var(--radius-card)!important;box-shadow:none!important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] summary *{color:#FFFFFF!important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] details[open] summary{background:#101010!important;background-color:#101010!important;}
[data-testid="stAlert"]{background:#141414!important;border:1px solid var(--m-line)!important;border-radius:10px!important;box-shadow:none!important;}
[data-testid="stAlert"] *{color:#FFFFFF!important;}
[data-testid="stAlert"] [data-testid="stAlertContainer"]{background:#141414!important;background-color:#141414!important;}
[data-testid="stAlert"] [data-testid="stAlertContainer"] *{background-color:transparent!important;}
[data-testid="stDataFrame"]{border:1px solid var(--m-line)!important;border-radius:10px!important;box-shadow:none!important;overflow:hidden;}
/* 체크박스 — 미선택=흰 네모, 선택=옅은 회색 + 검정 체크 */
[data-testid="stCheckbox"] label>span:first-child,label[data-baseweb="checkbox"]>span:first-of-type{
  background:#141414!important;background-color:#141414!important;border:1.5px solid #6b7280!important;border-radius:4px!important;}
[data-testid="stCheckbox"] label:has(input:checked)>span:first-child,label[data-baseweb="checkbox"]:has(input:checked)>span:first-of-type{
  background:#262626!important;background-color:#262626!important;border-color:#FFFFFF!important;}
[data-testid="stCheckbox"] svg,label[data-baseweb="checkbox"] svg{color:#FFFFFF!important;fill:#FFFFFF!important;stroke:#FFFFFF!important;}
[data-testid="stCheckbox"] [data-testid="stTooltipIcon"] svg{color:#6b7280!important;fill:#6b7280!important;stroke:none!important;}
[data-testid="stTooltipIcon"] svg{color:#6b7280!important;fill:#6b7280!important;}
/* 드롭다운 · 멀티셀렉트 태그 · 파일 업로더 */
[data-baseweb="popover"],[data-baseweb="popover"] *,[data-baseweb="menu"],[data-baseweb="menu"] *,ul[role="listbox"],ul[role="listbox"] *{
  background-color:#141414!important;color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;}
[data-baseweb="menu"] li:hover,ul[role="listbox"] li:hover{background-color:#1A1A1A!important;}
[data-baseweb="tag"]{background-color:#262626!important;border:1px solid #262626!important;}
[data-baseweb="tag"] *{color:#FFFFFF!important;-webkit-text-fill-color:#FFFFFF!important;background-color:transparent!important;}
[data-testid="stFileUploaderDropzone"]{background:#141414!important;border:1px dashed #9ca3af!important;border-radius:10px!important;}
[data-testid="stFileUploaderDropzone"] *{color:#FFFFFF!important;}
[data-testid="stFileUploaderDropzone"] button{background:#1A1A1A!important;border:1px solid #262626!important;}
.sentiment-bar-track{background:var(--m-line-2)!important;border:none!important;border-radius:var(--radius-pill)!important;height:8px!important;}
.sentiment-bar-fill{background:var(--m-up)!important;border-radius:var(--radius-pill)!important;border-right:none!important;}

/* 상단 툴바(Share·별·메뉴) — 흰 배경에서도 보이게 */
[data-testid="stHeader"]{background:#000000!important;}
[data-testid="stToolbar"],[data-testid="stToolbar"] *,[data-testid="stHeader"] button,[data-testid="stHeader"] button *,[data-testid="stSidebarCollapseButton"] *,[data-testid="stExpandSidebarButton"] *{
  color:#FFFFFF!important;fill:#FFFFFF!important;opacity:1!important;}

/* 사이드바 */
[data-testid="stSidebar"]{background:#000000!important;border-right:1px solid var(--m-line)!important;}
[data-testid="stSidebar"] :is(label,p,span,h1,h2,h3,li,small,a){color:#FFFFFF!important;}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] *{color:var(--m-mute)!important;}

@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important;}}
"""

V5_THEME_CSS = r"""
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
/* ════════════════════════════════════════════════════════════════
   V5 테마 오버라이드 — MINIMAL_CSS 위에 덮어쓰는 마지막 레이어
   · 색: 검정 바탕 + 짙은 회색 카드 + 빨강/파랑 강조 (한국 관례: 상승=빨강, 하락=파랑)
   · 글꼴: Inter 하나로 통일, 숫자는 표 정렬용 tabular-nums
   · 모서리: 카드 6px, 타일 4px, 그림자 없음
   ════════════════════════════════════════════════════════════════ */
:root{
  --m-bg:#000000; --m-card:#101010; --m-line:rgba(255,255,255,0.08); --m-line-2:rgba(255,255,255,0.06);
  --m-ink:#FFFFFF; --m-sub:#CBD5E1; --m-mute:#9CA3AF;
  --m-accent:#FF3B30;
  --m-up:#FF3B30;   --m-up-bg:rgba(255,59,48,0.12);   --m-up-line:rgba(255,59,48,0.35);
  --m-down:#2E7CF6; --m-down-bg:rgba(46,124,246,0.12); --m-down-line:rgba(46,124,246,0.35);
  --m-warn:#9CA3AF; --m-warn-bg:rgba(255,255,255,0.06); --m-warn-line:rgba(255,255,255,0.12);
  --m-info:#FFFFFF; --m-info-bg:rgba(255,255,255,0.06); --m-info-line:rgba(255,255,255,0.12);
  --font-body:"Inter","Manrope","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
  --font-display:var(--font-body);
  --font-mono:"Inter",var(--font-body);
  --radius-card:16px; --radius-card-sm:12px; --radius-pill:999px;
}
/* 바탕 · 글꼴 */
html,body,.stApp,[data-testid="stAppViewContainer"]{background:var(--m-bg)!important;font-family:var(--font-body)!important;}
h1,h2,h3,h4{letter-spacing:-0.015em!important;}
.metric-value,.delta-up,.delta-down,.delta-neu{font-variant-numeric:tabular-nums;}

/* 카드 · 면: 그림자 제거, 모서리 6px */
.glass-card,.metric-card,.news-card,.social-card,.status-item,.sentiment-bar-wrap,.scan-header,
.app-header,[data-testid="stForm"],[data-testid="stExpander"] details{
  box-shadow:none!important;border-radius:var(--radius-card)!important;}
.glass-card:hover,.news-card:hover,.social-card:hover,.metric-card:hover{box-shadow:none!important;border-color:#CBD2DC!important;}
.sector-cell{border-radius:var(--radius-card-sm)!important;box-shadow:none!important;}

/* 상승·하락 방향: 한국 관례 (상승=빨강, 하락=파랑) */
.pos-card,.social-bull{border-left:3px solid var(--m-up)!important;}
.neg-card,.social-bear{border-left:3px solid var(--m-down)!important;}
.neu-card{border-left:3px solid var(--m-line)!important;}
.delta-up{color:var(--m-up)!important;}
.delta-down{color:var(--m-down)!important;}
.sent-pos,.bull-badge{background:var(--m-up-bg)!important;color:var(--m-up)!important;border-color:var(--m-up-line)!important;}
.sent-neg,.bear-badge{background:var(--m-down-bg)!important;color:#5B9BFF!important;border-color:var(--m-down-line)!important;}
.sent-neu{background:var(--m-warn-bg)!important;color:var(--m-warn)!important;border-color:var(--m-warn-line)!important;}
.sentiment-bar-fill{background:var(--m-up)!important;}

/* 배지 · 배너 · 알림: 옅은 틴트, 얇은 테두리, 6px */
.sentiment-badge,.impact-badge,.platform-badge,.signal-chip{border-radius:var(--radius-card-sm)!important;}
.alert-banner,.china-banner,.split-banner,[data-testid="stAlert"]{border-radius:var(--radius-card)!important;box-shadow:none!important;}

/* 세그먼트 컨트롤: 선택 = 빨강 면 + 흰 글씨 */
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"],
[data-testid^="stBaseButton-segmented"][aria-checked="true"],
[data-testid^="stBaseButton-pills"][aria-checked="true"],
button[kind$="Active"]{
  background:var(--m-accent)!important;background-color:var(--m-accent)!important;border-color:var(--m-accent)!important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"] *,
[data-testid="stSegmentedControl"] button[aria-pressed="true"] *,
[data-testid="stSegmentedControl"] button[aria-selected="true"] *,
[data-testid^="stBaseButton-segmented"][aria-checked="true"] *,
[data-testid^="stBaseButton-pills"][aria-checked="true"] *,
button[kind$="Active"] *{color:#000000!important;-webkit-text-fill-color:#000000!important;fill:#000000!important;}

/* 탭: 빨강 밑줄 */
.stTabs [data-baseweb="tab-highlight"]{background:var(--m-accent)!important;}
.stTabs [aria-selected="true"]{color:var(--m-ink)!important;}

/* 버튼 기본 면은 유지하되 모서리만 통일 */
.stButton button,.stFormSubmitButton button,[data-testid="stFormSubmitButton"] button{border-radius:var(--radius-card-sm)!important;}

/* 사이드바: 흰 면 + 얇은 구분선 */
[data-testid="stSidebar"]{background:#000000!important;border-right:1px solid var(--m-line)!important;}

/* 캡션·보조 글씨 */
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{color:var(--m-mute)!important;}

/* 판단 요약 블록 (메인 화면) */
.v5-score-num{font-size:72px;font-weight:600;line-height:1;letter-spacing:-0.04em;color:var(--m-ink);font-variant-numeric:tabular-nums;}
.v5-score-unit{font-size:18px;color:var(--m-sub);margin-left:4px;}
.v5-stage{font-size:16px;font-weight:600;color:var(--m-accent);margin-top:6px;}
.v5-scale{position:relative;height:8px;background:var(--m-line);border-radius:4px;margin:24px 0 30px;}
.v5-scale-fill{position:absolute;left:0;top:0;bottom:0;background:var(--m-accent);border-radius:4px;}
.v5-tick{position:absolute;top:-5px;width:1px;height:18px;background:var(--m-mute);}
.v5-tick-label{position:absolute;top:16px;transform:translateX(-50%);font-size:12px;color:var(--m-mute);white-space:nowrap;}
.v5-line{font-size:16px;margin:0 0 12px;color:var(--m-ink);}
.v5-caution{font-size:15px;color:var(--m-warn);margin:0 0 12px;padding-left:12px;border-left:3px solid var(--m-warn);}
.v5-guide{font-size:14px;color:var(--m-mute);margin:0;}
/* 섹터 히트맵 최강·최약 카드 */
.v5-hm-card{padding:14px 16px;border-radius:4px;border:1px solid;}
.v5-hm-label{font-size:12px;color:var(--m-mute);}
.v5-hm-name{font-size:15px;font-weight:600;margin-top:2px;}
.v5-hm-val{font-size:20px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums;}
/* ── 모바일 (폭 860px 이하 · 520px 이하) ── */
@media (max-width:860px){
  .v5-score-num{font-size:56px;}
  .v5-score-unit{font-size:16px;}
  .v5-scale{margin:20px 0 28px;}
  .v5-check-row{grid-template-columns:40px 1fr auto;gap:10px;padding:10px 0;}
  .v5-check-title{font-size:14px;}
  .v5-check-val{font-size:13px;}
  .v5-hm-val{font-size:18px;}
}
@media (max-width:520px){
  [data-testid="stHorizontalBlock"]{gap:0.5rem!important;}
  .v5-score-num{font-size:48px;}
  .v5-line,.v5-caution,.v5-guide{font-size:14px;}
  .v5-tick-label{font-size:11px;}
  .v5-check-row{grid-template-columns:36px 1fr;}
  .v5-check-val{grid-column:2;text-align:left;}
  .v5-hm-card{padding:12px;}
  .v5-hm-name{font-size:14px;}
  .v5-hm-val{font-size:17px;}
  .app-header h1{font-size:1.05rem!important;}
  .stTabs [data-baseweb="tab"]{padding-left:.6rem!important;padding-right:.6rem!important;}
  .screens-nav{font-size:14px;}
}

/* ── 모바일 3: 진입 조건을 정보 영역 위로 올리기 (폭 860px 이하) ── */
@media (max-width:860px){
  [data-testid="stColumn"]:has(> div .v5-checks),
  [data-testid="stColumn"]:has(.v5-checks){order:-1;}
}
/* ── 모바일 5: 터치 영역 44px, 보조 글씨 13px 이상 ── */
@media (max-width:860px){
  [data-testid="stSegmentedControl"] button,
  [data-testid="stPills"] button,
  .stFormSubmitButton button,
  [data-testid="stFormSubmitButton"] button{min-height:44px!important;}
  .v5-check-sub,.v5-hm-label,.v5-tick-label,[data-testid="stCaptionContainer"]{font-size:13px!important;}
}

"""

MOBILE_DENSE_CSS = r"""
/* ════════════════════════════════════════════════════════════════
   모바일 촘촘한 리스트 레이어 — V5_THEME_CSS 뒤에 얹는 마지막 레이어
   · 통합 스캐너 결과를 표 대신 '한 줄 요약 + 펼침' 행(.ur)으로 보여준다 (모든 폭 공통)
   · 폭 640px 이하: 여백·글자·간격을 줄여 한 화면에 더 많이 보이게, 화면 전환 탭은 상단 고정
   ════════════════════════════════════════════════════════════════ */

/* ── 통합 스캐너: 행 전체를 누르면 분석으로 이동(투명 버튼을 행 상단에 겹침), 아래 '상세'는 눌러서 펼침 ── */
[class*="st-key-urow-"]{position:relative;background:var(--m-card);border:1px solid var(--m-line);border-radius:var(--radius-card);overflow:hidden;}
[class*="st-key-urow-"] [data-testid="stVerticalBlock"]{gap:0!important;}
[class*="st-key-urow-"] .stButton{position:absolute!important;top:0;left:0;right:0;height:3.2rem;z-index:3;margin:0!important;width:auto!important;}
[class*="st-key-urow-"] .stButton button{width:100%!important;height:100%!important;min-height:0!important;opacity:0!important;padding:0!important;border:0!important;}
.ur{padding:8px 10px 2px;font-size:13px;color:var(--m-ink);line-height:1.4;}
.ur-top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px;min-height:2.55rem;}
.ur-l{min-width:0;flex:1;}
.ur-h{display:flex;align-items:center;gap:6px;}
.ur-tk{font-size:15px;font-weight:700;letter-spacing:-.01em;}
.ur-g{font-size:11px;font-weight:700;padding:0 6px;border-radius:4px;border:1px solid var(--m-line);line-height:1.6;}
.g-A{background:var(--m-accent);color:#000000;border-color:var(--m-accent);}
.g-B{background:var(--m-info-bg);color:var(--m-info);border-color:var(--m-info-line);}
.g-C{background:var(--m-warn-bg);color:var(--m-warn);border-color:var(--m-warn-line);}
.g-N{background:#1A1A1A;color:var(--m-mute);}
.ur-sc{font-size:12px;color:var(--m-sub);font-variant-numeric:tabular-nums;}
.ur-lg{font-size:10.5px;color:var(--m-mute);border:1px solid var(--m-line);border-radius:4px;padding:0 4px;}
.ur-n{font-size:12px;color:var(--m-mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px;}
.ur-r{text-align:right;flex:none;}
.ur-px{font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;}
.ur-mv{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--m-sub);}
.ur-mv.up{color:var(--m-up);} .ur-mv.dn{color:var(--m-down);}
.ur-bar{height:3px;background:var(--m-line-2);border-radius:2px;margin:5px 0 5px;overflow:hidden;}
.ur-bar i{display:block;height:100%;background:var(--m-accent);}
.ur-bar.b-B i{background:#9CA3AF;} .ur-bar.b-C i{background:#9CA3AF;} .ur-bar.b-N i{background:#6B7280;}
.ur-m{display:flex;flex-wrap:wrap;gap:1px 10px;font-size:11.5px;color:var(--m-sub);font-variant-numeric:tabular-nums;}
.ur-m b{font-weight:600;color:var(--m-ink);}
.ur-tags{font-size:12px;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.ur-wn{font-size:11px;color:var(--m-warn);background:var(--m-warn-bg);border:1px solid var(--m-warn-line);border-radius:4px;padding:0 5px;margin-left:6px;}
.ur-d{border-top:1px solid var(--m-line-2);margin-top:5px;}
.ur-d summary{font-size:11.5px;color:var(--m-mute);padding:7px 0;cursor:pointer;list-style:none;}
.ur-d summary::-webkit-details-marker{display:none;}
.ur-d[open] summary{color:var(--m-ink);}
.ur-dd{font-size:12px;line-height:1.55;color:var(--m-sub);padding:0 0 8px;}
.ur-parts{display:grid;grid-template-columns:repeat(3,1fr);gap:3px 8px;margin-bottom:6px;font-variant-numeric:tabular-nums;}
.ur-parts b{color:var(--m-ink);font-weight:600;}
.ur-wl{color:var(--m-warn);}
.ur-sb{font-size:11.5px;font-weight:700;padding:0 8px;border-radius:99px;border:1px solid var(--m-line);line-height:1.65;font-variant-numeric:tabular-nums;white-space:nowrap;}
.ur-k{font-size:12.5px;color:var(--m-sub);margin-top:2px;font-variant-numeric:tabular-nums;}
.ur-k b{font-weight:600;color:var(--m-ink);} .ur-k b.up{color:var(--m-up);} .ur-k b.dn{color:var(--m-down);}
.ur-chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:5px;}
.ur-c{font-size:11px;line-height:1.6;padding:0 8px;border-radius:99px;background:var(--m-line-2);color:var(--m-sub);white-space:nowrap;}
.ur-cw{background:var(--m-warn-bg);color:var(--m-warn);border:1px solid var(--m-warn-line);font-weight:600;}
.ur-d summary{display:flex;justify-content:space-between;align-items:center;gap:8px;}
.ur-d summary .ur-s{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums;}
.ur-d summary em{font-style:normal;flex:none;}
.ur-i{width:12px;height:12px;flex:none;margin-right:3px;}
.ur-c{display:inline-flex;align-items:center;}
.ur-ic{display:flex;align-items:flex-start;} .ur-ic .ur-i{margin-top:3px;margin-right:5px;}
.us-strip{display:flex;flex-wrap:wrap;gap:1px 10px;font-size:12px;color:var(--m-sub);padding:2px 2px 4px;font-variant-numeric:tabular-nums;}
.us-strip b{color:var(--m-ink);font-weight:600;}
.st-key-uni_ctrl [data-testid="stHorizontalBlock"]{flex-wrap:nowrap!important;}
.st-key-uni_ctrl [data-testid="stColumn"]{min-width:0!important;}

/* ── 모바일(폭 640px 이하): 촘촘하게 ── */
@media (max-width:640px){
  [data-testid="stMainBlockContainer"],.main .block-container{padding:0.6rem 0.65rem calc(3.5rem + env(safe-area-inset-bottom))!important;max-width:100%!important;}
  [data-testid="stHeader"]{height:2.4rem!important;min-height:0!important;}
  [data-testid="stVerticalBlock"]{gap:0.5rem!important;}
  [data-testid="stHorizontalBlock"]{gap:0.4rem!important;}
  h1{font-size:1.2rem!important;} h2{font-size:1.08rem!important;} h3{font-size:1rem!important;}
  [data-testid="stMarkdownContainer"] p,[data-testid="stMarkdownContainer"] li{font-size:14px;line-height:1.5;}
  [data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{font-size:12.5px!important;line-height:1.4!important;}
  .metric-card{padding:9px 11px!important;}
  .metric-value{font-size:1.15rem!important;}
  .glass-card,.news-card,.social-card{padding:10px 12px!important;}
  [data-testid="stExpander"] summary{padding:0.45rem 0.7rem!important;min-height:2.6rem!important;}
  [data-testid="stExpander"] summary p{font-size:14px!important;}
  [data-testid="stDataFrame"]{font-size:12px;}
  /* iOS 확대 방지: 입력 글자는 16px 이상 */
  input,textarea,[data-baseweb="select"] input,[data-baseweb="select"] div[value]{font-size:16px!important;}
  /* 탭은 줄바꿈 대신 가로 스크롤 */
  .stTabs [role="tablist"]{overflow-x:auto;flex-wrap:nowrap!important;scrollbar-width:none;-webkit-overflow-scrolling:touch;}
  .stTabs [role="tablist"]::-webkit-scrollbar{display:none;}
  .stTabs [data-baseweb="tab"]{white-space:nowrap;padding:0.45rem 0.65rem!important;font-size:13.5px!important;}
  .stButton button,.stFormSubmitButton button{min-height:2.75rem;}
  /* 화면 전환 탭: 상단 고정 */
  .st-key-topnav{position:sticky;top:2.4rem;z-index:40;background:var(--m-bg);padding:4px 0 6px;margin:0 -0.65rem;padding-left:0.65rem;padding-right:0.65rem;border-bottom:1px solid var(--m-line);}
  /* 스캐너 필터: 입력 두 개씩 한 줄 */
  .st-key-uni_filters [data-testid="stHorizontalBlock"]{flex-wrap:wrap!important;}
  .st-key-uni_filters [data-testid="stColumn"]{min-width:calc(50% - 0.4rem)!important;flex:1 1 calc(50% - 0.4rem)!important;}
  .ur{padding:7px 9px 2px;}
}
"""


MOBILE_REDESIGN_CSS = r"""
/* ════════════════════════════════════════════════════════════════
   모바일 리디자인 레이어 (Figma '모바일 375' 시안 기준)
   · MOBILE_DENSE_CSS 뒤에 얹는 마지막 레이어 — 토큰(--m-*)은 그대로 쓴다
   · 폭 640px 이하에만 적용 (데스크톱 영향 없음)
   ════════════════════════════════════════════════════════════════ */
@media (max-width:640px){
  /* 화면 전환: iOS 스타일 세그먼트 (트랙 + 선택 알약) */
  .st-key-topnav{background:var(--m-bg)!important;}
  .st-key-topnav [data-testid="stSegmentedControl"] > div{
    background:var(--m-line-2)!important;border-radius:10px!important;padding:3px!important;}
  .st-key-topnav [data-testid="stSegmentedControl"] button[aria-checked="true"],
  .st-key-topnav [data-testid="stSegmentedControl"] button[aria-pressed="true"]{
    background:var(--m-card)!important;border-radius:8px!important;
    box-shadow:0 1px 2px rgba(0,0,0,.08)!important;font-weight:700!important;}

  /* 점수 카드: 큰 숫자 + 단계 칩 느낌 */
  .v5-score{background:var(--m-card);border:1px solid var(--m-line);border-radius:14px;padding:14px 16px 8px;}
  .v5-score-num{font-size:48px!important;letter-spacing:-.02em;font-weight:700;color:var(--m-accent);}
  .v5-score-unit{color:var(--m-mute);}
  .v5-stage{display:inline-block;font-size:12px;font-weight:700;color:var(--m-accent);
    background:var(--m-info-bg);border-radius:99px;padding:4px 10px;}
  .v5-scale{height:8px;background:var(--m-line-2);border-radius:4px;}
  .v5-scale-fill{height:8px;background:var(--m-accent);border-radius:4px;}
  .v5-tick{background:var(--m-card);}

  /* 주의 문구: 노란 알림 박스 */
  .v5-caution{background:var(--m-warn-bg);border:1px solid var(--m-warn-line);
    border-left:3px solid var(--m-warn);border-radius:10px;padding:10px 12px;margin:0 0 8px;}

  /* 지표 카드: 2열 그리드, 라벨 · 값 · 보조 */
  .metric-grid{gap:8px!important;}
  .metric-card{background:var(--m-card)!important;border:1px solid var(--m-line)!important;
    border-radius:12px!important;box-shadow:none!important;}
  .metric-label{color:var(--m-mute)!important;}
  .metric-value{font-variant-numeric:tabular-nums;font-weight:700;color:var(--m-ink)!important;}

  /* 통합 스캐너 행: 등급 바 두께 3px, 얇은 구분 */
  .ur{border-radius:0;}
  .ur-tk{font-size:15px;}
  .ur-g{border-radius:4px;padding:0 6px;}
  .ur-bar{height:3px;}
  .ur-tags{margin-top:4px;}
  .us-strip{background:var(--m-card);border:1px solid var(--m-line);border-radius:10px;padding:8px 10px;}

  /* 섹터 히트맵: 2열 타일, 기간 세그먼트, 강도 범례 */
  .st-key-heatmap_period [data-testid="stSegmentedControl"] > div{
    background:var(--m-line-2)!important;border-radius:10px!important;padding:3px!important;}
  .st-key-heatmap_period [data-testid="stSegmentedControl"] button[aria-checked="true"],
  .st-key-heatmap_period [data-testid="stSegmentedControl"] button[aria-pressed="true"]{
    background:var(--m-card)!important;border-radius:8px!important;
    box-shadow:0 1px 2px rgba(0,0,0,.08)!important;font-weight:700!important;}
  .sector-grid{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:.5rem!important;}
  .sector-cell{padding:.7rem .75rem!important;border-radius:12px!important;text-align:left!important;
    background-color:var(--m-card);}
  .sector-name{font-size:12px!important;letter-spacing:0!important;text-transform:none!important;
    color:var(--m-sub)!important;}
  .sector-ticker{font-size:11px!important;color:var(--m-mute)!important;margin-bottom:.35rem!important;}
  .sector-pct{font-size:1.3rem!important;font-weight:700!important;}
  .sector-sub{font-size:11px!important;color:var(--m-mute)!important;}
  .sector-legend{gap:.35rem .65rem!important;margin-bottom:.6rem!important;}
  .legend-title{font-size:12px;font-weight:700;color:var(--m-mute);}
  .legend-item{font-size:11px!important;color:var(--m-sub)!important;}
  .v5-hm-card{border-radius:14px!important;background:var(--m-card)!important;}
  .v5-hm-val{font-size:20px!important;font-weight:700!important;}

  /* 정보 영역 뉴스 카드: 호재 라벨 + 제목 */
  .news-card{background:var(--m-card)!important;border:1px solid var(--m-line)!important;
    border-radius:12px!important;}
}
"""


REFERENCE_THEME_CSS = r"""
/* 로빈후드 미니멀 다크 — 사용 중단, 빈 레이어로 유지한다.
   구 레퍼런스 테마(파스텔 원색 카드 + 노랑 점수 카드 + 검정 필)는 V5에서 제거했다.
   변수명은 남겨 두어 혹시 남은 참조가 있어도 NameError가 나지 않게 한다. */
"""


PREMIUM_LAYER_CSS = r"""
/* ════════════════════════════════════════════════════════════════
   ROBINHOOD MINIMAL DARK — 최종 레이어 (가장 마지막에 주입, 앞선 모든
   CSS 레이어 위에 덮어쓴다)
   · 배경 #000000, 카드 #101010, 보더 rgba(255,255,255,0.08)
   · 텍스트 #FFFFFF / 보조 #9CA3AF, 상승 #FF3B30 / 하락 #2E7CF6 / 액센트 #FF3B30
   · 그라디언트·광택·무거운 그림자 없음, 카드 radius 16px, 칩 pill 999px
   · 데이터·기능 영향 없음: 색/그림자/간격/반경만 변경
   ════════════════════════════════════════════════════════════════ */
:root{
  --pm-bg:#000000;
  --pm-surface:#101010;
  --pm-surface-soft:#141414;
  --pm-text:#FFFFFF;
  --pm-text-2:#9CA3AF;
  --pm-text-3:#9CA3AF;
  --pm-primary:#FF3B30;
  --pm-primary-2:#FF3B30;
  --pm-primary-ink:#FFFFFF;
  --pm-coral:#2E7CF6;
  --pm-coral-hover:#2E7CF6;
  --pm-coral-soft:rgba(46,124,246,0.12);
  --pm-up:#FF3B30;
  --pm-down:#2E7CF6;
  --pm-warn:#9CA3AF;
  --pm-accent:#FF3B30;
  --pm-border:rgba(255,255,255,0.08);
  --pm-r-sm:12px;
  --pm-r-md:16px;
  --pm-r-lg:16px;
  --pm-r-xl:16px;
  --pm-r-pill:999px;
  --pm-e1:0 1px 2px rgba(0,0,0,0.25);
  --pm-e2:0 1px 2px rgba(0,0,0,0.25);
  --pm-e3:0 1px 2px rgba(0,0,0,0.25);
}

/* 배경: 순검정 플랫 */
html, body, [data-testid="stAppViewContainer"], .stApp{
  background-color:var(--pm-bg) !important;
  background-image:none !important;
  background-attachment:scroll !important;
  animation:none !important;
  color:var(--pm-text) !important;
}
[data-testid="stHeader"]{ background:transparent !important; }
[data-testid="stSidebar"]{
  background:#000000 !important;
  border-right:1px solid var(--pm-border) !important;
}

/* 텍스트 기본값 */
body, .stApp{ color:var(--pm-text) !important; }
h1,h2,h3,h4{ color:var(--pm-text) !important; letter-spacing:-0.02em !important; font-weight:700 !important; }
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{ color:var(--pm-text-2) !important; }

/* 상단 헤더: 검정 카드 + 얇은 보더, 상단 빨강 바는 CSS_TEMPLATE의 ::before가 담당 */
.app-header{
  background:#101010 !important;
  border:1px solid var(--pm-border) !important;
  border-radius:16px !important;
  box-shadow:none !important;
  padding:14px 20px !important;
}
.app-header h1{ color:#FFFFFF !important; font-size:1.25rem !important; margin-bottom:4px !important; font-weight:700 !important; }
.app-header p{ color:var(--pm-text-2) !important; font-size:0.8rem !important; }

/* 공통 카드: #101010 면 + 1px 보더, 그림자 없음 */
.glass-card,.metric-card,.news-card,.social-card,.alert-banner,.scan-header,.v5-summary,.v5-hm-card,
[data-testid="stExpander"] details{
  background:var(--pm-surface) !important;
  border:1px solid var(--pm-border) !important;
  border-radius:16px !important;
  box-shadow:none !important;
  backdrop-filter:none !important;
  color:var(--pm-text) !important;
  transition:none !important;
}
.metric-card:hover,.news-card:hover,.glass-card:hover,.social-card:hover{
  transform:none !important;
  border-color:rgba(255,255,255,0.16) !important;
  box-shadow:none !important;
}
.v5-summary{ padding:18px 20px !important; }
.v5-line{ color:var(--pm-text) !important; font-weight:600; }
.v5-guide{ color:var(--pm-text-2) !important; }

/* 점수 Hero 카드: 플랫 검정 카드 + 빨강 단계 칩 */
.v5-score{
  background:#101010 !important;
  border:1px solid var(--pm-border) !important;
  border-radius:16px !important;
  box-shadow:none !important;
  padding:22px 20px 18px !important;
  color:#FFFFFF !important;
}
.v5-score-num{
  font-size:46px !important; font-weight:700 !important;
  color:#FFFFFF !important;
  letter-spacing:-0.03em !important;
}
.v5-score-unit{ color:#9CA3AF !important; font-weight:600 !important; }
.v5-stage{
  display:inline-block !important;
  background:#FF3B30 !important;
  color:#000000 !important;
  border-radius:999px !important;
  padding:4px 12px !important;
  font-size:12px !important; font-weight:700 !important;
  margin-top:8px !important;
}
.v5-scale{ background:rgba(255,255,255,0.08) !important; border-radius:999px !important; height:8px !important; }
.v5-scale-fill{
  background:#FF3B30 !important;
  border-radius:999px !important;
}
.v5-tick{ background:rgba(255,255,255,0.35) !important; }
.v5-tick-label{ color:#9CA3AF !important; font-weight:600 !important; }

/* 주의 배너: 옅은 하락 틴트 */
.v5-caution,.alert-banner{
  background:rgba(46,124,246,0.08) !important;
  border:1px solid rgba(46,124,246,0.35) !important;
  border-left:4px solid #2E7CF6 !important;
  color:#FFFFFF !important;
  border-radius:12px !important;
  padding:10px 14px !important;
  box-shadow:none !important;
}

/* 지표 숫자 — 크게, tabular-nums */
.metric-value{ font-size:1.4rem !important; font-weight:700 !important; color:#FFFFFF !important; }
.metric-label{ color:var(--pm-text-2) !important; font-size:12px !important; font-weight:600 !important; }

/* 상승/하락 색 (한국 관례: 상승=빨강, 하락=파랑) */
.metric-delta.up,.metric-value.up,.delta-up{ color:#FF3B30 !important; }
.metric-delta.down,.metric-value.down,.delta-down{ color:#2E7CF6 !important; }
.pos-card,.social-bull{ border-left:4px solid #FF3B30 !important; }
.neg-card,.social-bear{ border-left:4px solid #2E7CF6 !important; }
.sent-pos,.bull-badge{ background:rgba(255,59,48,0.12) !important; color:#FF3B30 !important; border-color:rgba(255,59,48,0.35) !important; }
.sent-neg,.bear-badge{ background:rgba(46,124,246,0.12) !important; color:#5B9BFF !important; border-color:rgba(46,124,246,0.35) !important; }

/* 화면 전환 & 기간 선택 세그먼트: 검정 트랙 + 빨강 선택 필 */
[data-testid="stSegmentedControl"] > div,
.st-key-topnav [data-testid="stSegmentedControl"] > div,
.st-key-heatmap_period [data-testid="stSegmentedControl"] > div{
  background:#141414 !important;
  border:1px solid var(--pm-border) !important;
  border-radius:999px !important;
  padding:4px !important;
}
[data-testid="stSegmentedControl"] button,
.st-key-topnav [data-testid="stSegmentedControl"] button,
.st-key-heatmap_period [data-testid="stSegmentedControl"] button{
  border-radius:999px !important;
  color:#9CA3AF !important;
  font-weight:700 !important;
  border:none !important;
  background:transparent !important;
}
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"],
.st-key-topnav [data-testid="stSegmentedControl"] button[aria-checked="true"],
.st-key-topnav [data-testid="stSegmentedControl"] button[aria-pressed="true"],
.st-key-heatmap_period [data-testid="stSegmentedControl"] button[aria-checked="true"],
.st-key-heatmap_period [data-testid="stSegmentedControl"] button[aria-pressed="true"]{
  background:#FF3B30 !important;
  color:#000000 !important;
  box-shadow:none !important;
}
[data-testid="stSegmentedControl"] button[aria-checked="true"] *,
[data-testid="stSegmentedControl"] button[aria-pressed="true"] *,
[data-testid="stSegmentedControl"] button[aria-selected="true"] *{
  color:#000000 !important; -webkit-text-fill-color:#000000 !important;
}

/* 버튼 (CTA): 빨강 Pill */
html body .stApp .stButton button,
html body .stApp [data-testid="stButton"] button,
html body .stApp [data-testid="stDownloadButton"] button,
html body .stApp [data-testid="stBaseButton-secondary"],
html body .stApp [data-testid="stBaseButton-primary"],
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"]{
  background:#FF3B30 !important;
  color:#000000 !important;
  border:none !important;
  border-radius:999px !important;
  min-height:44px !important;
  font-weight:700 !important;
  box-shadow:none !important;
  transition:none !important;
}
html body .stApp .stButton button:hover,
html body .stApp [data-testid="stBaseButton-secondary"]:hover,
html body .stApp [data-testid="stBaseButton-primary"]:hover,
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"]:hover{
  transform:none !important;
  box-shadow:none !important;
}
html body .stApp .stButton button p,
html body .stApp [data-testid="stBaseButton-secondary"] p,
html body .stApp [data-testid="stBaseButton-primary"] p,
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"] p{
  color:#000000 !important;
}

/* 즐겨찾기 Pills 칩 */
.st-key-hero_search [data-testid="stPills"] button{
  background:#141414 !important;
  color:#FFFFFF !important;
  border:1px solid var(--pm-border) !important;
  border-radius:999px !important;
  box-shadow:none !important;
  min-height:36px !important;
}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"],
.st-key-hero_search [data-testid="stPills"] button[aria-pressed="true"]{
  background:#FF3B30 !important;
  color:#000000 !important;
  border-color:#FF3B30 !important;
}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"] *{
  color:#000000 !important;
}

/* 입력창: 짙은 면 */
[data-testid="stTextInput"] input,[data-testid="stNumberInput"] input{
  border-radius:12px !important;
  border:1px solid var(--pm-border) !important;
  background:#141414 !important;
  color:#FFFFFF !important;
  min-height:46px !important;
  box-shadow:none !important;
}
[data-testid="stTextInput"] input:focus{
  background:#101010 !important;
  border-color:#FF3B30 !important;
  box-shadow:0 0 0 3px rgba(255,59,48,0.25) !important;
}

/* 섹터 타일 & 탭 */
.sector-cell{ border-radius:16px !important; border:1px solid var(--pm-border) !important; box-shadow:none !important; }
.stTabs [data-baseweb="tab-highlight"]{ background:#FF3B30 !important; }
.stTabs [aria-selected="true"]{ color:#000000 !important; font-weight:700 !important; }

/* 섹션 헤더: 흰 제목 + 얇은 구분선 */
.section-title{ color:#FFFFFF !important; font-weight:700 !important; }
.section-header{ border-bottom:1px solid rgba(255,255,255,0.08) !important; padding-bottom:0.5rem !important; }
.liquid-icon{ background:#1A1A1A !important; border:1px solid rgba(255,255,255,0.08) !important; box-shadow:none !important; }
.liquid-icon svg{ stroke:#FFFFFF !important; }

/* 포커스 상태 (접근성) */
button:focus-visible,a:focus-visible,input:focus-visible{ outline:2px solid #FF3B30; outline-offset:2px; }

/* ── Hero 검색 카드만 스타벅스 그린 (#00704A) ─────────────────────────
 * 스코프: 종목 분석 화면에서만 렌더되는 st.container(key="hero_search")
 * (.st-key-hero_search 클래스는 해당 컨테이너에만 붙음)
 * "스캔 실행" 버튼(통합 스캐너)도 같은 청록으로 바꾼다 — 아래 .st-key-run_unified 규칙.
 * 점수 배지/프로그레스, 등락 색상은 건드리지 않음.
 * 흰 글자 on #00704A = 6.15:1, 호버 #005C3D = 8.08:1 (둘 다 4.5:1 이상) */
html body .stApp .st-key-hero_search [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stBaseButton-primaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button,
html body .stApp .st-key-hero_search .stFormSubmitButton button{
  background:#00704A !important;
  background-color:#00704A !important;
  background-image:none !important;
  color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;
  border:none !important;
}
html body .stApp .st-key-hero_search [data-testid="stBaseButton-secondaryFormSubmit"] *,
html body .stApp .st-key-hero_search [data-testid="stBaseButton-primaryFormSubmit"] *,
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button *,
html body .stApp .st-key-hero_search .stFormSubmitButton button *{
  color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;
  fill:#FFFFFF !important;
}
html body .stApp .st-key-hero_search [data-testid="stBaseButton-secondaryFormSubmit"]:hover,
html body .stApp .st-key-hero_search [data-testid="stBaseButton-primaryFormSubmit"]:hover,
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button:hover,
html body .stApp .st-key-hero_search .stFormSubmitButton button:hover{
  background:#005C3D !important;
  background-color:#005C3D !important;
  border-color:#005C3D !important;
  transform:none !important;
  box-shadow:none !important;
}
/* 티커 입력창: 평상시 테두리 + 포커스 테두리/글로우를 청록으로 */
.st-key-hero_search [data-testid="stTextInput"] input{
  border:1px solid #00704A !important;
}
.st-key-hero_search [data-testid="stTextInput"] input:focus{
  background:#101010 !important;
  border-color:#00704A !important;
  box-shadow:0 0 0 3px rgba(0,112,74,0.25) !important;
}
.st-key-hero_search [data-testid="stTextInputRootElement"]:focus-within{
  border-color:#00704A !important;
}
/* 키보드 포커스 아웃라인도 같은 계열로 */
.st-key-hero_search button:focus-visible,
.st-key-hero_search input:focus-visible{
  outline:2px solid #00704A !important;
  outline-offset:2px !important;
}
/* ── "스캔 실행" 버튼(통합 스캐너)도 스타벅스 그린 (#00704A) ─────────
 * 스코프: st.button(key="run_unified", type="primary") — .st-key-run_unified
 * 클래스는 이 버튼에만 붙음. 흰 글자 on #00704A = 6.15:1, 호버 #005C3D = 8.08:1 */
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"],
html body .stApp .st-key-run_unified.stButton button{
  background:#00704A !important;
  background-color:#00704A !important;
  background-image:none !important;
  color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;
  border:none !important;
}
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"] *,
html body .stApp .st-key-run_unified.stButton button *{
  color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;
  fill:#FFFFFF !important;
}
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"]:hover,
html body .stApp .st-key-run_unified.stButton button:hover{
  background:#005C3D !important;
  background-color:#005C3D !important;
  border-color:#005C3D !important;
  transform:none !important;
  box-shadow:none !important;
}

/* ── 종목 상세 화면 카드 (티커 검색 결과 전용, .v5d-*) ─────────────
 * 분석값은 그대로, 표시만 "카드 1장 = 주제 1개"로 단순화한다.
 * 색은 기존 언어 유지: 상승 #FF3B30 / 하락·경고 #2E7CF6 / 보조 #9CA3AF */
.v5d-card{background:#101010;border:1px solid rgba(255,255,255,0.08);border-radius:16px;
  padding:14px 16px;margin:0 0 10px;color:#FFFFFF;}
.v5d-card-risk{border-left:4px solid #2E7CF6;}
.v5d-title{display:flex;justify-content:space-between;align-items:baseline;gap:8px;
  font-size:13px;font-weight:700;color:#FFFFFF;margin:0 0 10px;}
.v5d-sub{font-size:11px;font-weight:600;color:#9CA3AF;white-space:nowrap;}
.v5d-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;}
.v5d-grid-2{grid-template-columns:repeat(2,1fr);}
.v5d-stat{background:#141414;border:1px solid rgba(255,255,255,0.06);border-radius:12px;
  padding:10px 12px;min-width:0;}
.v5d-label{font-size:11px;font-weight:600;color:#9CA3AF;margin:0 0 2px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.v5d-value{font-size:17px;font-weight:700;color:#FFFFFF;line-height:1.25;
  font-variant-numeric:tabular-nums;word-break:break-word;}
.v5d-note{font-size:11px;color:#9CA3AF;line-height:1.4;margin-top:2px;word-break:break-word;}
.v5d-up{color:#FF3B30 !important;}
.v5d-down{color:#2E7CF6 !important;}
.v5d-row{display:flex;gap:8px;align-items:flex-start;padding:7px 0;
  border-top:1px solid rgba(255,255,255,0.06);font-size:13px;line-height:1.45;color:#FFFFFF;}
.v5d-row:first-of-type{border-top:none;padding-top:0;}
.v5d-row strong{color:#FFFFFF;}
.v5d-row a{color:#FFFFFF;text-decoration:underline;}
.v5d-dot{width:8px;height:8px;border-radius:50%;flex-shrink:0;margin-top:5px;background:#9CA3AF;}
.v5d-dot-up{background:#FF3B30;}
.v5d-dot-down{background:#2E7CF6;}
.v5d-chips{display:flex;flex-wrap:wrap;gap:6px;}
.v5d-chip{background:#141414;border:1px solid rgba(255,255,255,0.10);border-radius:999px;
  padding:4px 10px;font-size:12px;font-weight:600;color:#FFFFFF;white-space:nowrap;}
.v5d-foot{font-size:11px;color:#9CA3AF;line-height:1.45;margin-top:8px;}
.v5d-bar{height:8px;background:rgba(255,255,255,0.08);border-radius:999px;overflow:hidden;}
.v5d-bar-fill{height:100%;border-radius:999px;}
/* 히어로(점수+요약) 카드 */
.v5d-hero-top{display:grid;grid-template-columns:150px 1fr;gap:16px;align-items:start;}
.v5d-score-num{font-size:44px;font-weight:700;line-height:1.05;color:#FFFFFF;
  letter-spacing:-0.03em;font-variant-numeric:tabular-nums;}
.v5d-score-num span{font-size:16px;font-weight:600;color:#9CA3AF;margin-left:2px;}
.v5d-hero .v5-stage{margin-top:6px !important;}
.v5d-hero-lines .v5-line{font-size:15px;margin:0 0 8px;}
.v5d-hero-lines .v5-caution{margin:0 0 4px;}
.v5d-hero .v5-scale{margin:20px 4px 24px;}
.v5d-hero .v5-guide{font-size:12px;margin:0;}
/* ── 트레이딩 카드 한 장 (포켓몬 카드처럼 핵심이 한 장에, .v5tc-*) ──
 * 테두리 색 = 돌파 단계(임박 금/준비 은/관찰 동/그 외 흑연), 등락 색 규칙과 분리 */
/* 상단 툴바(Share·별·메뉴)가 카드 위에 겹쳐 보이지 않게: 헤더에 불투명 배경 + 본문 상단 여백 */
[data-testid="stHeader"]{background:rgba(0,0,0,0.92)!important;backdrop-filter:blur(6px);}
[data-testid="stMainBlockContainer"]{padding-top:3.4rem!important;}
.v5tc-wrap{max-width:520px;margin:0 auto 14px;}
.v5tc{position:relative;border-radius:22px;padding:3px;overflow:hidden;
  background:linear-gradient(145deg,#6B7280,#2A2A2A 40%,#9CA3AF 70%,#1F1F1F);
  box-shadow:0 14px 34px rgba(0,0,0,0.55);}
.v5tc-gold{background:linear-gradient(145deg,#F6D365,#B8860B 35%,#FFE9A8 55%,#8A6508 80%,#F6D365);}
.v5tc-silver{background:linear-gradient(145deg,#E5E7EB,#8B95A5 35%,#F9FAFB 55%,#6B7280 80%,#E5E7EB);}
.v5tc-bronze{background:linear-gradient(145deg,#E0A370,#8C5A2B 35%,#F3C79B 55%,#6E441F 80%,#E0A370);}
.v5tc-inner{position:relative;border-radius:19px;padding:16px 18px 14px;color:#FFFFFF;
  background:radial-gradient(120% 90% at 15% 0%,#232323 0%,#121212 55%,#0A0A0A 100%);
  border:1px solid rgba(255,255,255,0.10);}
.v5tc-inner::after{content:"";position:absolute;inset:0;border-radius:19px;pointer-events:none;
  background:linear-gradient(115deg,transparent 30%,rgba(255,255,255,0.07) 45%,rgba(255,255,255,0.02) 55%,transparent 70%);}
.v5tc-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;}
.v5tc-name{min-width:0;}
.v5tc-ticker{font-size:34px;font-weight:800;line-height:1.05;letter-spacing:-0.02em;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.v5tc-company{font-size:13px;color:#9CA3AF;margin-top:2px;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis;}
.v5tc-hp{text-align:right;flex-shrink:0;}
.v5tc-hp-label{font-size:11px;font-weight:700;color:#9CA3AF;letter-spacing:0.06em;}
.v5tc-hp-num{font-size:36px;font-weight:800;line-height:1.05;font-variant-numeric:tabular-nums;}
.v5tc-hp-num span{font-size:15px;font-weight:700;color:#9CA3AF;margin-left:2px;}
.v5tc-stage{display:inline-block;margin-top:4px;padding:2px 10px;border-radius:999px;
  font-size:12px;font-weight:700;background:rgba(255,255,255,0.08);
  border:1px solid rgba(255,255,255,0.16);color:#FFFFFF;white-space:nowrap;}
.v5tc-art{position:relative;margin:14px 0 12px;border-radius:14px;padding:14px 16px 10px;
  border:1px solid rgba(255,255,255,0.14);overflow:hidden;
  background:linear-gradient(160deg,#1B2432 0%,#10151F 60%,#0B0F16 100%);}
.v5tc-art-top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;}
.v5tc-price{font-size:40px;font-weight:800;line-height:1.05;letter-spacing:-0.02em;
  font-variant-numeric:tabular-nums;}
.v5tc-pct{font-size:18px;font-weight:800;font-variant-numeric:tabular-nums;white-space:nowrap;}
.v5tc-art-sub{font-size:12px;color:#9CA3AF;margin-top:4px;line-height:1.5;}
.v5tc-spark{display:block;width:100%;height:56px;margin-top:8px;}
/* 배지는 절대배치 대신 가격 행 오른쪽에 흐름 배치 — 등락 글자와 겹치지 않게 */
.v5tc-badge{margin-left:auto;padding:4px 10px;border-radius:999px;
  font-size:12px;font-weight:800;background:rgba(0,0,0,0.55);
  border:1px solid rgba(255,255,255,0.22);color:#FFFFFF;white-space:nowrap;}
.v5tc-moves{border-top:1px solid rgba(255,255,255,0.10);}
.v5tc-move{display:flex;gap:10px;align-items:baseline;padding:8px 0;
  border-bottom:1px solid rgba(255,255,255,0.07);font-size:14px;line-height:1.4;}
.v5tc-move:last-child{border-bottom:none;}
.v5tc-move-tag{flex-shrink:0;width:64px;font-size:11px;font-weight:800;color:#9CA3AF;
  letter-spacing:0.04em;}
.v5tc-move-body{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.v5tc-move-body strong{color:#FFFFFF;}
.v5tc-warn{color:#FFD60A;}
.v5tc-stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:12px;}
.v5tc-stat{background:rgba(255,255,255,0.045);border:1px solid rgba(255,255,255,0.07);
  border-radius:12px;padding:8px 10px;min-width:0;}
.v5tc-stat .v5d-label{margin:0;}
.v5tc-stat-val{font-size:16px;font-weight:800;line-height:1.3;font-variant-numeric:tabular-nums;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.v5tc-foot{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 10px;margin-top:2px;
  font-size:11px;color:#9CA3AF;line-height:1.5;}
/* 눈금 라벨(관찰 45 등)이 아래 안내 문구와 겹치지 않게 스케일 아래 여백 확보 */
.v5tc .v5-scale{margin:18px 4px 38px;}
.v5tc .v5-tick-label{font-size:11px;}
@media (max-width:640px){
  .v5tc-inner{padding:14px 14px 12px;}
  .v5tc-ticker{font-size:28px;}
  .v5tc-hp-num{font-size:30px;}
  .v5tc-price{font-size:34px;}
  .v5tc-stats{grid-template-columns:repeat(2,1fr);}
  .v5tc-move{font-size:13px;}
  .v5tc-move-tag{width:56px;}
}
/* 상세 화면 접이식(세부 설명) — 카드와 같은 톤, 기본 접힘 */
.st-key-ticker_detail [data-testid="stExpander"]{margin:0 0 10px;}
.st-key-ticker_detail [data-testid="stExpander"] summary{font-size:13px;font-weight:600;color:#FFFFFF;}
.st-key-info_view{margin-top:4px;}
@media (max-width:640px){
  .v5d-card{padding:12px;}
  .v5d-grid{grid-template-columns:repeat(2,1fr);}
  .v5d-value{font-size:15px;}
  .v5d-hero-top{grid-template-columns:104px 1fr;gap:12px;}
  .v5d-score-num{font-size:34px;}
  .v5d-hero-lines .v5-line{font-size:14px;}
}
"""


BRIGHT_THEME_CSS = r"""
/* ════════════════════════════════════════════════════════════════
   BRIGHT HOLO — 밝고 화려한 최종 테마 (포켓몬 카드처럼 선명한 색감)
   · 배경: 크림/하늘/핑크 그라데이션, 카드: 흰색 + 컬러 그림자
   · 상승 #FF3B30 / 하락 #2E7CF6 유지 — 큰 글씨·채움·테두리는 원색 그대로,
     작은 글씨는 밝은 배경 대비 4.5:1을 위해 같은 계열 진한 톤(#D92D20/#1565D8)
   · 검색 카드·스캔 실행 버튼 스타벅스 틸 #00704A 유지
   · 섹터 히트맵 솔리드 타일 색상 규칙 무변경 (인라인 색상 그대로)
   ════════════════════════════════════════════════════════════════ */
:root{
  --m-bg:#FFF7E6; --m-card:#FFFFFF; --m-line:rgba(23,35,59,0.12); --m-line-2:rgba(23,35,59,0.08);
  --m-ink:#17233B; --m-sub:#33415E; --m-mute:#52607A;
  --m-accent:#FF3B30; --m-up:#D92D20; --m-down:#1565D8;
  --m-up-bg:rgba(255,59,48,0.10); --m-up-line:rgba(255,59,48,0.40);
  --m-down-bg:rgba(46,124,246,0.10); --m-down-line:rgba(46,124,246,0.40);
  --m-warn:#8A5A00; --m-warn-bg:rgba(255,203,5,0.18); --m-warn-line:rgba(184,134,11,0.45);
  --m-info:#17233B; --m-info-bg:rgba(46,124,246,0.10); --m-info-line:rgba(46,124,246,0.35);
  --pm-bg:#FFF7E6; --pm-surface:#FFFFFF; --pm-surface-soft:#FFFDF7;
  --pm-text:#17233B; --pm-text-2:#52607A; --pm-text-3:#52607A;
  --pm-border:rgba(23,35,59,0.12);
}
html,body,[data-testid="stAppViewContainer"],.stApp{
  background:linear-gradient(160deg,#FFF3D6 0%,#E8F4FF 42%,#FFEAF3 78%,#FFF7E6 100%) !important;
  background-attachment:fixed !important;color:#17233B !important;}
[data-testid="stHeader"]{background:rgba(255,255,255,0.88) !important;backdrop-filter:blur(8px);}
[data-testid="stToolbar"],[data-testid="stToolbar"] *,[data-testid="stHeader"] button,
[data-testid="stHeader"] button *,[data-testid="stSidebarCollapseButton"] *,
[data-testid="stExpandSidebarButton"] *{color:#17233B !important;fill:#17233B !important;opacity:1 !important;}
[data-testid="stSidebar"]{background:linear-gradient(180deg,#FFFFFF,#FFF3D6) !important;
  border-right:1px solid rgba(23,35,59,0.12) !important;}
[data-testid="stSidebar"] :is(label,p,span,h1,h2,h3,li,small,a,div){color:#17233B !important;}
body,.stApp,h1,h2,h3,h4{color:#17233B !important;}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{color:#52607A !important;}
.stMarkdown p,.stMarkdown span,.stMarkdown li{color:#17233B;}
[data-testid="stWidgetLabel"],[data-testid="stWidgetLabel"] *,label{color:#17233B !important;}
/* 인라인 하드코딩 흰/회색 글자 → 밝은 배경용 잉크 (히트맵 타일 내부 제외) */
[style*="color:#FFFFFF"]:not(.sector-cell):not(.sector-cell *),
[style*="color: #FFFFFF"]:not(.sector-cell):not(.sector-cell *),
[style*="color:#fff"]:not(.sector-cell):not(.sector-cell *){color:#17233B !important;}
[style*="color:#9CA3AF"]:not(.sector-cell):not(.sector-cell *),
[style*="color: #9CA3AF"]:not(.sector-cell):not(.sector-cell *){color:#52607A !important;}

/* 상단 헤더: 노랑→핑크→하늘 그라데이션 배너 */
.app-header{background:linear-gradient(100deg,#FFCB05 0%,#FF9F1C 38%,#FF6B9D 72%,#4CC9F0 100%) !important;
  border:2px solid rgba(23,35,59,0.85) !important;border-radius:18px !important;
  box-shadow:0 8px 22px rgba(255,159,28,0.35) !important;}
.app-header h1{color:#17233B !important;}
.app-header p{color:#33415E !important;font-weight:600 !important;}

/* 공통 카드: 흰 면 + 컬러 그림자 */
.glass-card,.metric-card,.news-card,.social-card,.alert-banner,.scan-header,.v5-summary,.v5-hm-card,
.v5d-card,.status-item,[data-testid="stExpander"] details{
  background:rgba(255,255,255,0.94) !important;border:1px solid rgba(23,35,59,0.12) !important;
  border-radius:16px !important;box-shadow:0 6px 18px rgba(76,201,240,0.18) !important;color:#17233B !important;}
.metric-card:hover,.news-card:hover,.glass-card:hover,.social-card:hover{
  border-color:rgba(255,159,28,0.65) !important;box-shadow:0 10px 24px rgba(255,159,28,0.28) !important;}
.v5-line,.section-title{color:#17233B !important;}
.v5-guide,.metric-label,.news-meta,.status-text{color:#52607A !important;}
.metric-value{color:#17233B !important;}
.news-title,.news-link{color:#17233B !important;}
.section-header{border-bottom:2px solid rgba(255,203,5,0.85) !important;}
.liquid-icon,.section-icon{background:linear-gradient(145deg,#FFCB05,#FF9F1C) !important;
  border:1px solid rgba(23,35,59,0.25) !important;box-shadow:0 4px 10px rgba(255,159,28,0.35) !important;}
.liquid-icon svg,.section-icon svg{stroke:#17233B !important;}
.liquid-icon-outline{background:#FFFFFF !important;border:1px solid rgba(23,35,59,0.18) !important;}
.liquid-icon-outline svg{stroke:#17233B !important;}

/* 상승/하락: 작은 글씨는 진한 톤으로 대비 확보, 채움·테두리는 원색 */
.metric-delta.up,.metric-value.up,.delta-up,.v5d-up{color:#D92D20 !important;}
.metric-delta.down,.metric-value.down,.delta-down,.v5d-down{color:#1565D8 !important;}
.pos-card,.social-bull{border-left:4px solid #FF3B30 !important;}
.neg-card,.social-bear{border-left:4px solid #2E7CF6 !important;}
.sent-pos,.bull-badge{background:rgba(255,59,48,0.12) !important;color:#C81E1E !important;border-color:rgba(255,59,48,0.45) !important;}
.sent-neg,.bear-badge{background:rgba(46,124,246,0.12) !important;color:#0B4EA2 !important;border-color:rgba(46,124,246,0.45) !important;}
.sent-neu{background:rgba(255,203,5,0.20) !important;color:#7C4A03 !important;border-color:rgba(184,134,11,0.45) !important;}

/* 점수 히어로/스케일 */
.v5-score{background:linear-gradient(150deg,#FFFFFF,#FFF3D6) !important;
  border:2px solid #FFCB05 !important;box-shadow:0 8px 22px rgba(255,203,5,0.35) !important;color:#17233B !important;}
.v5-score-num{color:#17233B !important;}
.v5-score-unit{color:#52607A !important;}
.v5-stage{background:linear-gradient(90deg,#FFCB05,#FF9F1C) !important;color:#17233B !important;
  border:1px solid rgba(23,35,59,0.35) !important;}
.v5-scale{background:rgba(23,35,59,0.12) !important;}
.v5-scale-fill{background:linear-gradient(90deg,#FF9F1C,#FF3B30) !important;}
.v5-tick{background:rgba(23,35,59,0.45) !important;}
.v5-tick-label{color:#52607A !important;}
.v5-caution,.alert-banner{background:#FFF3D6 !important;border:1px solid rgba(184,134,11,0.55) !important;
  border-left:4px solid #FF9F1C !important;color:#7C4A03 !important;}

/* 세그먼트: 흰 트랙 + 노랑 선택 필 */
[data-testid="stSegmentedControl"] > div{
  background:rgba(255,255,255,0.92) !important;border:1px solid rgba(23,35,59,0.16) !important;
  border-radius:999px !important;padding:4px !important;box-shadow:0 4px 14px rgba(76,201,240,0.20) !important;}
[data-testid="stSegmentedControl"] button{border-radius:999px !important;color:#52607A !important;
  font-weight:700 !important;border:none !important;background:transparent !important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"]{
  background:linear-gradient(90deg,#FFCB05,#FF9F1C) !important;color:#17233B !important;
  box-shadow:0 3px 10px rgba(255,159,28,0.45) !important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"] *,
[data-testid="stSegmentedControl"] button[aria-pressed="true"] *,
[data-testid="stSegmentedControl"] button[aria-selected="true"] *{
  color:#17233B !important;-webkit-text-fill-color:#17233B !important;}

/* 버튼: 선명한 블루 그라데이션 + 흰 글자 (검색/스캔 틸 버튼은 아래에서 재확정) */
html body .stApp .stButton button,html body .stApp [data-testid="stButton"] button,
html body .stApp [data-testid="stDownloadButton"] button,
html body .stApp [data-testid="stBaseButton-secondary"],
html body .stApp [data-testid="stBaseButton-primary"],
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"]{
  background:linear-gradient(90deg,#1565D8,#0B4EA2) !important;color:#FFFFFF !important;
  border:none !important;border-radius:999px !important;min-height:44px !important;
  font-weight:700 !important;box-shadow:0 6px 16px rgba(21,101,216,0.35) !important;}
html body .stApp .stButton button p,html body .stApp [data-testid="stBaseButton-secondary"] p,
html body .stApp [data-testid="stBaseButton-primary"] p,
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"] p{color:#FFFFFF !important;}
/* 즐겨찾기 칩 */
.st-key-hero_search [data-testid="stPills"] button{background:#FFFFFF !important;color:#17233B !important;
  border:1px solid rgba(23,35,59,0.20) !important;border-radius:999px !important;min-height:36px !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"],
.st-key-hero_search [data-testid="stPills"] button[aria-pressed="true"]{
  background:linear-gradient(90deg,#FFCB05,#FF9F1C) !important;color:#17233B !important;border-color:#FF9F1C !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"] *{color:#17233B !important;}

/* 입력창·선택·팝오버 */
[data-testid="stTextInput"] input,[data-testid="stNumberInput"] input,
[data-baseweb="input"] input,[data-baseweb="textarea"] textarea{
  background:#FFFFFF !important;color:#17233B !important;-webkit-text-fill-color:#17233B !important;
  border:1px solid rgba(23,35,59,0.22) !important;border-radius:12px !important;caret-color:#17233B !important;}
[data-testid="stTextInput"] input:focus{background:#FFFFFF !important;border-color:#2E7CF6 !important;
  box-shadow:0 0 0 3px rgba(46,124,246,0.30) !important;}
[data-baseweb="select"] > div,[data-baseweb="popover"],[data-baseweb="menu"],ul[role="listbox"]{
  background:#FFFFFF !important;color:#17233B !important;border-color:rgba(23,35,59,0.18) !important;}
[data-baseweb="menu"] li:hover,ul[role="listbox"] li:hover{background:#FFF3D6 !important;}
[data-baseweb="tag"]{background:#FFEAF3 !important;border:1px solid rgba(255,107,157,0.55) !important;}
[data-baseweb="tag"] *{color:#17233B !important;-webkit-text-fill-color:#17233B !important;}
[data-testid="stFileUploaderDropzone"]{background:#FFFFFF !important;border:1px dashed #FF9F1C !important;}
[data-testid="stFileUploaderDropzone"] *{color:#17233B !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] summary *{color:#17233B !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] details[open] summary{background:#FFF3D6 !important;}
[data-testid="stAlert"],[data-testid="stAlert"] [data-testid="stAlertContainer"]{
  background:#FFF3D6 !important;border:1px solid rgba(184,134,11,0.50) !important;}
[data-testid="stAlert"] *{color:#7C4A03 !important;}
[data-testid="stCheckbox"] svg,label[data-baseweb="checkbox"] svg{color:#17233B !important;fill:#17233B !important;}
[data-testid="stDataFrame"],[data-testid="stTable"]{background:#FFFFFF !important;border-radius:12px !important;}
.stTabs [data-baseweb="tab-highlight"]{background:#FF9F1C !important;}
.stTabs [aria-selected="true"]{color:#17233B !important;font-weight:700 !important;}
button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid #1565D8;outline-offset:2px;}

/* 검색 카드·스캔 실행: 스타벅스 틸 #00704A 유지 (밝은 테마 위에서도 동일) */
html body .stApp .st-key-hero_search [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stBaseButton-primaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button,
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"],
html body .stApp .st-key-run_unified.stButton button{
  background:#00704A !important;background-color:#00704A !important;background-image:none !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;border:none !important;
  box-shadow:0 6px 16px rgba(0,112,74,0.35) !important;}
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button *,
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"] *{
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;fill:#FFFFFF !important;}
.st-key-hero_search [data-testid="stTextInput"] input{border:2px solid #00704A !important;background:#FFFFFF !important;}
.st-key-hero_search [data-testid="stTextInput"] input:focus{background:#FFFFFF !important;
  border-color:#00704A !important;box-shadow:0 0 0 3px rgba(0,112,74,0.30) !important;}

/* 종목 상세 카드 (.v5d-*) */
.v5d-card{color:#17233B !important;}
.v5d-title,.v5d-value,.v5d-row,.v5d-row strong,.v5d-score-num{color:#17233B !important;}
.v5d-sub,.v5d-label,.v5d-note,.v5d-foot{color:#52607A !important;}
.v5d-stat{background:linear-gradient(150deg,#FFFFFF,#E8F4FF) !important;
  border:1px solid rgba(76,201,240,0.45) !important;}
.v5d-row{border-top:1px solid rgba(23,35,59,0.08) !important;}
.v5d-row a{color:#0B4EA2 !important;}
.v5d-chip{background:#FFF3D6 !important;border:1px solid rgba(255,159,28,0.55) !important;color:#17233B !important;}
.v5d-bar{background:rgba(23,35,59,0.12) !important;}
.st-key-ticker_detail [data-testid="stExpander"] summary{color:#17233B !important;}
.ai-result{background:#FFFFFF !important;border:1px solid rgba(76,201,240,0.50) !important;
  box-shadow:0 6px 18px rgba(76,201,240,0.18) !important;}
.ai-result,.ai-result *{color:#17233B !important;}

/* 통합 스캐너 행 (.ur-*) — 변수 재정의로 대부분 전환, 등급 배지만 선명하게 */
.ur{color:#17233B !important;}
.g-A{background:linear-gradient(90deg,#FFCB05,#FF9F1C) !important;color:#17233B !important;border-color:#FF9F1C !important;}
.g-B{background:rgba(46,124,246,0.14) !important;color:#0B4EA2 !important;border-color:rgba(46,124,246,0.50) !important;}
.g-C{background:rgba(255,203,5,0.22) !important;color:#7C4A03 !important;border-color:rgba(184,134,11,0.50) !important;}
.g-N{background:#E8EDF5 !important;color:#52607A !important;}
.ur-c{background:#E8F4FF !important;color:#33415E !important;}
.ur-cw{background:rgba(255,203,5,0.22) !important;color:#7C4A03 !important;border-color:rgba(184,134,11,0.50) !important;}
.ur-bar{background:rgba(23,35,59,0.12) !important;}
.ur-bar i{background:linear-gradient(90deg,#FF9F1C,#FF3B30) !important;}

/* 섹터 히트맵: 타일 솔리드 색상은 인라인 그대로, 카드 껍데기만 밝게 */
.sector-cell{border-radius:16px !important;box-shadow:0 5px 14px rgba(23,35,59,0.18) !important;}
.legend-title,.legend-item{color:#33415E !important;}

/* ── 트레이딩 카드: 밝은 홀로 카드 ───────────────────────────── */
.v5tc{padding:4px;border-radius:24px;
  background:linear-gradient(145deg,#FFCB05,#FF6B9D 30%,#4CC9F0 55%,#80ED99 78%,#FFCB05);
  box-shadow:0 16px 36px rgba(255,107,157,0.35),0 6px 18px rgba(76,201,240,0.30);}
.v5tc-gold{background:linear-gradient(145deg,#FFE873,#FFB703 30%,#FFF3B0 52%,#FB8500 78%,#FFE873);
  box-shadow:0 16px 38px rgba(255,183,3,0.50),0 6px 18px rgba(251,133,0,0.35);}
.v5tc-silver{background:linear-gradient(145deg,#F8FAFC,#B8C6DB 30%,#FFFFFF 52%,#8ECAE6 78%,#F8FAFC);
  box-shadow:0 16px 36px rgba(142,202,230,0.50);}
.v5tc-bronze{background:linear-gradient(145deg,#FFC49B,#E07A3E 30%,#FFE5D4 52%,#B85C1E 78%,#FFC49B);
  box-shadow:0 16px 36px rgba(224,122,62,0.45);}
.v5tc-inner{border-radius:20px;color:#17233B;
  background:radial-gradient(120% 90% at 15% 0%,#FFF8E1 0%,#FFFFFF 45%,#E8F4FF 100%);
  border:1px solid rgba(255,255,255,0.85);}
.v5tc-inner::after{background:linear-gradient(115deg,transparent 25%,rgba(255,203,5,0.20) 40%,
  rgba(255,107,157,0.16) 50%,rgba(76,201,240,0.20) 60%,transparent 75%);}
.v5tc-ticker,.v5tc-hp-num,.v5tc-price{color:#17233B;}
.v5tc-company,.v5tc-hp-label,.v5tc-hp-num span{color:#52607A;}
.v5tc-stage{background:linear-gradient(90deg,#FFCB05,#FF9F1C);color:#17233B;
  border:1px solid rgba(23,35,59,0.35);box-shadow:0 3px 8px rgba(255,159,28,0.40);}
/* 일러스트 창: 하늘→핑크→노랑 그라데이션 (포켓몬 카드 일러스트 느낌) */
.v5tc-art{border:2px solid rgba(23,35,59,0.75);
  background:linear-gradient(160deg,#BDEBFF 0%,#E8F9FF 38%,#FFEAF3 72%,#FFF3D6 100%);
  box-shadow:inset 0 2px 10px rgba(255,255,255,0.85);}
.v5tc-pct.v5d-up{color:#FF3B30 !important;text-shadow:0 1px 0 rgba(255,255,255,0.9);}
.v5tc-pct.v5d-down{color:#2E7CF6 !important;text-shadow:0 1px 0 rgba(255,255,255,0.9);}
.v5tc-art-sub{color:#33415E;font-weight:600;}
.v5tc-badge{background:#17233B;color:#FFCB05;border:1px solid #17233B;
  box-shadow:0 4px 10px rgba(23,35,59,0.30);}
.v5tc-moves{border-top:1px solid rgba(23,35,59,0.12);}
.v5tc-move{border-bottom:1px solid rgba(23,35,59,0.08);color:#17233B;}
.v5tc-move-tag{color:#52607A;}
.v5tc-move-body strong{color:#17233B;}
.v5tc-warn{color:#8A5A00;font-weight:700;}
.v5tc-stat{background:rgba(255,255,255,0.82);border:1px solid rgba(76,201,240,0.50);
  box-shadow:0 3px 8px rgba(76,201,240,0.18);}
.v5tc-stat-val{color:#17233B;}
.v5tc-foot{color:#52607A;}
.v5tc .v5-scale{background:rgba(23,35,59,0.14) !important;}
.v5tc .v5-tick-label{color:#52607A !important;}
"""


GAME_THEME_CSS = r"""
@import url('https://fonts.googleapis.com/css2?family=Jua&family=Noto+Sans+KR:wght@500;700;900&display=swap');
/* ════════════════════════════════════════════════════════════════
   GAME REWARD — 리워드 게임 앱 스타일 최종 테마 (2026-12-19 전면 개편)
   · 참고: 어두운 네이비/차콜 배경, 골드 테두리 둥근 카드, 밝은 초록
     그라데이션 메인 카드·CTA, 노란 큰 볼드 숫자, 검은 알약 배지/진행바,
     통통한 게임 UI (Jua 디스플레이 폰트 + 굵은 글자 + 입체 그림자)
   · 상승 #FF3B30 / 하락 #2E7CF6 한국식 관례 유지 — 초록은 배경·버튼·
     강조에만 쓰고 상승 표시를 초록으로 바꾸지 않는다
   · 섹터 히트맵 솔리드 타일 색상 규칙 무변경 (인라인 색상 그대로)
   · 종목 상세 포켓몬카드 구조(점수=HP·등급 테두리·스파크라인·스탯 셀) 유지
   ════════════════════════════════════════════════════════════════ */
:root{
  --m-bg:#16262E; --m-card:#2B3F49; --m-line:rgba(242,193,78,0.45); --m-line-2:rgba(255,255,255,0.10);
  --m-ink:#FFFFFF; --m-sub:#C7D8DF; --m-mute:#93ADB8;
  --m-accent:#FFD83D; --m-up:#FF3B30; --m-down:#2E7CF6;
  --m-up-bg:rgba(255,59,48,0.16); --m-up-line:rgba(255,59,48,0.55);
  --m-down-bg:rgba(46,124,246,0.18); --m-down-line:rgba(46,124,246,0.60);
  --m-warn:#FFD83D; --m-warn-bg:rgba(255,216,61,0.12); --m-warn-line:rgba(242,193,78,0.55);
  --m-info:#FFFFFF; --m-info-bg:rgba(255,255,255,0.08); --m-info-line:rgba(255,255,255,0.18);
  --pm-bg:#16262E; --pm-surface:#2B3F49; --pm-surface-soft:#334A56;
  --pm-text:#FFFFFF; --pm-text-2:#C7D8DF; --pm-text-3:#93ADB8;
  --pm-border:rgba(242,193,78,0.45);
  --g-gold:#F2C14E; --g-gold-2:#D9A441; --g-yellow:#FFD83D;
  --g-green-1:#35A37C; --g-green-2:#176B4F; --g-green-dark:#0B4A36;
  --g-card-1:#334A56; --g-card-2:#243842; --g-pill:#122129;
  --font-body:"Noto Sans KR","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
  --font-display:"Jua","Noto Sans KR","Apple SD Gothic Neo",sans-serif;
  --radius-card:22px; --radius-card-sm:16px; --radius-pill:999px;
}
html,body,[data-testid="stAppViewContainer"],.stApp{
  background:
    radial-gradient(90% 55% at 85% -5%,rgba(53,163,124,0.16) 0%,transparent 55%),
    radial-gradient(70% 45% at 0% 8%,rgba(242,193,78,0.12) 0%,transparent 55%),
    linear-gradient(180deg,#1C303A 0%,#16262E 45%,#122129 100%) !important;
  background-attachment:fixed !important;color:#FFFFFF !important;
  font-family:var(--font-body) !important;}
[data-testid="stHeader"]{background:rgba(18,33,41,0.94) !important;backdrop-filter:blur(8px);
  border-bottom:2px solid rgba(242,193,78,0.35) !important;}
[data-testid="stToolbar"],[data-testid="stToolbar"] *,[data-testid="stHeader"] button,
[data-testid="stHeader"] button *,[data-testid="stSidebarCollapseButton"] *,
[data-testid="stExpandSidebarButton"] *{color:#FFFFFF !important;fill:#FFFFFF !important;opacity:1 !important;}
[data-testid="stSidebar"]{background:linear-gradient(180deg,#1C303A,#122129) !important;
  border-right:2px solid rgba(242,193,78,0.40) !important;}
[data-testid="stSidebar"] :is(label,p,span,h1,h2,h3,li,small,a,div){color:#FFFFFF !important;}
body,.stApp{color:#FFFFFF !important;}
h1,h2,h3,h4{color:#FFFFFF !important;font-family:var(--font-display) !important;
  font-weight:400 !important;letter-spacing:0.01em !important;
  text-shadow:0 2px 0 rgba(0,0,0,0.35);}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{color:#93ADB8 !important;}
.stMarkdown p,.stMarkdown span,.stMarkdown li{color:#FFFFFF;}
[data-testid="stWidgetLabel"],[data-testid="stWidgetLabel"] *,label{color:#FFFFFF !important;font-weight:700 !important;}
/* 인라인 하드코딩 밝은 배경용 글자 → 어두운 배경용 (히트맵 타일 내부 제외) */
[style*="color:#17233B"]:not(.sector-cell):not(.sector-cell *),
[style*="color: #17233B"]:not(.sector-cell):not(.sector-cell *){color:#FFFFFF !important;}
[style*="color:#52607A"]:not(.sector-cell):not(.sector-cell *),
[style*="color:#33415E"]:not(.sector-cell):not(.sector-cell *){color:#C7D8DF !important;}
[style*="color:#9CA3AF"]:not(.sector-cell):not(.sector-cell *),
[style*="color:#9ca3af"]:not(.sector-cell):not(.sector-cell *){color:#93ADB8 !important;}

/* 상단 헤더: 밝은 초록 그라데이션 메인 카드 (잔액 카드 느낌) */
.app-header{background:linear-gradient(135deg,#35A37C 0%,#1E7F5F 55%,#125C43 100%) !important;
  border:3px solid var(--g-gold) !important;border-radius:26px !important;
  box-shadow:0 8px 0 rgba(0,0,0,0.35),0 18px 34px rgba(30,127,95,0.35),
    inset 0 2px 0 rgba(255,255,255,0.45) !important;padding:1.1rem 1.3rem !important;}
.app-header::before,.app-header::after{display:none !important;}
.app-header h1{color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  font-family:var(--font-display) !important;font-size:clamp(1.35rem,5.5vw,1.9rem) !important;
  line-height:1.15 !important;margin-bottom:6px !important;
  text-shadow:0 2px 0 rgba(6,80,45,0.55),0 4px 10px rgba(6,80,45,0.35) !important;}
.app-header p{color:#FFFFFF !important;font-weight:700 !important;font-size:0.85rem !important;
  background:var(--g-pill);display:inline-block;padding:4px 14px;border-radius:999px;
  box-shadow:inset 0 2px 5px rgba(0,0,0,0.55);max-width:100%;overflow-wrap:anywhere;}

/* 공통 카드: 어두운 슬레이트 + 골드 테두리 + 입체 그림자 */
.glass-card,.metric-card,.news-card,.social-card,.alert-banner,.scan-header,.v5-summary,.v5-hm-card,
.v5d-card,.status-item,.sentiment-bar-wrap,[data-testid="stForm"],[data-testid="stExpander"] details{
  background:linear-gradient(180deg,var(--g-card-1),var(--g-card-2)) !important;
  border:2px solid rgba(242,193,78,0.50) !important;border-radius:22px !important;
  box-shadow:0 6px 0 rgba(0,0,0,0.32),0 14px 26px rgba(0,0,0,0.35),
    inset 0 1px 0 rgba(255,255,255,0.14) !important;color:#FFFFFF !important;}
.metric-card:hover,.news-card:hover,.glass-card:hover,.social-card:hover{
  border-color:var(--g-yellow) !important;
  box-shadow:0 6px 0 rgba(0,0,0,0.32),0 16px 30px rgba(242,193,78,0.22),
    inset 0 1px 0 rgba(255,255,255,0.16) !important;}
.v5-line,.section-title{color:#FFFFFF !important;}
.section-title{font-family:var(--font-display) !important;font-size:1.15rem !important;
  text-shadow:0 2px 0 rgba(0,0,0,0.35);}
.v5-guide,.metric-label,.news-meta,.status-text{color:#93ADB8 !important;font-weight:700 !important;}
.metric-value{color:var(--g-yellow) !important;font-family:var(--font-display) !important;
  font-weight:400 !important;text-shadow:0 2px 0 rgba(0,0,0,0.40);}
.news-title,.news-link{color:#FFFFFF !important;font-weight:700 !important;}
.section-header{border-bottom:3px solid rgba(242,193,78,0.55) !important;}
/* 코인 느낌 아이콘 */
.liquid-icon,.section-icon{background:radial-gradient(circle at 35% 30%,#FFE873,#F2C14E 60%,#D9A441) !important;
  border:2px solid #8A6508 !important;border-radius:50% !important;
  box-shadow:0 3px 0 rgba(0,0,0,0.35),inset 0 2px 3px rgba(255,255,255,0.65) !important;}
.liquid-icon svg,.section-icon svg{stroke:#5C4300 !important;}
.liquid-icon-outline{background:var(--g-pill) !important;border:2px solid rgba(242,193,78,0.55) !important;
  border-radius:50% !important;}
.liquid-icon-outline svg{stroke:var(--g-yellow) !important;}

/* 상승/하락: 한국식 관례 유지 (상승 빨강 / 하락 파랑) */
.metric-delta.up,.metric-value.up,.delta-up,.v5d-up{color:#FF3B30 !important;}
.metric-delta.down,.metric-value.down,.delta-down,.v5d-down{color:#2E7CF6 !important;}
.metric-delta{font-weight:900 !important;}
.pos-card,.social-bull{border-left:6px solid #FF3B30 !important;}
.neg-card,.social-bear{border-left:6px solid #2E7CF6 !important;}
.sent-pos,.bull-badge{background:rgba(255,59,48,0.18) !important;color:#FF6B61 !important;
  border:2px solid rgba(255,59,48,0.60) !important;border-radius:999px !important;font-weight:900 !important;}
.sent-neg,.bear-badge{background:rgba(46,124,246,0.20) !important;color:#6FA8FF !important;
  border:2px solid rgba(46,124,246,0.65) !important;border-radius:999px !important;font-weight:900 !important;}
.sent-neu{background:rgba(255,216,61,0.14) !important;color:var(--g-yellow) !important;
  border:2px solid rgba(242,193,78,0.60) !important;border-radius:999px !important;font-weight:900 !important;}
.sentiment-badge,.impact-badge,.platform-badge,.signal-chip{border-radius:999px !important;font-weight:900 !important;}

/* 점수 히어로: 초록 메인 카드 + 큰 흰 숫자 + 검은 알약 진행바 */
.v5-score{background:linear-gradient(150deg,#35A37C 0%,#1E7F5F 55%,#125C43 100%) !important;
  border:3px solid var(--g-gold) !important;border-radius:26px !important;
  box-shadow:0 8px 0 rgba(0,0,0,0.35),0 18px 34px rgba(30,127,95,0.35),
    inset 0 2px 0 rgba(255,255,255,0.45) !important;color:#FFFFFF !important;padding:18px 20px 10px !important;}
.v5-score-num{color:#FFFFFF !important;font-family:var(--font-display) !important;font-weight:400 !important;
  text-shadow:0 3px 0 rgba(6,80,45,0.55),0 6px 14px rgba(6,80,45,0.35);}
.v5-score-unit{color:#D8F0E4 !important;font-weight:900 !important;}
.v5-stage{background:linear-gradient(180deg,#FFE873,#FFC93D) !important;color:#4A3500 !important;
  border:2px solid #8A6508 !important;border-radius:999px !important;font-weight:900 !important;
  box-shadow:0 3px 0 rgba(0,0,0,0.35),inset 0 1px 0 rgba(255,255,255,0.70) !important;}
.v5-scale{background:var(--g-pill) !important;height:16px !important;border-radius:999px !important;
  box-shadow:inset 0 3px 6px rgba(0,0,0,0.65);overflow:visible;}
.v5-scale-fill{background:linear-gradient(90deg,#FFD83D,#35A37C) !important;border-radius:999px !important;
  box-shadow:inset 0 2px 0 rgba(255,255,255,0.55);}
.v5-tick{background:rgba(255,255,255,0.75) !important;}
.v5-tick-label{color:#D8F0E4 !important;font-weight:700 !important;}
.v5-caution,.alert-banner{background:linear-gradient(180deg,#3A3423,#2E2A1C) !important;
  border:2px solid rgba(242,193,78,0.65) !important;border-left:8px solid var(--g-yellow) !important;
  border-radius:20px !important;color:#FFE9A8 !important;font-weight:700 !important;}
.alert-title{color:var(--g-yellow) !important;font-family:var(--font-display) !important;}

/* 세그먼트/상단 내비: 하단 탭바 느낌 검은 알약 트랙 + 초록 선택 */
[data-testid="stSegmentedControl"] > div{
  background:var(--g-pill) !important;border:2px solid rgba(242,193,78,0.45) !important;
  border-radius:999px !important;padding:5px !important;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.60),0 5px 0 rgba(0,0,0,0.30) !important;}
[data-testid="stSegmentedControl"] button{border-radius:999px !important;color:#93ADB8 !important;
  font-weight:900 !important;border:none !important;background:transparent !important;
  font-family:var(--font-display) !important;font-size:1rem !important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"]{
  background:linear-gradient(180deg,#35A37C,#176B4F) !important;color:#FFFFFF !important;
  box-shadow:0 4px 0 var(--g-green-dark),inset 0 2px 0 rgba(255,255,255,0.50) !important;
  text-shadow:0 1px 0 rgba(6,80,45,0.55);}
[data-testid="stSegmentedControl"] button[aria-checked="true"] *,
[data-testid="stSegmentedControl"] button[aria-pressed="true"] *,
[data-testid="stSegmentedControl"] button[aria-selected="true"] *{
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;}
.st-key-topnav{background:transparent !important;border-bottom:none !important;}
.stTabs [data-baseweb="tab-highlight"]{background:var(--g-yellow) !important;height:4px !important;border-radius:999px;}
.stTabs [data-baseweb="tab"]{font-family:var(--font-display) !important;font-size:1rem !important;color:#93ADB8 !important;}
.stTabs [aria-selected="true"]{color:var(--g-yellow) !important;}

/* 버튼: 초록 CTA (주요) / 검은 알약+골드 테두리 (보조) */
html body .stApp .stButton button,html body .stApp [data-testid="stButton"] button,
html body .stApp [data-testid="stDownloadButton"] button,
html body .stApp [data-testid="stBaseButton-secondary"],
html body .stApp [data-testid="stBaseButton-primary"],
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"]{
  border-radius:18px !important;min-height:48px !important;
  font-family:var(--font-display) !important;font-size:1.05rem !important;font-weight:400 !important;}
html body .stApp [data-testid="stBaseButton-primary"],
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"],
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp [data-testid="stFormSubmitButton"] button{
  background:linear-gradient(180deg,#35A37C,#176B4F) !important;color:#FFFFFF !important;
  border:2px solid #0B4A36 !important;
  box-shadow:0 5px 0 var(--g-green-dark),0 12px 22px rgba(30,127,95,0.35),
    inset 0 2px 0 rgba(255,255,255,0.50) !important;
  text-shadow:0 1px 0 rgba(6,80,45,0.55);}
html body .stApp [data-testid="stBaseButton-secondary"],
html body .stApp [data-testid="stDownloadButton"] button{
  background:linear-gradient(180deg,#334A56,#243842) !important;color:#FFFFFF !important;
  border:2px solid rgba(242,193,78,0.55) !important;
  box-shadow:0 5px 0 rgba(0,0,0,0.40),inset 0 1px 0 rgba(255,255,255,0.16) !important;}
html body .stApp .stButton button:active,
html body .stApp [data-testid="stBaseButton-primary"]:active,
html body .stApp [data-testid="stBaseButton-secondary"]:active{
  transform:translateY(3px);box-shadow:0 2px 0 rgba(0,0,0,0.40) !important;}
html body .stApp .stButton button p,html body .stApp [data-testid="stBaseButton-secondary"] p,
html body .stApp [data-testid="stBaseButton-primary"] p,
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"] p,
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"] p{color:#FFFFFF !important;}
html body .stApp .stButton button:disabled{opacity:0.45 !important;}
/* 검색 실행·스캔 실행: 밝은 초록 CTA로 통일 (전부 빨강 금지 규칙 유지) */
html body .stApp .st-key-hero_search [data-testid="stBaseButton-secondaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stBaseButton-primaryFormSubmit"],
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button,
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"],
html body .stApp .st-key-run_unified.stButton button{
  background:linear-gradient(180deg,#35A37C,#176B4F) !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  border:2px solid #0B4A36 !important;border-radius:18px !important;
  box-shadow:0 5px 0 var(--g-green-dark),0 12px 22px rgba(30,127,95,0.40),
    inset 0 2px 0 rgba(255,255,255,0.50) !important;}
html body .stApp .st-key-hero_search [data-testid="stFormSubmitButton"] button *,
html body .stApp .st-key-run_unified [data-testid="stBaseButton-primary"] *{
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;fill:#FFFFFF !important;}
/* 즐겨찾기 칩 */
.st-key-hero_search [data-testid="stPills"] button{background:var(--g-pill) !important;color:#FFFFFF !important;
  border:2px solid rgba(242,193,78,0.55) !important;border-radius:999px !important;min-height:38px !important;
  font-weight:900 !important;box-shadow:0 3px 0 rgba(0,0,0,0.40) !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"],
.st-key-hero_search [data-testid="stPills"] button[aria-pressed="true"]{
  background:linear-gradient(180deg,#FFE873,#FFC93D) !important;color:#4A3500 !important;
  border-color:#8A6508 !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"] *{color:#4A3500 !important;}
[class*="st-key-fav_ticker_"] button,[class*="st-key-fav_action_"] button{
  background:linear-gradient(180deg,#334A56,#243842) !important;
  border:2px solid rgba(242,193,78,0.50) !important;border-radius:16px !important;color:#FFFFFF !important;
  box-shadow:0 4px 0 rgba(0,0,0,0.40) !important;font-weight:900 !important;}

/* 입력창·선택·팝오버: 검은 알약 + 골드 테두리 + 흰 글자
 * ⚠️ 2026-12-19 폰 실화면 버그: 입력창이 흰 배경인데 글자만 흰색이라 안 보임.
 * 원인: Streamlit이 그리는 입력 껍데기(stTextInputRootElement / baseweb input
 * 컨테이너) 배경이 앞 레이어·기본 테마의 흰색으로 남고, 안쪽 input 글자색만
 * 흰색으로 바뀜. 그래서 껍데기까지 포함해 고특이도(html body .stApp …)로
 * 배경·글자색을 함께 확정한다. 이 블록을 약하게 만들지 말 것. */
html body .stApp [data-testid="stTextInputRootElement"],
html body .stApp [data-testid="stNumberInputContainer"],
html body .stApp [data-testid="stTextAreaRootElement"],
html body .stApp [data-baseweb="input"],
html body .stApp [data-baseweb="base-input"],
html body .stApp [data-baseweb="textarea"]{
  background:#122129 !important;background-color:#122129 !important;background-image:none !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  border:2px solid rgba(242,193,78,0.55) !important;border-radius:16px !important;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.55) !important;}
html body .stApp [data-testid="stTextInput"] input,
html body .stApp [data-testid="stNumberInput"] input,
html body .stApp [data-testid="stTextArea"] textarea,
html body .stApp [data-testid="stDateInput"] input,
html body .stApp [data-testid="stTimeInput"] input,
html body .stApp [data-baseweb="input"] input,
html body .stApp [data-baseweb="base-input"] input,
html body .stApp [data-baseweb="textarea"] textarea,
html body .stApp [data-testid="stSidebar"] [data-testid="stTextInput"] input{
  background:#122129 !important;background-color:#122129 !important;background-image:none !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  border:none !important;border-radius:14px !important;
  caret-color:#FFD83D !important;font-weight:700 !important;opacity:1 !important;
  box-shadow:none !important;}
html body .stApp [data-testid="stTextInput"] input::placeholder,
html body .stApp [data-testid="stNumberInput"] input::placeholder,
html body .stApp [data-testid="stTextArea"] textarea::placeholder,
html body .stApp [data-baseweb="input"] input::placeholder{
  color:#93ADB8 !important;-webkit-text-fill-color:#93ADB8 !important;opacity:1 !important;}
/* "Press Enter to submit form" 등 입력창 안 안내문 */
html body .stApp [data-testid="stTextInputRootElement"] [data-testid="InputInstructions"],
html body .stApp [data-testid="stTextInput"] [data-testid="InputInstructions"]{
  color:#93ADB8 !important;-webkit-text-fill-color:#93ADB8 !important;}
html body .stApp [data-testid="stTextInputRootElement"]:focus-within,
html body .stApp [data-testid="stNumberInputContainer"]:focus-within,
html body .stApp [data-baseweb="input"]:focus-within,
html body .stApp [data-baseweb="textarea"]:focus-within{
  border-color:#35A37C !important;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.55),0 0 0 3px rgba(53,163,124,0.35) !important;}
html body .stApp [data-testid="stTextInput"] input:focus,
html body .stApp [data-testid="stNumberInput"] input:focus,
html body .stApp [data-testid="stTextArea"] textarea:focus{
  background:#122129 !important;background-color:#122129 !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;outline:none !important;}
/* 자동완성(autofill) 때도 흰 글자 유지 */
html body .stApp [data-testid="stTextInput"] input:-webkit-autofill,
html body .stApp [data-testid="stNumberInput"] input:-webkit-autofill,
html body .stApp [data-baseweb="input"] input:-webkit-autofill{
  -webkit-text-fill-color:#FFFFFF !important;color:#FFFFFF !important;caret-color:#FFD83D !important;
  -webkit-box-shadow:inset 0 0 0 1000px #122129 !important;
  box-shadow:inset 0 0 0 1000px #122129 !important;transition:background-color 9999s ease-in-out 0s;}
/* 숫자 입력 +/- 버튼 */
html body .stApp [data-testid="stNumberInput"] button{
  background:#243842 !important;color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  border:none !important;}
html body .stApp [data-testid="stNumberInput"] button svg{fill:#FFFFFF !important;color:#FFFFFF !important;}
/* 종목 검색 입력창: 골드 테두리 3px로 더 눈에 띄게 */
html body .stApp .st-key-hero_search [data-testid="stTextInputRootElement"]{
  border:3px solid #F2C14E !important;border-radius:18px !important;background:#122129 !important;
  background-color:#122129 !important;}
html body .stApp .st-key-hero_search [data-testid="stTextInputRootElement"]:focus-within{
  border-color:#35A37C !important;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.55),0 0 0 3px rgba(53,163,124,0.35) !important;}
html body .stApp .st-key-hero_search [data-testid="stTextInput"] input{
  background:#122129 !important;background-color:#122129 !important;
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;
  font-size:16px !important;min-height:48px !important;}
html body .stApp [data-baseweb="select"] > div,
html body .stApp [data-testid="stSelectbox"] [data-baseweb="select"] > div,
html body .stApp [data-testid="stMultiSelect"] [data-baseweb="select"] > div{
  background:#122129 !important;background-color:#122129 !important;color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;
  border:2px solid rgba(242,193,78,0.55) !important;border-radius:16px !important;font-weight:700 !important;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.55) !important;}
html body .stApp [data-baseweb="select"] > div *,
html body .stApp [data-testid="stSelectbox"] input,
html body .stApp [data-testid="stMultiSelect"] input{
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;background:transparent !important;
  background-color:transparent !important;caret-color:#FFD83D !important;}
html body .stApp [data-baseweb="select"] svg{fill:#FFD83D !important;color:#FFD83D !important;}
[data-baseweb="popover"],[data-baseweb="menu"],ul[role="listbox"]{
  background:#243842 !important;color:#FFFFFF !important;
  border:2px solid rgba(242,193,78,0.55) !important;border-radius:16px !important;}
[data-baseweb="menu"] li,ul[role="listbox"] li{color:#FFFFFF !important;font-weight:700 !important;}
[data-baseweb="menu"] li:hover,ul[role="listbox"] li:hover{background:rgba(53,163,124,0.18) !important;}
[data-baseweb="tag"]{background:linear-gradient(180deg,#FFE873,#FFC93D) !important;
  border:2px solid #8A6508 !important;border-radius:999px !important;}
[data-baseweb="tag"] *{color:#4A3500 !important;-webkit-text-fill-color:#4A3500 !important;font-weight:900 !important;}
[data-testid="stFileUploaderDropzone"]{background:var(--g-pill) !important;
  border:2px dashed var(--g-gold) !important;border-radius:20px !important;}
[data-testid="stFileUploaderDropzone"] *{color:#FFFFFF !important;}
[data-testid="stExpander"] summary{font-family:var(--font-display) !important;font-size:1.02rem !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] summary *{color:#FFFFFF !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] details[open] summary{
  background:rgba(18,33,41,0.55) !important;border-radius:20px 20px 0 0 !important;}
[data-testid="stAlert"],[data-testid="stAlert"] [data-testid="stAlertContainer"]{
  background:linear-gradient(180deg,#3A3423,#2E2A1C) !important;
  border:2px solid rgba(242,193,78,0.65) !important;border-radius:20px !important;}
[data-testid="stAlert"] *{color:#FFE9A8 !important;font-weight:700 !important;}
[data-testid="stCheckbox"] svg,label[data-baseweb="checkbox"] svg{color:var(--g-yellow) !important;fill:var(--g-yellow) !important;}
[data-testid="stDataFrame"],[data-testid="stTable"]{background:#243842 !important;border-radius:18px !important;
  border:2px solid rgba(242,193,78,0.40) !important;overflow:hidden;}
[data-testid="stProgress"] > div > div{background:var(--g-pill) !important;border-radius:999px !important;}
[data-testid="stProgress"] > div > div > div{
  background:linear-gradient(90deg,#FFD83D,#35A37C) !important;border-radius:999px !important;}
[data-baseweb="slider"] [role="slider"]{background:var(--g-yellow) !important;border:2px solid #8A6508 !important;}
button:focus-visible,a:focus-visible,input:focus-visible{outline:3px solid var(--g-yellow);outline-offset:2px;}
hr{border-color:rgba(242,193,78,0.35) !important;}

/* 종목 상세 카드 (.v5d-*) */
.v5d-card{color:#FFFFFF !important;}
.v5d-title,.v5d-value,.v5d-row,.v5d-row strong{color:#FFFFFF !important;}
.v5d-title{font-family:var(--font-display) !important;}
.v5d-score-num{color:var(--g-yellow) !important;font-family:var(--font-display) !important;font-weight:400 !important;
  text-shadow:0 3px 0 rgba(0,0,0,0.45);}
.v5d-sub,.v5d-label,.v5d-note,.v5d-foot{color:#93ADB8 !important;font-weight:700 !important;}
.v5d-stat{background:var(--g-pill) !important;border:2px solid rgba(242,193,78,0.45) !important;
  border-radius:16px !important;box-shadow:inset 0 3px 7px rgba(0,0,0,0.50) !important;}
.v5d-row{border-top:1px solid rgba(255,255,255,0.10) !important;}
.v5d-row a{color:#6FA8FF !important;font-weight:900 !important;}
.v5d-chip{background:var(--g-pill) !important;border:2px solid rgba(242,193,78,0.55) !important;
  color:#FFFFFF !important;border-radius:999px !important;font-weight:900 !important;}
.v5d-bar{background:var(--g-pill) !important;border-radius:999px !important;height:12px !important;
  box-shadow:inset 0 2px 5px rgba(0,0,0,0.60);}
.v5d-bar-fill{background:linear-gradient(90deg,#FFD83D,#35A37C) !important;border-radius:999px !important;}
.st-key-ticker_detail [data-testid="stExpander"] summary{color:#FFFFFF !important;}
.ai-result{background:linear-gradient(180deg,var(--g-card-1),var(--g-card-2)) !important;
  border:2px solid rgba(242,193,78,0.50) !important;border-radius:22px !important;
  box-shadow:0 6px 0 rgba(0,0,0,0.32) !important;}
.ai-result,.ai-result *{color:#FFFFFF !important;}

/* 통합 스캐너 행 (.ur-*) */
[class*="st-key-urow-"]{background:linear-gradient(180deg,var(--g-card-1),var(--g-card-2)) !important;
  border:2px solid rgba(242,193,78,0.45) !important;border-radius:20px !important;
  box-shadow:0 5px 0 rgba(0,0,0,0.32),inset 0 1px 0 rgba(255,255,255,0.12) !important;}
.ur{color:#FFFFFF !important;}
.ur-tk{font-family:var(--font-display) !important;font-size:17px !important;font-weight:400 !important;
  color:#FFFFFF !important;text-shadow:0 2px 0 rgba(0,0,0,0.40);}
.ur-g{border-radius:999px !important;font-weight:900 !important;padding:1px 9px !important;}
.g-A{background:linear-gradient(180deg,#FFE873,#FFC93D) !important;color:#4A3500 !important;
  border:2px solid #8A6508 !important;box-shadow:0 2px 0 rgba(0,0,0,0.35);}
.g-B{background:rgba(46,124,246,0.22) !important;color:#6FA8FF !important;border:2px solid rgba(46,124,246,0.65) !important;}
.g-C{background:rgba(255,216,61,0.14) !important;color:var(--g-yellow) !important;border:2px solid rgba(242,193,78,0.60) !important;}
.g-N{background:var(--g-pill) !important;color:#93ADB8 !important;border:2px solid rgba(255,255,255,0.16) !important;}
.ur-sc{color:var(--g-yellow) !important;font-weight:900 !important;}
.ur-n,.ur-m,.ur-dd,.ur-k{color:#C7D8DF !important;}
.ur-m b,.ur-k b,.ur-parts b{color:#FFFFFF !important;}
.ur-k b.up{color:#FF3B30 !important;} .ur-k b.dn{color:#2E7CF6 !important;}
.ur-px{color:#FFFFFF !important;font-weight:900 !important;}
.ur-mv.up{color:#FF3B30 !important;} .ur-mv.dn{color:#2E7CF6 !important;}
.ur-lg{color:#93ADB8 !important;border:1px solid rgba(255,255,255,0.20) !important;border-radius:999px !important;}
.ur-bar{background:var(--g-pill) !important;height:10px !important;border-radius:999px !important;
  box-shadow:inset 0 2px 5px rgba(0,0,0,0.60);}
.ur-bar i{background:linear-gradient(90deg,#FFD83D,#35A37C) !important;border-radius:999px !important;}
.ur-bar.b-B i{background:linear-gradient(90deg,#6FA8FF,#2E7CF6) !important;}
.ur-bar.b-C i{background:linear-gradient(90deg,#FFE873,#F2C14E) !important;}
.ur-bar.b-N i{background:#5B7280 !important;}
.ur-c{background:var(--g-pill) !important;color:#C7D8DF !important;
  border:1px solid rgba(255,255,255,0.14) !important;font-weight:700 !important;}
.ur-cw{background:rgba(255,216,61,0.14) !important;color:var(--g-yellow) !important;
  border:1px solid rgba(242,193,78,0.60) !important;}
.ur-wn{color:var(--g-yellow) !important;background:rgba(255,216,61,0.12) !important;
  border:1px solid rgba(242,193,78,0.55) !important;border-radius:999px !important;font-weight:900 !important;}
.ur-wl{color:var(--g-yellow) !important;}
.ur-d{border-top:1px solid rgba(255,255,255,0.10) !important;}
.ur-d summary{color:#93ADB8 !important;font-weight:700 !important;}
.ur-d[open] summary{color:var(--g-yellow) !important;}
.us-strip{color:#C7D8DF !important;} .us-strip b{color:#FFFFFF !important;}

/* 섹터 히트맵: 솔리드 타일 색상 유지 + 골드 테두리·입체감 */
.sector-cell{border:2px solid rgba(242,193,78,0.55) !important;border-radius:18px !important;
  box-shadow:0 5px 0 rgba(0,0,0,0.32),inset 0 1px 0 rgba(255,255,255,0.25) !important;}
.sector-cell .sector-name,.sector-cell .sector-ticker,.sector-cell .sector-sub{
  color:rgba(255,255,255,0.92) !important;font-weight:700 !important;
  text-shadow:0 1px 2px rgba(0,0,0,0.45);}
.sector-cell .sector-pct{color:#FFFFFF !important;font-family:var(--font-display) !important;
  font-weight:400 !important;text-shadow:0 2px 0 rgba(0,0,0,0.45);}
.legend-title,.legend-item{color:#C7D8DF !important;font-weight:700 !important;}
.v5-hm-label{color:#93ADB8 !important;font-weight:700 !important;}
.v5-hm-name{color:#FFFFFF !important;font-weight:900 !important;}
.v5-hm-val{font-family:var(--font-display) !important;font-weight:400 !important;}

/* ── 트레이딩 카드: 게임 카드 리스킨 (구조 유지) ───────────────── */
.v5tc{padding:5px;border-radius:28px;
  background:linear-gradient(145deg,#FFE873,#D9A441 35%,#FFF3B0 55%,#B97F1F 80%,#FFE873);
  box-shadow:0 8px 0 rgba(0,0,0,0.38),0 22px 40px rgba(0,0,0,0.45),
    0 0 26px rgba(242,193,78,0.28);}
.v5tc-gold{background:linear-gradient(145deg,#FFE873,#FFB703 30%,#FFF3B0 52%,#FB8500 78%,#FFE873);
  box-shadow:0 8px 0 rgba(0,0,0,0.38),0 22px 42px rgba(255,183,3,0.35);}
.v5tc-silver{background:linear-gradient(145deg,#F8FAFC,#9FB4C7 30%,#FFFFFF 52%,#6E8CA8 78%,#F8FAFC);
  box-shadow:0 8px 0 rgba(0,0,0,0.38),0 22px 40px rgba(159,180,199,0.35);}
.v5tc-bronze{background:linear-gradient(145deg,#FFC49B,#E07A3E 30%,#FFE5D4 52%,#A8541A 78%,#FFC49B);
  box-shadow:0 8px 0 rgba(0,0,0,0.38),0 22px 40px rgba(224,122,62,0.35);}
.v5tc-inner{border-radius:23px;color:#FFFFFF;
  background:radial-gradient(120% 90% at 15% 0%,#3A5563 0%,#2B3F49 50%,#1E303A 100%);
  border:2px solid rgba(255,255,255,0.16);}
.v5tc-inner::after{background:linear-gradient(115deg,transparent 25%,rgba(255,216,61,0.10) 40%,
  rgba(53,163,124,0.08) 52%,rgba(255,255,255,0.06) 62%,transparent 78%);}
.v5tc-ticker{color:#FFFFFF;font-family:var(--font-display);font-weight:400;
  text-shadow:0 3px 0 rgba(0,0,0,0.45);}
.v5tc-hp-num{color:var(--g-yellow);font-family:var(--font-display);font-weight:400;
  text-shadow:0 3px 0 rgba(0,0,0,0.50),0 0 18px rgba(255,216,61,0.35);}
.v5tc-company,.v5tc-hp-label,.v5tc-hp-num span{color:#93ADB8;font-weight:700;}
.v5tc-stage{background:linear-gradient(180deg,#FFE873,#FFC93D);color:#4A3500;
  border:2px solid #8A6508;font-weight:900;
  box-shadow:0 3px 0 rgba(0,0,0,0.35),inset 0 1px 0 rgba(255,255,255,0.70);}
/* 일러스트 창: 밝은 초록 메인 카드 + 검은 알약 등락 배지 */
.v5tc-art{border:3px solid rgba(242,193,78,0.75);border-radius:20px;
  background:linear-gradient(150deg,#35A37C 0%,#1E7F5F 55%,#125C43 100%);
  box-shadow:inset 0 2px 0 rgba(255,255,255,0.45),0 6px 0 rgba(0,0,0,0.30);}
.v5tc-price{color:#FFFFFF;font-family:var(--font-display);font-weight:400;
  text-shadow:0 3px 0 rgba(6,80,45,0.55),0 6px 14px rgba(6,80,45,0.35);}
.v5tc-pct{background:var(--g-pill);border-radius:999px;padding:3px 12px;
  box-shadow:inset 0 2px 5px rgba(0,0,0,0.60);}
.v5tc-pct.v5d-up{color:#FF3B30 !important;text-shadow:none;}
.v5tc-pct.v5d-down{color:#2E7CF6 !important;text-shadow:none;}
.v5tc-art-sub{color:#FFFFFF;font-weight:700;text-shadow:0 1px 0 rgba(6,80,45,0.55);}
.v5tc-spark{filter:drop-shadow(0 2px 2px rgba(6,80,45,0.45));}
.v5tc-badge{background:var(--g-pill);color:var(--g-yellow);border:2px solid rgba(242,193,78,0.65);
  font-weight:900;box-shadow:0 3px 0 rgba(0,0,0,0.35);}
.v5tc-moves{border-top:1px solid rgba(255,255,255,0.12);}
.v5tc-move{border-bottom:1px solid rgba(255,255,255,0.08);color:#FFFFFF;font-weight:700;}
.v5tc-move-tag{color:var(--g-yellow);font-weight:900;}
.v5tc-move-body strong{color:#FFFFFF;}
.v5tc-warn{color:var(--g-yellow);font-weight:900;}
.v5tc-stat{background:var(--g-pill);border:2px solid rgba(242,193,78,0.45);border-radius:16px;
  box-shadow:inset 0 3px 7px rgba(0,0,0,0.50);}
.v5tc-stat-val{color:#FFFFFF;font-family:var(--font-display);font-weight:400;}
.v5tc-foot{color:#93ADB8;font-weight:700;}
.v5tc .v5-scale{background:var(--g-pill) !important;}
.v5tc .v5-tick-label{color:#C7D8DF !important;}

/* 모바일: 큰 글자 유지하되 겹침·오버플로 방지 */
@media (max-width:640px){
  .app-header{border-radius:22px !important;padding:0.95rem 1.05rem !important;}
  .app-header p{font-size:0.78rem !important;}
  .v5tc{border-radius:24px;}
  .v5tc-inner{border-radius:19px;}
  .v5tc-ticker{font-size:clamp(24px,8vw,30px);}
  .v5tc-hp-num{font-size:clamp(26px,8.5vw,32px);}
  .v5tc-price{font-size:clamp(28px,9.5vw,36px);}
  .v5tc-pct{font-size:15px;padding:2px 10px;}
  .v5tc-art{padding:12px 13px 9px;}
  .v5-score-num{font-size:clamp(44px,14vw,56px) !important;}
  [data-testid="stSegmentedControl"] button{font-size:0.92rem !important;padding-left:0.45rem !important;
    padding-right:0.45rem !important;white-space:nowrap;}
  .ur-tk{font-size:16px !important;}
  .metric-value{font-size:1.2rem !important;}
}
"""


WHITE_THEME_CSS = r"""
/* ════════════════════════════════════════════════════════════════
   WHITE BG — 흰 배경 전환 (2026-12-20 사용자 요청: "바탕은 그냥 흰
   배경으로 해줘. 너무 칙칙하다")
   · GAME_THEME_CSS 뒤에 얹는 최종 레이어. 배경 흰색, 카드는 밝은
     배경+골드 테두리+부드러운 그림자, 글자는 어두운 색으로 가독성 확보
   · 에메랄드 메인 카드/CTA, 골드 테두리, 게임 UI 형태는 유지
   · 입력창: 흰 배경 + 어두운 글자 (흰 글자 버그 재발 금지)
   · 상승 #FF3B30 / 하락 #2E7CF6 유지, 형광 연두 금지
   ════════════════════════════════════════════════════════════════ */
:root{
  --m-bg:#FFFFFF; --m-card:#FFFFFF; --m-line:rgba(217,164,65,0.55); --m-line-2:rgba(23,35,59,0.10);
  --m-ink:#17233B; --m-sub:#52607A; --m-mute:#7A8699;
  --m-accent:#8A6508; --m-warn:#8A6508; --m-warn-bg:#FFF7DE; --m-warn-line:rgba(217,164,65,0.65);
  --m-info:#17233B; --m-info-bg:#F1F5F3; --m-info-line:rgba(23,35,59,0.14);
  --pm-bg:#FFFFFF; --pm-surface:#FFFFFF; --pm-surface-soft:#F7FAF8;
  --pm-text:#17233B; --pm-text-2:#52607A; --pm-text-3:#7A8699;
  --pm-border:rgba(217,164,65,0.55);
  --g-card-1:#FFFFFF; --g-card-2:#FFFDF5; --g-pill:#F1F5F3;
  --w-ink:#17233B; --w-sub:#52607A; --w-mute:#7A8699;
  --w-shadow:0 5px 0 rgba(217,164,65,0.28),0 14px 28px rgba(23,35,59,0.10);
}
html,body,[data-testid="stAppViewContainer"],.stApp{
  background:#FFFFFF !important;background-image:none !important;
  color:var(--w-ink) !important;}
[data-testid="stHeader"]{background:rgba(255,255,255,0.96) !important;
  border-bottom:2px solid rgba(217,164,65,0.40) !important;}
[data-testid="stToolbar"],[data-testid="stToolbar"] *,[data-testid="stHeader"] button,
[data-testid="stHeader"] button *,[data-testid="stSidebarCollapseButton"] *,
[data-testid="stExpandSidebarButton"] *{color:var(--w-ink) !important;fill:var(--w-ink) !important;}
[data-testid="stSidebar"]{background:#FFFDF5 !important;
  border-right:2px solid rgba(217,164,65,0.45) !important;}
[data-testid="stSidebar"] :is(label,p,span,h1,h2,h3,li,small,a,div){color:var(--w-ink) !important;}
body,.stApp{color:var(--w-ink) !important;}
h1,h2,h3,h4{color:var(--w-ink) !important;text-shadow:none !important;}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{color:var(--w-mute) !important;}
.stMarkdown p,.stMarkdown span,.stMarkdown li{color:var(--w-ink);}
[data-testid="stWidgetLabel"],[data-testid="stWidgetLabel"] *,label{color:var(--w-ink) !important;}
/* 인라인 하드코딩 글자색은 원래 어두운 색 그대로 (히트맵 타일 제외) */
[style*="color:#17233B"]:not(.sector-cell):not(.sector-cell *),
[style*="color: #17233B"]:not(.sector-cell):not(.sector-cell *){color:#17233B !important;}
[style*="color:#52607A"]:not(.sector-cell):not(.sector-cell *),
[style*="color:#33415E"]:not(.sector-cell):not(.sector-cell *){color:#52607A !important;}
[style*="color:#9CA3AF"]:not(.sector-cell):not(.sector-cell *),
[style*="color:#9ca3af"]:not(.sector-cell):not(.sector-cell *){color:#7A8699 !important;}
a{color:#176B4F !important;}

/* 헤더/점수 히어로: 에메랄드 메인 카드 유지 (흰 배경에서 포인트) */
.app-header{box-shadow:0 6px 0 rgba(11,74,54,0.35),0 18px 34px rgba(30,127,95,0.28),
  inset 0 2px 0 rgba(255,255,255,0.45) !important;}
.app-header h1{color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;}
.app-header p{color:#FFFFFF !important;background:rgba(11,46,34,0.55) !important;
  box-shadow:inset 0 2px 5px rgba(0,0,0,0.25) !important;}
.v5-score{box-shadow:0 6px 0 rgba(11,74,54,0.35),0 18px 34px rgba(30,127,95,0.28),
  inset 0 2px 0 rgba(255,255,255,0.45) !important;}

/* 공통 카드: 흰 카드 + 골드 테두리 + 부드러운 그림자 */
.glass-card,.metric-card,.news-card,.social-card,.scan-header,.v5-summary,.v5-hm-card,
.v5d-card,.status-item,.sentiment-bar-wrap,[data-testid="stForm"],[data-testid="stExpander"] details{
  background:linear-gradient(180deg,#FFFFFF,#FFFDF5) !important;
  border:2px solid rgba(217,164,65,0.55) !important;
  box-shadow:var(--w-shadow) !important;color:var(--w-ink) !important;}
.metric-card:hover,.news-card:hover,.glass-card:hover,.social-card:hover{
  border-color:#D9A441 !important;
  box-shadow:0 5px 0 rgba(217,164,65,0.38),0 16px 30px rgba(217,164,65,0.20) !important;}
.v5-line,.section-title{color:var(--w-ink) !important;text-shadow:none !important;}
.v5-guide,.metric-label,.news-meta,.status-text{color:var(--w-mute) !important;}
.metric-value{color:#125C43 !important;text-shadow:none !important;}
.metric-value.up{color:#FF3B30 !important;} .metric-value.down{color:#2E7CF6 !important;}
.news-title,.news-link{color:var(--w-ink) !important;}
.section-header{border-bottom:3px solid rgba(217,164,65,0.55) !important;}
.liquid-icon-outline{background:#FFF7DE !important;}
.liquid-icon-outline svg{stroke:#8A6508 !important;}

/* 상승/하락 배지: 밝은 배경용 진한 글자 */
.sent-pos,.bull-badge{background:rgba(255,59,48,0.10) !important;color:#D92D20 !important;}
.sent-neg,.bear-badge{background:rgba(46,124,246,0.10) !important;color:#1D5FD1 !important;}
.sent-neu{background:#FFF7DE !important;color:#8A6508 !important;}
.v5-caution,.alert-banner{background:linear-gradient(180deg,#FFFDF0,#FFF7DE) !important;
  border:2px solid rgba(217,164,65,0.65) !important;border-left:8px solid #F2C14E !important;
  color:#6B4E00 !important;box-shadow:var(--w-shadow) !important;}
.alert-title{color:#8A6508 !important;}

/* 세그먼트/탭: 밝은 트랙 + 에메랄드 선택 */
[data-testid="stSegmentedControl"] > div{
  background:#F1F5F3 !important;border:2px solid rgba(217,164,65,0.50) !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.08),0 4px 0 rgba(217,164,65,0.25) !important;}
[data-testid="stSegmentedControl"] button{color:var(--w-sub) !important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"],
[data-testid="stSegmentedControl"] button[aria-pressed="true"],
[data-testid="stSegmentedControl"] button[aria-selected="true"]{
  background:linear-gradient(180deg,#35A37C,#176B4F) !important;color:#FFFFFF !important;}
[data-testid="stSegmentedControl"] button[aria-checked="true"] *,
[data-testid="stSegmentedControl"] button[aria-pressed="true"] *,
[data-testid="stSegmentedControl"] button[aria-selected="true"] *{
  color:#FFFFFF !important;-webkit-text-fill-color:#FFFFFF !important;}
.stTabs [data-baseweb="tab"]{color:var(--w-mute) !important;}
.stTabs [aria-selected="true"]{color:#8A6508 !important;}

/* 버튼: 에메랄드 CTA 유지 / 보조는 흰 버튼+골드 테두리+어두운 글자 */
html body .stApp [data-testid="stBaseButton-secondary"],
html body .stApp [data-testid="stDownloadButton"] button{
  background:linear-gradient(180deg,#FFFFFF,#FFFDF5) !important;color:var(--w-ink) !important;
  border:2px solid rgba(217,164,65,0.65) !important;
  box-shadow:0 4px 0 rgba(217,164,65,0.35),0 10px 20px rgba(23,35,59,0.08) !important;
  text-shadow:none !important;}
html body .stApp [data-testid="stBaseButton-secondary"] p,
html body .stApp [data-testid="stDownloadButton"] button p{color:var(--w-ink) !important;
  -webkit-text-fill-color:var(--w-ink) !important;}
html body .stApp [data-testid="stBaseButton-primary"] p,
html body .stApp [data-testid="stBaseButton-secondaryFormSubmit"] p,
html body .stApp [data-testid="stBaseButton-primaryFormSubmit"] p{color:#FFFFFF !important;
  -webkit-text-fill-color:#FFFFFF !important;}
html body .stApp .stButton button:active{box-shadow:0 2px 0 rgba(217,164,65,0.35) !important;}
/* 즐겨찾기 칩 */
.st-key-hero_search [data-testid="stPills"] button{background:#FFFFFF !important;color:var(--w-ink) !important;
  border:2px solid rgba(217,164,65,0.65) !important;
  box-shadow:0 3px 0 rgba(217,164,65,0.30) !important;}
.st-key-hero_search [data-testid="stPills"] button *{color:var(--w-ink) !important;
  -webkit-text-fill-color:var(--w-ink) !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"],
.st-key-hero_search [data-testid="stPills"] button[aria-pressed="true"]{
  background:linear-gradient(180deg,#FFE873,#FFC93D) !important;color:#4A3500 !important;}
.st-key-hero_search [data-testid="stPills"] button[aria-checked="true"] *,
.st-key-hero_search [data-testid="stPills"] button[aria-pressed="true"] *{color:#4A3500 !important;
  -webkit-text-fill-color:#4A3500 !important;}
[class*="st-key-fav_ticker_"] button,[class*="st-key-fav_action_"] button{
  background:linear-gradient(180deg,#FFFFFF,#FFFDF5) !important;
  border:2px solid rgba(217,164,65,0.60) !important;color:var(--w-ink) !important;
  box-shadow:0 4px 0 rgba(217,164,65,0.30) !important;}
[class*="st-key-fav_ticker_"] button *,[class*="st-key-fav_action_"] button *{
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;}

/* 입력창·선택: 흰 배경 + 어두운 글자 + 골드 테두리
 * ⚠️ 흰 배경에 흰 글자 버그 재발 금지 — 껍데기까지 고특이도로 확정 */
html body .stApp [data-testid="stTextInputRootElement"],
html body .stApp [data-testid="stNumberInputContainer"],
html body .stApp [data-testid="stTextAreaRootElement"],
html body .stApp [data-baseweb="input"],
html body .stApp [data-baseweb="base-input"],
html body .stApp [data-baseweb="textarea"]{
  background:#FFFFFF !important;background-color:#FFFFFF !important;background-image:none !important;
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;
  border:2px solid rgba(217,164,65,0.65) !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.06) !important;}
html body .stApp [data-testid="stTextInput"] input,
html body .stApp [data-testid="stNumberInput"] input,
html body .stApp [data-testid="stTextArea"] textarea,
html body .stApp [data-testid="stDateInput"] input,
html body .stApp [data-testid="stTimeInput"] input,
html body .stApp [data-baseweb="input"] input,
html body .stApp [data-baseweb="base-input"] input,
html body .stApp [data-baseweb="textarea"] textarea,
html body .stApp [data-testid="stSidebar"] [data-testid="stTextInput"] input{
  background:#FFFFFF !important;background-color:#FFFFFF !important;background-image:none !important;
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;
  caret-color:#176B4F !important;opacity:1 !important;}
html body .stApp [data-testid="stTextInput"] input::placeholder,
html body .stApp [data-testid="stNumberInput"] input::placeholder,
html body .stApp [data-testid="stTextArea"] textarea::placeholder,
html body .stApp [data-baseweb="input"] input::placeholder{
  color:#8A94A6 !important;-webkit-text-fill-color:#8A94A6 !important;opacity:1 !important;}
html body .stApp [data-testid="stTextInputRootElement"] [data-testid="InputInstructions"],
html body .stApp [data-testid="stTextInput"] [data-testid="InputInstructions"]{
  color:#8A94A6 !important;-webkit-text-fill-color:#8A94A6 !important;}
html body .stApp [data-testid="stTextInputRootElement"]:focus-within,
html body .stApp [data-testid="stNumberInputContainer"]:focus-within,
html body .stApp [data-baseweb="input"]:focus-within,
html body .stApp [data-baseweb="textarea"]:focus-within{
  border-color:#35A37C !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.06),0 0 0 3px rgba(53,163,124,0.25) !important;}
html body .stApp [data-testid="stTextInput"] input:focus,
html body .stApp [data-testid="stNumberInput"] input:focus,
html body .stApp [data-testid="stTextArea"] textarea:focus{
  background:#FFFFFF !important;background-color:#FFFFFF !important;
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;}
html body .stApp [data-testid="stTextInput"] input:-webkit-autofill,
html body .stApp [data-testid="stNumberInput"] input:-webkit-autofill,
html body .stApp [data-baseweb="input"] input:-webkit-autofill{
  -webkit-text-fill-color:var(--w-ink) !important;color:var(--w-ink) !important;caret-color:#176B4F !important;
  -webkit-box-shadow:inset 0 0 0 1000px #FFFFFF !important;
  box-shadow:inset 0 0 0 1000px #FFFFFF !important;}
html body .stApp [data-testid="stNumberInput"] button{
  background:#F1F5F3 !important;color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;}
html body .stApp [data-testid="stNumberInput"] button svg{fill:var(--w-ink) !important;color:var(--w-ink) !important;}
html body .stApp .st-key-hero_search [data-testid="stTextInputRootElement"]{
  border:3px solid #F2C14E !important;background:#FFFFFF !important;background-color:#FFFFFF !important;}
html body .stApp .st-key-hero_search [data-testid="stTextInputRootElement"]:focus-within{
  border-color:#35A37C !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.06),0 0 0 3px rgba(53,163,124,0.25) !important;}
html body .stApp .st-key-hero_search [data-testid="stTextInput"] input{
  background:#FFFFFF !important;background-color:#FFFFFF !important;
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;}
html body .stApp [data-baseweb="select"] > div,
html body .stApp [data-testid="stSelectbox"] [data-baseweb="select"] > div,
html body .stApp [data-testid="stMultiSelect"] [data-baseweb="select"] > div{
  background:#FFFFFF !important;background-color:#FFFFFF !important;color:var(--w-ink) !important;
  -webkit-text-fill-color:var(--w-ink) !important;
  border:2px solid rgba(217,164,65,0.65) !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.06) !important;}
html body .stApp [data-baseweb="select"] > div *,
html body .stApp [data-testid="stSelectbox"] input,
html body .stApp [data-testid="stMultiSelect"] input{
  color:var(--w-ink) !important;-webkit-text-fill-color:var(--w-ink) !important;
  caret-color:#176B4F !important;}
html body .stApp [data-baseweb="select"] svg{fill:#8A6508 !important;color:#8A6508 !important;}
[data-baseweb="popover"],[data-baseweb="menu"],ul[role="listbox"]{
  background:#FFFFFF !important;color:var(--w-ink) !important;
  border:2px solid rgba(217,164,65,0.60) !important;
  box-shadow:0 16px 34px rgba(23,35,59,0.16) !important;}
[data-baseweb="menu"] li,ul[role="listbox"] li{color:var(--w-ink) !important;}
[data-baseweb="menu"] li:hover,ul[role="listbox"] li:hover{background:rgba(53,163,124,0.12) !important;}
[data-testid="stFileUploaderDropzone"]{background:#FFFDF5 !important;}
[data-testid="stFileUploaderDropzone"] *{color:var(--w-ink) !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] summary *{color:var(--w-ink) !important;}
[data-testid="stExpander"] summary,[data-testid="stExpander"] details[open] summary{
  background:#FFF7DE !important;}
[data-testid="stAlert"],[data-testid="stAlert"] [data-testid="stAlertContainer"]{
  background:linear-gradient(180deg,#FFFDF0,#FFF7DE) !important;}
[data-testid="stAlert"] *{color:#6B4E00 !important;}
[data-testid="stCheckbox"] svg,label[data-baseweb="checkbox"] svg{color:#176B4F !important;fill:#176B4F !important;}
[data-testid="stDataFrame"],[data-testid="stTable"]{background:#FFFFFF !important;
  border:2px solid rgba(217,164,65,0.45) !important;}
[data-testid="stProgress"] > div > div{background:#E8EFEA !important;}
[data-baseweb="slider"] [role="slider"]{background:#F2C14E !important;}
button:focus-visible,a:focus-visible,input:focus-visible{outline:3px solid #35A37C;outline-offset:2px;}
hr{border-color:rgba(217,164,65,0.40) !important;}

/* 종목 상세 카드 (.v5d-*) */
.v5d-card{color:var(--w-ink) !important;}
.v5d-title,.v5d-value,.v5d-row,.v5d-row strong{color:var(--w-ink) !important;}
.v5d-score-num{color:#8A6508 !important;text-shadow:none !important;}
.v5d-sub,.v5d-label,.v5d-note,.v5d-foot{color:var(--w-mute) !important;}
.v5d-stat{background:#F7FAF8 !important;border:2px solid rgba(217,164,65,0.45) !important;
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.05) !important;}
.v5d-row{border-top:1px solid rgba(23,35,59,0.08) !important;}
.v5d-row a{color:#1D5FD1 !important;}
.v5d-chip{background:#FFF7DE !important;border:2px solid rgba(217,164,65,0.60) !important;
  color:#6B4E00 !important;}
.v5d-bar{background:#E8EFEA !important;box-shadow:inset 0 2px 4px rgba(23,35,59,0.10);}
.st-key-ticker_detail [data-testid="stExpander"] summary{color:var(--w-ink) !important;}
.ai-result{background:linear-gradient(180deg,#FFFFFF,#FFFDF5) !important;
  box-shadow:var(--w-shadow) !important;}
.ai-result,.ai-result *{color:var(--w-ink) !important;}

/* 통합 스캐너 행 (.ur-*) */
[class*="st-key-urow-"]{background:linear-gradient(180deg,#FFFFFF,#FFFDF5) !important;
  border:2px solid rgba(217,164,65,0.50) !important;
  box-shadow:0 4px 0 rgba(217,164,65,0.25),0 12px 24px rgba(23,35,59,0.08) !important;}
.ur{color:var(--w-ink) !important;}
.ur-tk{color:var(--w-ink) !important;text-shadow:none !important;}
.g-B{background:rgba(46,124,246,0.10) !important;color:#1D5FD1 !important;}
.g-C{background:#FFF7DE !important;color:#8A6508 !important;}
.g-N{background:#F1F5F3 !important;color:var(--w-mute) !important;border:2px solid rgba(23,35,59,0.14) !important;}
.ur-sc{color:#8A6508 !important;}
.ur-n,.ur-m,.ur-dd,.ur-k{color:var(--w-sub) !important;}
.ur-m b,.ur-k b,.ur-parts b{color:var(--w-ink) !important;}
.ur-k b.up{color:#FF3B30 !important;} .ur-k b.dn{color:#2E7CF6 !important;}
.ur-px{color:var(--w-ink) !important;}
.ur-mv.up{color:#FF3B30 !important;} .ur-mv.dn{color:#2E7CF6 !important;}
.ur-lg{color:var(--w-mute) !important;border:1px solid rgba(23,35,59,0.18) !important;}
.ur-bar{background:#E8EFEA !important;box-shadow:inset 0 2px 4px rgba(23,35,59,0.10);}
.ur-bar.b-N i{background:#B9C4CE !important;}
.ur-c{background:#F7FAF8 !important;color:var(--w-sub) !important;
  border:1px solid rgba(23,35,59,0.10) !important;}
.ur-cw{background:#FFF7DE !important;color:#8A6508 !important;}
.ur-wn{color:#8A6508 !important;background:#FFF7DE !important;}
.ur-wl{color:#8A6508 !important;}
.ur-d{border-top:1px solid rgba(23,35,59,0.08) !important;}
.ur-d summary{color:var(--w-mute) !important;}
.ur-d[open] summary{color:#8A6508 !important;}
.us-strip{color:var(--w-sub) !important;} .us-strip b{color:var(--w-ink) !important;}

/* 섹터 히트맵: 솔리드 타일 색상·흰 글자 유지, 그림자만 부드럽게 */
.sector-cell{box-shadow:0 4px 0 rgba(23,35,59,0.16),0 12px 24px rgba(23,35,59,0.12),
  inset 0 1px 0 rgba(255,255,255,0.25) !important;}
.legend-title,.legend-item{color:var(--w-sub) !important;}
.v5-hm-label{color:var(--w-mute) !important;}
.v5-hm-name{color:var(--w-ink) !important;}

/* 트레이딩 카드: 밝은 내부 + 에메랄드 일러스트 창 유지 */
.v5tc{box-shadow:0 6px 0 rgba(217,164,65,0.35),0 22px 40px rgba(23,35,59,0.16),
  0 0 26px rgba(242,193,78,0.25);}
.v5tc-inner{color:var(--w-ink);
  background:radial-gradient(120% 90% at 15% 0%,#FFFFFF 0%,#FFFDF5 55%,#FFF7DE 100%);
  border:2px solid rgba(217,164,65,0.35);}
.v5tc-inner::after{background:linear-gradient(115deg,transparent 25%,rgba(255,216,61,0.14) 40%,
  rgba(53,163,124,0.08) 52%,rgba(255,255,255,0.35) 62%,transparent 78%);}
.v5tc-ticker{color:var(--w-ink);text-shadow:none;}
.v5tc-hp-num{color:#B97F1F;text-shadow:none;}
.v5tc-company,.v5tc-hp-label,.v5tc-hp-num span{color:var(--w-mute);}
.v5tc-art{box-shadow:inset 0 2px 0 rgba(255,255,255,0.45),0 5px 0 rgba(11,74,54,0.30);}
.v5tc-pct{background:rgba(11,46,34,0.60);box-shadow:inset 0 2px 5px rgba(0,0,0,0.25);}
.v5tc-badge{background:#FFF7DE;color:#8A6508;border:2px solid rgba(217,164,65,0.65);
  box-shadow:0 3px 0 rgba(217,164,65,0.30);}
.v5tc-moves{border-top:1px solid rgba(23,35,59,0.10);}
.v5tc-move{border-bottom:1px solid rgba(23,35,59,0.07);color:var(--w-ink);}
.v5tc-move-tag{color:#8A6508;}
.v5tc-move-body strong{color:var(--w-ink);}
.v5tc-warn{color:#8A6508;}
.v5tc-stat{background:#F7FAF8;border:2px solid rgba(217,164,65,0.45);
  box-shadow:inset 0 2px 5px rgba(23,35,59,0.05);}
.v5tc-stat-val{color:var(--w-ink);}
.v5tc-foot{color:var(--w-mute);}
.v5tc .v5-scale{background:#E8EFEA !important;box-shadow:inset 0 2px 4px rgba(23,35,59,0.10);}
.v5tc .v5-tick{background:rgba(23,35,59,0.35) !important;}
.v5tc .v5-tick-label{color:var(--w-sub) !important;}
/* 점수 히어로 안 진행바는 에메랄드 위라 어두운 트랙 유지 */
.v5-score .v5-scale{background:rgba(11,46,34,0.55) !important;}
.v5-score .v5-tick-label{color:#D8F0E4 !important;}
"""


def _load_swiss_grid_css() -> str:
    """스위스 그리드 UI 스타일시트(styles/swiss_grid.css)를 읽는다. 디자인 계층 전용."""
    css_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "styles", "swiss_grid.css")
    try:
        with open(css_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as _e:
        _log_err("load_swiss_grid_css", _e)
        return ""


SWISS_GRID_CSS = _load_swiss_grid_css()


def inject_css(dark: bool = True):
    if dark:
        bg_main      = "#000000"
        bg_sidebar   = "#000000"
        glass_bg     = "rgba(255,255,255,0.04)"
        glass_border = "rgba(255,255,255,0.08)"
        metric_bg    = "rgba(255,255,255,0.045)"
        metric_bdr   = "rgba(255,255,255,0.08)"
        tab_bg       = "rgba(255,255,255,0.06)"
        tab_bdr      = "rgba(255,255,255,0.08)"
        status_bg    = "rgba(255,255,255,0.035)"
        status_bdr   = "rgba(255,255,255,0.08)"
        news_bg      = "rgba(255,255,255,0.04)"
        news_bdr     = "rgba(255,255,255,0.09)"
        social_bg    = "rgba(255,255,255,0.04)"
        social_bdr   = "rgba(255,255,255,0.09)"
        sent_wrap_bg = "rgba(255,255,255,0.06)"
        sent_wrap_bdr= "rgba(255,255,255,0.08)"
        sent_track   = "rgba(255,255,255,0.08)"
        hr_color     = "rgba(255,255,255,0.07)"
        text_primary = "#FFFFFF"
        text_sec     = "#FFFFFF"
        # 보조 텍스트는 불투명 솔리드 컬러로 통일 (배경과 명암만 다른 회색 사용 금지)
        text_muted   = "#9CA3AF"
        text_dimmed  = "#9CA3AF"
        text_status  = "#9CA3AF"
        metric_label = "#9CA3AF"
        sidebar_input_bg  = "rgba(255,255,255,0.05)"
        sidebar_input_bdr = "rgba(255,59,48,0.6)"
        sidebar_input_clr = "#FFFFFF"
        textarea_bg  = "rgba(255,255,255,0.04)"
        plotly_tmpl  = "plotly_dark"
        sector_name_clr  = "#FFFFFF"
        sector_ticker_clr= "#9CA3AF"
        social_selftext_bdr = "rgba(255,255,255,0.1)"
        social_selftext_clr = "#9CA3AF"

        # 위젯 스타일: 무광 플랫 배경 + 순검정 카드. 글로시 메시/파티클은 다크 모드에서도 비활성화.
        mesh_bg_layers = ""
        mesh_bg_size  = "100% 100%"
        mesh_bg_anim  = "none"
        mesh_keyframes_css = ""
        particle_overlay_css = ""
    else:
        bg_main      = "#FFFFFF"
        bg_sidebar   = "#FFFFFF"
        glass_bg     = "#FFFFFF"
        glass_border = "rgba(0,0,0,0.08)"
        metric_bg    = "#FFFFFF"
        metric_bdr   = "rgba(0,0,0,0.08)"
        tab_bg       = "#FFFFFF"
        tab_bdr      = "rgba(0,0,0,0.08)"
        status_bg    = "#FFFFFF"
        status_bdr   = "rgba(0,0,0,0.08)"
        news_bg      = "#FFFFFF"
        news_bdr     = "rgba(0,0,0,0.08)"
        social_bg    = "#FFFFFF"
        social_bdr   = "rgba(0,0,0,0.08)"
        sent_wrap_bg = "#FFFFFF"
        sent_wrap_bdr= "rgba(0,0,0,0.08)"
        sent_track   = "rgba(0,0,0,0.08)"
        hr_color     = "rgba(0,0,0,0.08)"
        text_primary = "#000000"
        text_sec     = "#101010"
        text_muted   = "#6B7280"
        text_dimmed  = "#6B7280"
        text_status  = "#6B7280"
        metric_label = "#6B7280"
        sidebar_input_bg  = "#FFFFFF"
        sidebar_input_bdr = "rgba(0,0,0,0.15)"
        sidebar_input_clr = "#000000"
        textarea_bg  = "#FFFFFF"
        plotly_tmpl  = "plotly_white"
        sector_name_clr  = "#000000"
        sector_ticker_clr= "#6B7280"
        social_selftext_bdr = "rgba(0,0,0,0.08)"
        social_selftext_clr = "#6B7280"

        mesh_bg_layers      = ""
        mesh_bg_size        = "100% 100%"
        mesh_bg_anim        = "none"
        mesh_keyframes_css  = ""
        particle_overlay_css = ""

    st.session_state["_plotly_template"] = plotly_tmpl

    mesh_bg_comma = "," if mesh_bg_layers else ""
    light_mode_overrides = "" if dark else LIGHT_MODE_OVERRIDE_CSS

    css = Template(CSS_TEMPLATE).substitute(
        bg_main=bg_main, bg_sidebar=bg_sidebar, glass_bg=glass_bg, glass_border=glass_border,
        metric_bg=metric_bg, metric_bdr=metric_bdr, tab_bg=tab_bg, tab_bdr=tab_bdr,
        status_bg=status_bg, status_bdr=status_bdr, news_bg=news_bg, news_bdr=news_bdr,
        social_bg=social_bg, social_bdr=social_bdr, sent_wrap_bg=sent_wrap_bg, sent_wrap_bdr=sent_wrap_bdr,
        sent_track=sent_track, hr_color=hr_color, text_primary=text_primary, text_sec=text_sec,
        text_muted=text_muted, text_dimmed=text_dimmed, text_status=text_status, metric_label=metric_label,
        sidebar_input_bg=sidebar_input_bg, sidebar_input_bdr=sidebar_input_bdr, sidebar_input_clr=sidebar_input_clr,
        textarea_bg=textarea_bg, sector_name_clr=sector_name_clr, sector_ticker_clr=sector_ticker_clr,
        social_selftext_bdr=social_selftext_bdr, social_selftext_clr=social_selftext_clr,
        mesh_bg_layers=mesh_bg_layers, mesh_bg_comma=mesh_bg_comma, mesh_bg_size=mesh_bg_size,
        mesh_bg_anim=mesh_bg_anim, mesh_keyframes_css=mesh_keyframes_css, particle_overlay_css=particle_overlay_css,
        light_mode_overrides=light_mode_overrides,
    )

    # 상단 요약 카드 2열→12열 그리드 및 카드 높이 오버라이드
    narrow_metric_cards_css = """
    .metric-grid {
        grid-template-columns: repeat(2, 1fr) !important;
        gap: 0.5rem !important;
    }
    .metric-grid.metric-grid-12 {
        grid-template-columns: repeat(12, 1fr) !important;
    }
    .metric-card {
        aspect-ratio: auto !important;
        min-height: 0 !important;
        padding: 0.55rem 0.75rem !important;
        display: flex !important;
        flex-direction: column !important;
        justify-content: center !important;
        text-align: left !important;
    }
    .metric-card .metric-label {
        font-size: 0.68rem !important;
        margin-bottom: 0.15rem !important;
    }
    .metric-card .metric-value {
        font-size: 1.05rem !important;
        line-height: 1.15 !important;
    }
    .metric-card .metric-delta {
        font-size: 0.65rem !important;
        margin-top: 0.15rem !important;
    }
    """

    # 인라인 style 하드코딩 rgba 텍스트를 다크/라이트 모두 불투명 색으로 통일
    unified_contrast_css = f"""
    [style*="color:rgba(148,163,184"], [style*="color: rgba(148,163,184"] {{
        color: {text_muted} !important;
    }}
    [style*="color:rgba(156,163,175"], [style*="color: rgba(156,163,175"] {{
        color: {text_muted} !important;
    }}
    [style*="color:rgba(255,255,255"], [style*="color: rgba(255,255,255"] {{
        color: {"#FFFFFF" if dark else "#000000"} !important;
    }}
    [style*="color:rgba(254,202,202"], [style*="color: rgba(254,202,202"] {{
        color: {"#2E7CF6" if dark else "#1D4ED8"} !important;
    }}
    """

    if SWISS_GRID_CSS:
        st.markdown(f"\n<style>{SWISS_GRID_CSS}</style>\n", unsafe_allow_html=True)
    else:
        st.markdown(f"\n<style>{narrow_metric_cards_css}{unified_contrast_css}</style>\n<style>{MINIMAL_CSS}</style>\n<style>{V5_THEME_CSS}</style>\n<style>{MOBILE_DENSE_CSS}</style>\n<style>{MOBILE_REDESIGN_CSS}</style>\n{css}\n<style>{PREMIUM_LAYER_CSS}</style>\n<style>{BRIGHT_THEME_CSS}</style>\n<style>{GAME_THEME_CSS}</style>\n<style>{WHITE_THEME_CSS}</style>\n", unsafe_allow_html=True)

inject_css(True)    # 로빈후드 미니멀 다크 고정 (라이트 팔레트는 inject_css(False)일 때만 적용)

# ════════════════════════════════════════════════════════════════
# 헤더 배너
# ════════════════════════════════════════════════════════════════
st.markdown(f"""
<div class="app-header">
    <h1>급등주 실시간 검증기 V5</h1>
    <p>야후 파이낸스 · 스톡타이탄 Rhea-AI · 기술적 지표 통합 분석 &nbsp;|&nbsp; 환율 ₩{fetch_usd_to_krw():,.0f} (실시간)</p>
</div>
""", unsafe_allow_html=True)

# ════════════════════════════════════════════════════════════════
# 즐겨찾기 일괄 스캔 결과 표시
# ════════════════════════════════════════════════════════════════
if st.session_state.scan_results:
    alert_tickers = [r for r in st.session_state.scan_results if r["신호"] != "—"]
    st.markdown(f"""
    <div class="scan-header">
        <span class="scan-title">즐겨찾기 일괄 스캔 결과 &nbsp;·&nbsp; {len(st.session_state.scan_results)}개 종목</span>
        {'<span style="color:#9CA3AF;font-size:0.82rem;font-weight:600;">신호 ' + str(len(alert_tickers)) + '건 감지</span>' if alert_tickers else ''}
    </div>
    """, unsafe_allow_html=True)

    scan_df = pd.DataFrame(st.session_state.scan_results)
    def highlight_signal(row):
        if row["신호"] != "—":
            return ["background-color: rgba(255,59,48,0.08); color: #FF3B30"] * len(row)
        return [""] * len(row)
    st.dataframe(scan_df.style.apply(highlight_signal, axis=1), use_container_width=True, hide_index=True)

    if alert_tickers:
        chips = "".join([f'<span class="signal-chip">{_safe_html(r["티커"])} {_safe_html(r["신호"])}</span>' for r in alert_tickers])
        st.markdown(f"""
        <div class="alert-banner">
            <div class="alert-icon">!</div>
            <div>
                <div class="alert-title">급등 신호 감지</div>
                <div class="alert-signals">{chips}</div>
            </div>
        </div>
        """, unsafe_allow_html=True)

    if st.button("스캔 결과 닫기", key="close_scan"):
        st.session_state.scan_results = []
        st.rerun()
    st.markdown("---")
    # ════════════════════════════════════════════════════════════════
# Part 8 / 엑셀 종목 일괄 분석 (파싱 · 종목별 스캔 · 결과 표시)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 엑셀 종목 일괄 분석 — 섹터별 정리 엑셀을 올리면 전 종목을 한 번에 분석
# ════════════════════════════════════════════════════════════════
def _is_krw_ticker(ticker: str) -> bool:
    return ticker.upper().endswith((".KS", ".KQ"))

def parse_watchlist_excel(uploaded) -> tuple:
    """엑셀(.xlsx)에서 (섹터, 티커[, 종목명]) 목록을 읽습니다. 티커가 빈 줄은 건너뜁니다.
    반환: (items, skipped_names)  — items: [{"섹터":..,"티커":..,"종목명":..}, ...]"""
    xl = pd.ExcelFile(uploaded)
    sheet = "종목" if "종목" in xl.sheet_names else xl.sheet_names[0]
    # "NA"(Nano Labs 티커)가 결측치로 읽히지 않도록 기본 NA 변환을 끈다
    df = xl.parse(sheet, keep_default_na=False, na_values=[""])
    cols = {str(c).strip().lower(): c for c in df.columns}
    def pick(*names):
        for n in names:
            if n.lower() in cols:
                return cols[n.lower()]
        return None
    c_tic = pick("티커", "ticker", "symbol", "종목코드")
    c_sec = pick("섹터", "sector", "업종")
    c_nam = pick("종목명(한글)", "종목명", "name")
    if c_tic is None:
        raise ValueError("엑셀에 '티커' 열이 없습니다. (열 이름: 티커 / ticker / symbol)")
    items, skipped, seen = [], [], set()
    for _, row in df.iterrows():
        ticker = str(row[c_tic]).strip().upper() if pd.notna(row[c_tic]) else ""
        name   = str(row[c_nam]).strip() if c_nam is not None and pd.notna(row[c_nam]) else ""
        sector = str(row[c_sec]).strip() if c_sec is not None and pd.notna(row[c_sec]) else "미분류"
        if not ticker or ticker == "NAN":
            if name:
                skipped.append(name)
            continue
        if ticker in seen:
            continue
        seen.add(ticker)
        items.append({"섹터": sector, "티커": ticker, "종목명": name})
    return items, skipped

def _fetch_history_retry(ticker: str, tries: int = 3) -> pd.DataFrame:
    """엑셀 일괄 스캔용 조회. 요청 제한·일시적 네트워크 오류는 대기 후 재시도하고,
    빈 결과는 캐시를 거치지 않고 한 번 더 직접 조회한다(캐시된 빈 결과로 오판 방지)."""
    last_exc = None
    empty_retried = False
    for n in range(tries):
        try:
            raw = fetch_history(ticker) if n == 0 else yf.Ticker(ticker).history(period="1y")
            if raw is not None and not raw.empty:
                return raw
            last_exc = None
            if empty_retried:
                return pd.DataFrame()
            empty_retried = True
        except Exception as e:
            last_exc = e
            if not _classify_error(e).startswith(("요청 제한", "네트워크")):
                raise
        time.sleep(1.5 * (n + 1))
    if last_exc is not None:
        raise last_exc
    return pd.DataFrame()


def scan_ticker_for_excel(item: dict, usd_krw: float, with_events: bool = False) -> dict:
    """한 종목을 분석해 표 한 줄(dict)로 반환. 실패해도 예외 대신 상태 문구를 담아 반환."""
    ticker = item["티커"]
    row = {"섹터": item["섹터"], "티커": ticker, "종목명": item.get("종목명", ""), "상태": "오류"}
    try:
        raw = _fetch_history_retry(ticker)
        if raw is None or raw.empty or len(raw) < 2:
            row["상태"] = "데이터 없음(티커 확인)"
            return row
        vol_3d = float(raw["Volume"].tail(3).mean())
        vol_3m_w = raw["Volume"].tail(63) if len(raw) >= 20 else raw["Volume"]
        vol_3m = float(vol_3m_w.mean())
        surge = round(vol_3d / vol_3m, 2) if vol_3m > 0 else None

        h = calc_indicators(raw.dropna())
        t, y = h.iloc[-1], h.iloc[-2]
        close, prev = float(t["Close"]), float(y["Close"])
        pct = (close - prev) / prev * 100 if prev else 0.0
        vol_ma20 = _vol_ma20_prev(h)
        vol_r  = float(t["Volume"]) / float(vol_ma20) * 100
        vol_dd = (float(t["Volume"]) / float(y["Volume"]) * 100) if y["Volume"] else 0.0
        rsi = float(t["RSI"]) if pd.notna(t["RSI"]) else None
        fx = 1.0 if _is_krw_ticker(ticker) else usd_krw
        tv_eok = round(close * float(t["Volume"]) * fx / 100_000_000, 1)
        gap = (float(t["Open"]) - prev) / prev * 100 if prev else 0.0

        m20 = calc_ma20_breakout(h)   # 20일선이격(%) 열에도 쓰이므로 신호 표시 여부와 상관없이 계산

        signals = []
        if vol_r >= 200: signals.append("거래량")
        if surge is not None and surge >= 5: signals.append("3일5배")
        # 스윙용 신호(MACD·과매도·120일선·20일선)는 SHOW_SWING_SIGNALS=True일 때만 표시
        if SHOW_SWING_SIGNALS:
            if pd.notna(t["MACD"]) and pd.notna(t["MACD_SIG"]) and pd.notna(y["MACD"]) and pd.notna(y["MACD_SIG"]) \
                    and t["MACD"] > t["MACD_SIG"] and y["MACD"] <= y["MACD_SIG"]:
                signals.append("MACD")
            if rsi is not None and rsi <= 35: signals.append("과매도")
            if pd.notna(t["MA120"]) and pd.notna(y["MA120"]) and close > t["MA120"] and prev <= y["MA120"]:
                signals.append("120일선")
            if m20["breakout"]:
                signals.append("20일선" + ("+량" if m20["vol_confirm"] else ""))
        float_turn, catalyst_txt = None, None
        if with_events:        # 뉴스·공시·유통주식수 조회가 종목당 추가되어 기본은 꺼 둠
            signals.extend(detect_corporate_events(ticker)["signals"])
            float_turn = calc_float_turnover(ticker, t["Volume"])
            catalyst_txt = catalyst_summary_text(ticker)
        if gap >= 5: signals.append("갭업")

        # 급등 전 매집·돌파 임박 예측 점수 (이미 급등한 종목은 상한 30점)
        _pb = calc_prebreakout_score(h)
        score = _pb.get("score")
        pb_stage = _pb.get("stage", "—")
        row.update({
            "상태": "정상", "통화": "₩" if _is_krw_ticker(ticker) else "$",
            "현재가": round(close, 2), "등락률(%)": round(pct, 2), "돌파임박점수": score, "단계": pb_stage,
            "거래량(MA20대비%)": round(vol_r, 0), "3일/3개월 거래량배율": surge,
            "RSI": round(rsi, 1) if rsi is not None else None,
            "20일선이격(%)": round(m20["gap_pct"], 1) if m20["gap_pct"] is not None else None,
            "거래대금(억원)": tv_eok, "신호": " ".join(signals) if signals else "—",
            "플로트회전(%)": float_turn, "재료": catalyst_txt,
        })
    except Exception as _e:
        _log_err("excel_scan:" + ticker, _e)
        row["상태"] = "오류: " + _classify_error(_e)
    return row

def _excel_results_to_bytes(df_all: pd.DataFrame, df_sector: pd.DataFrame) -> bytes:
    import io
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df_all.to_excel(xw, sheet_name="전체결과", index=False)
        df_sector.to_excel(xw, sheet_name="섹터요약", index=False)
    return buf.getvalue()

def render_excel_scan_results():
    data = st.session_state.get("excel_scan")
    if not data:
        return
    rows = data["rows"]
    df = pd.DataFrame(rows)
    ok = df[df["상태"] == "정상"].copy()
    bad = df[df["상태"] != "정상"]
    sig = ok[ok["신호"] != "—"] if not ok.empty else ok

    st.markdown(f"""
    <div class="scan-header">
        <span class="scan-title">엑셀 종목 일괄 분석 &nbsp;·&nbsp; {len(ok)}/{len(df)}개 종목 분석 완료</span>
        <span style="font-size:0.82rem;font-weight:700;">신호 {len(sig)}건 · 오류 {len(bad)}건</span>
    </div>
    """, unsafe_allow_html=True)

    if len(bad):
        _reasons = bad["상태"].value_counts()
        st.caption("분석 실패 사유: " + " · ".join(f"{k} {v}건" for k, v in _reasons.items()))

    if data.get("skipped"):
        st.warning("티커가 비어 있어 건너뛴 종목 " + str(len(data["skipped"])) + "개: " + ", ".join(data["skipped"]))

    if ok.empty:
        st.error("분석된 종목이 없습니다. 티커를 확인해 주세요.")
    else:
        g = ok.groupby("섹터")
        sector_df = pd.DataFrame({
            "종목수": g.size(),
            "평균 등락률(%)": g["등락률(%)"].mean().round(2),
            "평균 돌파임박점수": g["돌파임박점수"].mean().round(1),
            "신호 종목수": g.apply(lambda x: int((x["신호"] != "—").sum())),
            "최고점수 종목": g.apply(lambda x: x.loc[x["돌파임박점수"].idxmax(), "티커"]),
        }).reset_index().sort_values("평균 돌파임박점수", ascending=False)
        st.markdown("**섹터 요약** (평균 돌파임박점수 높은 순)")
        st.dataframe(sector_df, use_container_width=True, hide_index=True)

        if not sig.empty:
            chips = "".join(f'<span class="signal-chip">{_safe_html(r["티커"])} {_safe_html(r["신호"])}</span>' for _, r in sig.iterrows())
            st.markdown(f"""
            <div class="alert-banner"><div class="alert-icon">!</div>
            <div><div class="alert-title">신호 감지 종목</div><div class="alert-signals">{chips}</div></div></div>
            """, unsafe_allow_html=True)

        show_cols = ["티커", "종목명", "통화", "현재가", "등락률(%)", "돌파임박점수", "단계", "거래량(MA20대비%)",
                     "3일/3개월 거래량배율", "RSI", "20일선이격(%)", "거래대금(억원)", "플로트회전(%)", "재료", "신호"]
        # 뉴스·이벤트 조회를 끈 스캔에서는 플로트회전/재료 열이 비어 있으므로 값이 하나도 없는 열은 숨긴다
        show_cols = [c for c in show_cols if c in ok.columns and not ok[c].isna().all()]
        order = sector_df["섹터"].tolist()
        for sec in order:
            part = ok[ok["섹터"] == sec].sort_values("돌파임박점수", ascending=False)
            label = f"{sec} · {len(part)}종목 · 평균 {part['등락률(%)'].mean():+.2f}%"
            with st.expander(label, expanded=False):
                st.dataframe(
                    part[show_cols], use_container_width=True, hide_index=True,
                    column_config={
                        "현재가": st.column_config.NumberColumn(format="%.2f"),
                        "등락률(%)": st.column_config.NumberColumn(format="%+.2f%%"),
                        "20일선이격(%)": st.column_config.NumberColumn(format="%+.1f%%"),
                        "돌파임박점수": st.column_config.NumberColumn(format="%.1f", help="급등 전 매집·돌파 임박 예측 점수"),
                        "거래량(MA20대비%)": st.column_config.NumberColumn(format="%d%%"),
                        "3일/3개월 거래량배율": st.column_config.NumberColumn(format="%.1f배"),
                        "거래대금(억원)": st.column_config.NumberColumn(format="%.1f"),
                    },
                )

    if not bad.empty:
        with st.expander(f"분석 못 한 종목 {len(bad)}개 (티커 확인 필요)"):
            st.dataframe(bad[["섹터", "티커", "종목명", "상태"]], use_container_width=True, hide_index=True)

    if not ok.empty:
        st.download_button(
            "결과 엑셀로 내려받기", key="dl_excel_scan",
            data=_excel_results_to_bytes(df, sector_df),
            file_name="섹터별_분석결과.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    if st.button("엑셀 분석 결과 닫기", key="close_excel_scan"):
        st.session_state["excel_scan"] = None
        st.rerun()
    st.markdown("---")

render_excel_scan_results()
# ════════════════════════════════════════════════════════════════
# Part 9 / 사이드바 (설정 · 토글 · 엑셀 업로드 · 티커 입력 · 즐겨찾기 · 키 설정 · 매물대 파라미터)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 사이드바 — 티커 입력 및 파라미터
# ════════════════════════════════════════════════════════════════
st.sidebar.header("주식 분석 설정")

# ── 즐겨찾기 목록 ────────────────────────────────────────────────
if st.session_state.favorites:
    st.sidebar.markdown("---")
    fav_count = len(st.session_state.favorites)
    # 목록이 길어져도 사이드바 공간을 차지하지 않도록 접이식(기본 접힘)으로 표시
    with st.sidebar.expander("즐겨찾기", expanded=False):
        st.caption(f"총 {fav_count}개 · 티커를 누르면 입력창에 채워집니다")
        for idx, fav in enumerate(st.session_state.favorites):
            fav_col, up_col, down_col, del_col = st.columns([3, 1, 1, 1])
            with fav_col:
                with st.container(key=f"fav_ticker_{idx}"):
                    if st.button(fav, key=f"fav_{fav}", use_container_width=True):
                        st.session_state.selected_ticker = fav
                        st.rerun()
            with up_col:
                with st.container(key=f"fav_action_up_{idx}"):
                    if st.button("▲", key=f"up_{fav}", use_container_width=True,
                                 help="위로 이동", disabled=(idx == 0)):
                        favs = st.session_state.favorites
                        favs[idx - 1], favs[idx] = favs[idx], favs[idx - 1]
                        save_favorites(favs)
                        st.rerun()
            with down_col:
                with st.container(key=f"fav_action_down_{idx}"):
                    if st.button("▼", key=f"down_{fav}", use_container_width=True,
                                 help="아래로 이동", disabled=(idx == fav_count - 1)):
                        favs = st.session_state.favorites
                        favs[idx + 1], favs[idx] = favs[idx], favs[idx + 1]
                        save_favorites(favs)
                        st.rerun()
            with del_col:
                with st.container(key=f"fav_action_del_{idx}"):
                    if st.button("×", key=f"del_{fav}", use_container_width=True, help=f"{fav} 삭제"):
                        st.session_state.favorites.remove(fav)
                        save_favorites(st.session_state.favorites)
                        st.rerun()

    # ── 즐겨찾기 일괄 스캔 ───────────────────────────────────────
    st.sidebar.markdown("")
    if st.sidebar.button("즐겨찾기 전체 스캔", use_container_width=True,
                         help="즐겨찾기 종목을 한 번에 분석합니다"):
        scan_data  = []
        total      = len(st.session_state.favorites)
        progress   = st.sidebar.progress(0, text="스캔 중...")
        done_count = [0]   # 리스트로 감싸 클로저에서 변경 가능하게
        usd_krw    = fetch_usd_to_krw()   # 급등주 검색기와 동일한 거래대금 환산 기준

        def _scan_one(fav_ticker: str) -> dict:
            try:
                fav_hist = fetch_history(fav_ticker)
                if not fav_hist.empty and len(fav_hist) >= 2:
                    fav_hist   = calc_indicators(fav_hist.dropna())
                    t          = fav_hist.iloc[-1]
                    y          = fav_hist.iloc[-2]
                    pct        = (t['Close'] - y['Close']) / y['Close'] * 100
                    vol_ma20   = _vol_ma20_prev(fav_hist)
                    vol_r      = (t['Volume'] / vol_ma20) * 100
                    vol_ratio  = (t['Volume'] / y['Volume'] * 100) if y['Volume'] else 0
                    rsi        = t['RSI']
                    macd_cross = t['MACD'] > t['MACD_SIG'] and y['MACD'] <= y['MACD_SIG']
                    gap_up_pct = (t['Open'] - y['Close']) / y['Close'] * 100
                    trading_value_eok = round((t['Close'] * t['Volume'] * usd_krw) / 100_000_000, 1)

                    float_turn = calc_float_turnover(fav_ticker, t['Volume'])   # 플로트 회전율(%)
                    signals = []
                    if vol_r  >= 200:  signals.append("거래량")
                    # 스윙용 신호는 SHOW_SWING_SIGNALS=True일 때만 표시
                    if SHOW_SWING_SIGNALS:
                        if macd_cross:     signals.append("MACD")
                        if rsi    <= 35:   signals.append("과매도")
                        if t['Close'] > t['MA120'] and y['Close'] <= y['MA120']:
                                           signals.append("120일선")
                        _m20 = calc_ma20_breakout(fav_hist)
                        if _m20["breakout"]:
                            signals.append("20일선" + ("+량" if _m20["vol_confirm"] else ""))
                    signals.extend(detect_corporate_events(fav_ticker)["signals"])
                    if gap_up_pct >= 5:
                                       signals.append("갭업")
                    alert = " ".join(signals) if signals else "—"

                    _pb = calc_prebreakout_score(fav_hist)      # 급등 전 매집·돌파 임박 예측 점수
                    score = _pb.get("score")
                    pb_stage = _pb.get("stage", "—")

                    return {
                        "티커":      fav_ticker,
                        "현재가":    f"${t['Close']:.2f}",
                        "등락(%)":   f"{pct:+.2f}%",
                        "돌파임박":  f"{score:.0f} ({pb_stage})" if score is not None else "—",
                        "거래량(MA비)": _fmt_vol_ratio(vol_r),
                        "RSI":       f"{rsi:.1f}",
                        "플로트회전": f"{float_turn:.0f}%" if float_turn is not None else "—",
                        "재료":      catalyst_summary_text(fav_ticker),
                        "신호":    alert,
                        "_pct": pct, "_volr": vol_r, "_gap": gap_up_pct,
                    }
            except Exception as _e:
                _log_err("favorites_scan:" + fav_ticker, _e)
                return {"티커": fav_ticker, "현재가": f"오류({_classify_error(_e)})", "등락(%)": "-",
                        "돌파임박": "-", "거래량(MA비)": "-", "RSI": "-", "신호": "-"}
            return {"티커": fav_ticker, "현재가": "데이터 없음", "등락(%)": "-",
                    "돌파임박": "-",
                    "거래량(MA비)": "-", "RSI": "-", "신호": "-"}

        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(_scan_one, t): t for t in st.session_state.favorites}
            for future in as_completed(futures):
                scan_data.append(future.result())
                done_count[0] += 1
                progress.progress(done_count[0] / total, text=f"스캔 중... ({done_count[0]}/{total})")

        progress.empty()
        # 티커 순서 유지
        order = {t: i for i, t in enumerate(st.session_state.favorites)}
        scan_data.sort(key=lambda r: order.get(r["티커"], 999))

        flags = []
        for r in scan_data:
            try:
                flags.append(is_surge_candidate(r.get("_pct", 0), r.get("_volr", 0), r.get("_gap", 0)))
            except Exception:
                flags.append(False)
        attach_beams(scan_data, "티커", "신호", flags)
        for r in scan_data:
            for k in ("_pct", "_volr", "_gap"):
                r.pop(k, None)   # 표에 나오지 않게 제거

        st.session_state.scan_results = scan_data
        st.rerun()
else:
    st.sidebar.markdown("---")
    st.sidebar.caption("저장 버튼으로 즐겨찾기를 추가하세요")

# ════════════════════════════════════════════════════════════════
# AI 차트 해석 — Gemini API 키 설정
# 키는 st.secrets 또는 세션 입력으로만 사용하며 서버 파일에 저장하지 않는다.
# ════════════════════════════════════════════════════════════════
st.sidebar.markdown("---")
_settings = st.sidebar.expander("설정 · 제외 필터 · 엑셀 · AI 키 · 매물대", expanded=False)
with _settings:
    st.markdown("**용어 설명**")
    st.markdown(
        "- **플로트**: 실제로 거래될 수 있는 유통 주식 수. 적을수록 작은 호재에도 가격이 크게 움직입니다.\n"
        "- **프리마켓 갭**: 전일 종가 대비 프리마켓(오전 4시~9시 30분) 가격의 변동률.\n"
        "- **VWAP**: 거래량을 가중치로 한 평균 거래 가격. 보통 매매 단가의 기준선으로 참고합니다.\n"
        "- **거래량 급증 배율**: 최근 3일 평균 거래량 ÷ 최근 3개월 평균 거래량.\n"
        "- **예측 점수 (임박·준비·관찰)**: 급등 전 매집·돌파 가능성을 0~100점으로 매긴 점수. 75점 이상 임박, 60점 이상 준비, 45점 이상 관찰.\n"
        "- **등급 A·B·C**: 스캐너 셋업 점수 기준 A 75점 이상, B 60점 이상, C 45점 이상.\n"
        "- **역분할(리버스 스플릿)**: 주식 수를 줄여 주당 가격을 올리는 조치.\n"
        "- **매물대**: 과거에 거래가 많이 몰렸던 가격대. 가격이 다시 오를 때 매도 물량이 나올 수 있는 구간으로 참고합니다."
    )
with _settings:
    st.markdown("**제외 필터**")
    st.checkbox(
        "상장폐지 확정 종목 제외", key="excl_delisted",
        help="Form 25·15 공시, 상장폐지 확정 뉴스, 청산, OTC 이전 종목을 검색기·스캐너 순위에서 뺍니다 (뉴스·공시 키워드 기반)")
    st.checkbox(
        "피인수(합병 확정) 종목 제외", key="excl_acquired",
        help="'to be acquired / all-cash deal' 등 인수가 확정돼 가격이 고정된 종목을 순위에서 뺍니다 (변동성이 낮고 거래량이 몰려 '급등 전' 패턴처럼 보이는 오탐 방지)")
with _settings:
    st.markdown("**엑셀 종목 일괄 분석**")
    st.caption("섹터·티커가 들어 있는 엑셀(.xlsx)을 올리면 전 종목을 한 번에 분석해 섹터별로 정리합니다. "
               "('종목' 시트의 섹터/티커 열을 사용, 티커가 빈 줄은 건너뜀)")
    _xl_file = st.file_uploader("엑셀 파일", type=["xlsx"], key="excel_watchlist_upload")
    _xl_events = st.checkbox("합병·인수·파산 이벤트 포함 (느림)", value=False, key="excel_scan_events",
                             help="종목마다 뉴스·SEC 공시를 추가로 조회합니다. 종목이 많으면 시간이 오래 걸리고 요청 제한에 걸릴 수 있습니다.")
    if _xl_file is not None and st.button("엑셀 종목 전체 분석", key="run_excel_scan", use_container_width=True):
        try:
            _items, _skipped = parse_watchlist_excel(_xl_file)
        except Exception as _e:
            st.error(f"엑셀을 읽지 못했습니다: {_e}")
            _items, _skipped = [], []
        if _items:
            _items = _items[:400]
            _prog = st.progress(0, text="분석 중...")
            _usd = fetch_usd_to_krw()
            _rows, _done = [], 0
            with ThreadPoolExecutor(max_workers=8) as _ex:
                _futs = [_ex.submit(scan_ticker_for_excel, it, _usd, _xl_events) for it in _items]
                for _f in as_completed(_futs):
                    _rows.append(_f.result())
                    _done += 1
                    _prog.progress(_done / len(_items), text=f"분석 중... {_done}/{len(_items)}")
            _prog.empty()
            st.session_state["excel_scan"] = {"rows": _rows, "skipped": _skipped}
            st.rerun()

with _settings:
    st.markdown("**AI 차트 해석 설정**")
    _secret_key = ""
    try:
        _secret_key = st.secrets.get("GEMINI_API_KEY", "")
    except Exception:
        _secret_key = ""
    if _secret_key:
        st.session_state["gemini_api_key"] = _secret_key
        st.caption("API 키가 앱 설정(secrets)에 등록되어 있습니다.")
    else:
        st.text_input(
            "Google AI (Gemini) API 키",
            type="password",
            key="gemini_api_key",
            help="aistudio.google.com/apikey 에서 무료로 발급받은 API 키를 입력하세요. "
                 "입력한 키는 저장되지 않고 현재 세션에서만 사용됩니다.",
            placeholder="AIza...",
        )
        st.caption("이 브라우저 세션에서만 사용되며 서버에 저장되지 않습니다. "
                   "무료 티어(분당 요청 제한)로 충분히 사용 가능합니다.")

# ════════════════════════════════════════════════════════════════
# 악성매물대(저항선) 분석 파라미터 — 사이드바에서 조절 가능
# ════════════════════════════════════════════════════════════════
st.sidebar.markdown("---")
with _settings:
    st.markdown("**매물대 분석 설정**")
    supply_lookback_days = st.slider(
        "분석 기간 (거래일)", min_value=60, max_value=504, value=120, step=6,
        help="최근 몇 거래일의 거래량을 매물대 계산에 반영할지 설정합니다. "
             "값이 클수록 장기 매물대까지 포착하지만 최근 흐름 반영은 약해집니다."
    )
    supply_n_bins = st.slider(
        "가격 구간 개수 (Bin)", min_value=15, max_value=80, value=40, step=5,
        help="가격 범위를 몇 개 구간으로 나눌지 설정합니다. 값이 클수록 "
             "매물대가 더 촘촘하게(좁은 가격대로) 표시됩니다."
    )
    supply_heavy_mult = st.slider(
        "매물대 판정 민감도 (평균 대비 배수)", min_value=1.0, max_value=2.5, value=1.3, step=0.1,
        help="평균 거래량 대비 몇 배 이상 몰려 있어야 매물대로 판정할지 설정합니다. "
             "값이 작을수록 더 많은 구간이 매물대로 잡힙니다."
    )
    supply_max_zones = st.slider(
        "표시할 매물대 개수", min_value=2, max_value=8, value=4, step=1,
    )
    # ════════════════════════════════════════════════════════════════
# Part 10 / 메인 화면 렌더링 함수 (요약 카드 · 기술적 분석 · 히트맵 · 검색기 · 뉴스)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 렌더링 함수 — 상단 주요 지표 요약
# ════════════════════════════════════════════════════════════════
def _v5d_stat(label: str, value: str, note: str = "", cls: str = "") -> str:
    """상세 화면 스탯 셀 1개 (라벨 · 큰 수치 · 짧은 보조 문구). 값은 호출부에서 포맷/이스케이프 완료 상태로 받는다."""
    note_html = f'<div class="v5d-note">{note}</div>' if note else ""
    return (f'<div class="v5d-stat"><div class="v5d-label">{label}</div>'
            f'<div class="v5d-value {cls}">{value}</div>{note_html}</div>')


def _v5d_card(title: str, body_html: str, sub: str = "", risk: bool = False) -> str:
    """상세 화면 카드 1장 (제목 + 본문). risk=True면 하락 파랑 왼쪽 바."""
    sub_html = f'<span class="v5d-sub">{sub}</span>' if sub else ""
    cls = "v5d-card v5d-card-risk" if risk else "v5d-card"
    return f'<div class="{cls}"><div class="v5d-title"><span>{title}</span>{sub_html}</div>{body_html}</div>'


def _v5d_row(dot: str, text_html: str) -> str:
    """카드 안 한 줄 행. dot: up(빨강)/down(파랑)/neu(회색)."""
    dot_cls = {"up": "v5d-dot v5d-dot-up", "down": "v5d-dot v5d-dot-down"}.get(dot, "v5d-dot")
    return f'<div class="v5d-row"><div class="{dot_cls}"></div><div>{text_html}</div></div>'


def build_top_summary_cards_html(today_data, yesterday_data, df_calculated, vol_ma20_ratio, score=None) -> tuple:
    """상단 핵심 지표 스탯 셀 HTML을 (앞쪽 그룹, 뒤쪽 그룹) 튜플로 반환.

    render_technical_analysis()의 '핵심 지표' 카드 그리드 앞/뒤에 끼워 넣어
    현재가 → 거래량(MA20 대비) → 당일 거래량 → 시가총액 → 유통주식수 →
    52주 최고/최저 → RSI 순서를 만든다. 돌파 임박 점수는 바로 위 히어로
    카드에 크게 표시되므로 여기서 중복 표시하지 않는다(score 인자는 호환용)."""
    price_chg   = ((today_data['Close'] - yesterday_data['Close']) / yesterday_data['Close']) * 100
    current_rsi = df_calculated['RSI'].iloc[-1]
    rsi_status  = "과매수" if current_rsi >= 70 else ("과매도" if current_rsi <= 30 else "보통")

    pct_cls   = "v5d-up" if price_chg >= 0 else "v5d-down"
    pct_arrow = "▲" if price_chg >= 0 else "▼"
    rsi_cls   = "v5d-down" if current_rsi >= 70 else ("v5d-up" if current_rsi <= 30 else "")
    vol_word  = "폭증" if vol_ma20_ratio >= 200 else ("보통" if vol_ma20_ratio >= 80 else "저조")

    front_html = (
        _v5d_stat("현재가", f'${today_data["Close"]:.2f}',
                  f'<span class="{pct_cls}">{pct_arrow} {abs(price_chg):.2f}%</span>')
        + _v5d_stat("거래량 · MA20 대비", _fmt_vol_ratio(vol_ma20_ratio),
                    f'<span class="{"v5d-up" if vol_ma20_ratio >= 200 else ""}">{vol_word}</span>')
        + _v5d_stat("당일 거래량", f'{int(today_data["Volume"]):,}주')
    )
    end_html = _v5d_stat("RSI (14)", f"{current_rsi:.1f}",
                         f'<span class="{rsi_cls}">{rsi_status}</span>')
    return front_html, end_html


# ════════════════════════════════════════════════════════════════
# 렌더링 함수 — 기술적 분석
# ════════════════════════════════════════════════════════════════
# ════════════════════════════════════════════════════════════════
# 단타 보조 분석 — 시간보정 RVOL · 플로트 회전율 · 가까운 저항 · ATR 손절/손익비
# ════════════════════════════════════════════════════════════════
@st.cache_data(ttl=120, show_spinner=False)
def calc_time_adjusted_rvol(ticker: str) -> dict:
    """같은 시각까지의 평균 누적 거래량 대비 오늘 누적 거래량(시간보정 상대거래량, RVOL).

    왜 필요한가? 일봉 기준 "오늘 거래량 ÷ 20일 평균 일 거래량"은 장 초반에 항상 낮게 나옵니다.
    그래서 최근 며칠의 1분봉을 받아 "지금 시각(예: 10:15)까지의 누적 거래량"끼리 비교합니다.
    (yfinance 1분봉은 최근 약 5거래일만 제공되므로 평균은 '최근 4~5일 평균'입니다 — 30일 평균이 아님)
    반환: {"rvol": 배수, "cutoff": "HH:MM", "n_days": 비교한 일수} / 계산 불가 시 {}
    """
    try:
        raw = yf.Ticker(ticker).history(period="5d", interval="1m", prepost=False)
    except Exception as _e:
        _log_err("calc_time_adjusted_rvol:" + ticker, _e)
        return {}
    if raw is None or raw.empty:
        return {}
    raw.index = pd.to_datetime(raw.index)
    days = sorted(set(raw.index.date))
    if len(days) < 2:
        return {}
    today_df = raw[raw.index.date == days[-1]]
    cutoff = today_df.index.max().time()          # 오늘 데이터의 마지막 시각
    today_cum = float(today_df["Volume"].sum())
    prev_cums = []
    for d in days[:-1]:
        day_df = raw[raw.index.date == d]
        v = float(day_df[day_df.index.time <= cutoff]["Volume"].sum())   # 같은 시각까지만 합산
        if v > 0:
            prev_cums.append(v)
    if not prev_cums:
        return {}
    avg_cum = sum(prev_cums) / len(prev_cums)
    return {"rvol": today_cum / avg_cum, "cutoff": cutoff.strftime("%H:%M"), "n_days": len(prev_cums)}


def calc_atr(hist: pd.DataFrame, period: int = 14) -> float:
    """ATR(평균 진폭): 하루 평균 얼마나 움직이는지($). 손절폭을 잡는 기준으로 사용."""
    h, l, c = hist["High"], hist["Low"], hist["Close"]
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.rolling(period, min_periods=5).mean().iloc[-1]
    return float(atr) if pd.notna(atr) else 0.0


def calc_near_resistances(ticker: str, price: float, today, yesterday) -> list:
    """현재가 위쪽의 가까운 저항 후보(전일 고가·당일 고가·프리마켓 고가·라운드 넘버)를 가까운 순으로 반환.
    반환: [(이름, 가격), ...]  — 1년치 매물대보다 단타에서 더 먼저 부딪히는 가격대입니다."""
    levels = [("전일 고가", float(yesterday["High"])), ("당일 고가", float(today["High"]))]
    try:
        intr = fetch_intraday_5min(ticker)
        if not intr.empty and "Session" in intr.columns:
            mins = intr.index.hour * 60 + intr.index.minute
            pre = intr[(intr["Session"] == "EXT") & (mins < 570)]    # 09:30(ET) 이전 = 프리마켓
            if not pre.empty:
                levels.append(("프리마켓 고가", float(pre["High"].max())))
    except Exception as _e:
        _log_err("calc_near_resistances", _e)
    import math
    levels.append((f"라운드 ${math.floor(price) + 1}", float(math.floor(price) + 1)))
    five = (math.floor(price / 5) + 1) * 5
    levels.append((f"라운드 ${five}", float(five)))
    # 현재가보다 0.1% 이상 위에 있는 것만, 가까운 순으로 정렬하고 같은 가격은 하나만 남긴다
    above = sorted([x for x in levels if x[1] > price * 1.001], key=lambda x: x[1])
    out, seen = [], set()
    for name, lv in above:
        key = round(lv, 2)
        if key not in seen:
            seen.add(key)
            out.append((name, lv))
    return out


def calc_premarket_summary(ticker: str, hist: pd.DataFrame) -> dict:
    """프리마켓(04:00~09:30 ET) 갭 %, 누적 거래량, 고가를 계산. 프리마켓 거래가 없으면 {}.

    전일 종가 기준을 잡을 때 주의: 장 시작 전에는 일봉의 마지막 행이 '어제'이고,
    장이 열린 뒤에는 마지막 행이 '오늘'이라서 하루 앞의 행을 전일 종가로 써야 합니다.
    그래서 5분봉의 날짜와 일봉 마지막 날짜를 비교해 전일 종가를 고릅니다."""
    try:
        intr = fetch_intraday_5min(ticker)
        if intr.empty or "Session" not in intr.columns or len(hist) < 2:
            return {}
        mins = intr.index.hour * 60 + intr.index.minute
        pre = intr[(intr["Session"] == "EXT") & (mins < 570)]
        if pre.empty:
            return {}
        intr_date = intr.index[-1].date()
        last_daily_date = pd.to_datetime(hist.index[-1]).date()
        prev_close = float(hist["Close"].iloc[-1] if last_daily_date < intr_date else hist["Close"].iloc[-2])
        if prev_close <= 0:
            return {}
        last_px = float(pre["Close"].iloc[-1])
        return {"gap": (last_px / prev_close - 1) * 100, "volume": int(pre["Volume"].sum()),
                "high": float(pre["High"].max()), "prev_close": prev_close}
    except Exception as _e:
        _log_err("calc_premarket_summary:" + ticker, _e)
        return {}


def render_daytrade_panel(ticker: str, hist, today, yesterday, info: dict):
    """단타 보조 분석 카드: 핵심 수치는 스탯 그리드, 재료·저항·경고는 행으로 표시.
    계산·판정 기준은 기존과 동일하고 표시 형태만 바꾼다."""
    price = float(today["Close"])
    stats = []   # (라벨, 수치, 보조 문구, 색상 클래스)
    rows = []    # (dot, HTML) — 경고·재료·저항처럼 문장형인 항목

    # 0) 단타 셋업 등급 (재료×수급×진입위치×손익비×거래가능성, 게이트 적용)
    su = compute_setup_for_ticker(ticker)
    if su:
        cap_txt = f" · 상한 {su['cap']}점({_safe_html(su['cap_reason'])})" if su.get("cap") else ""
        stats.append(("단타 셋업", f"{su['grade']}등급 · {su['score']:.0f}점",
                      f"{_safe_html(su['setup'])}{cap_txt} — {_safe_html(su['why'])}",
                      "v5d-up" if su["grade"] in ("A", "B") else ""))
        if su.get("warn"):
            rows.append(("down", f"<strong>경고</strong> {_safe_html(su['warn'])}"))

    # 1) 시간보정 RVOL
    rv = calc_time_adjusted_rvol(ticker)
    if rv:
        stats.append(("시간보정 RVOL", f"{rv['rvol']:.1f}배",
                      f"{rv['cutoff']}까지 누적 · 최근 {rv['n_days']}일 같은 시각 평균 대비 "
                      f"(5배 이상이면 강한 수급)",
                      "v5d-up" if rv["rvol"] >= 5 else ""))
    else:
        stats.append(("시간보정 RVOL", "—", "1분봉 데이터를 가져오지 못했습니다", ""))

    # 1-2) 프리마켓 갭 · 거래량 (기준: 전일 종가 대비 프리마켓 마지막 가격)
    pm = calc_premarket_summary(ticker, hist)
    if pm:
        pm_ok = pm["gap"] >= 5 and pm["volume"] >= 200_000
        stats.append(("프리마켓 갭", f"{pm['gap']:+.1f}%",
                      f"거래량 {pm['volume']:,}주 · 고가 ${pm['high']:.2f} · "
                      f"전일 종가 ${pm['prev_close']:.2f} 대비"
                      f"{' · 갭 +5% · 거래량 20만 주 이상 충족' if pm_ok else ''}",
                      "v5d-up" if pm_ok else ("v5d-down" if pm["gap"] < 0 else "")))
    else:
        stats.append(("프리마켓 갭", "—", "프리마켓 거래 데이터 없음 (프리마켓 시간이 아니거나 거래 없음)", ""))

    # 2) 유통주식수 · 플로트 회전율 · 시총
    fl = info.get("floatShares") or 0
    if fl:
        turn = float(today["Volume"]) / fl * 100
        low_float = fl <= 20_000_000
        stats.append(("플로트 회전율", f"{turn:.0f}%",
                      f"유통주식 {fl / 10_000:,.0f}만 주"
                      f"{' (2천만 이하 · 저유통)' if low_float else ''} · 당일 거래량 ÷ 유통주식수",
                      "v5d-up" if (low_float and turn >= 100) else ""))
    else:
        stats.append(("플로트 회전율", "—", "유통주식수 정보 없음 — 계산할 수 없습니다", ""))
    mc = info.get("marketCap") or 0
    if mc:
        stats.append(("시가총액", f"${mc / 1_000_000:,.0f}M", "약 기준", ""))

    # 3) 공매도 비율 · 호가 스프레드 (공매도 데이터는 갱신이 느려 참고용)
    spf = info.get("shortPercentOfFloat")
    if spf:
        stats.append(("공매도 비율", f"{spf * 100:.1f}%",
                      "유통주식 대비 · 갱신 느림 · 참고용",
                      "v5d-down" if spf >= 0.2 else ""))
    bid, ask = info.get("bid") or 0, info.get("ask") or 0
    if bid and ask and ask >= bid:
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        stats.append(("호가 스프레드", f"{spread:.2f}%", "넓을수록 체결 손실 큼",
                      "v5d-down" if spread >= 1 else ""))

    # 4) 재료(뉴스) 종류와 신선도 — 재료 없이 움직이는 종목은 끝나는 시점을 알 수 없어 위험
    cats = detect_catalysts(ticker)
    if cats:
        seen, shown = set(), []
        for c in cats:
            if c["key"] in seen:
                continue
            seen.add(c["key"])
            shown.append(c)
        for c in shown[:3]:
            title = _safe_html(c["title"])[:80]
            link = _safe_url(c["link"])
            if link:
                title = f'<a href="{link}" target="_blank" rel="noopener">{title}</a>'
            if not c["good"]:
                dot = "down"
            else:
                dot = "up" if c["hours"] <= 24 else "neu"
            rows.append((dot, f"<strong>{c['label']}</strong> · {c['age']} — {title}"))
    else:
        rows.append(("neu", "최근 7일 안에 분류된 재료(FDA·계약·실적·오퍼링·애널리스트) 뉴스 없음 — "
                            "재료 없는 급등은 지속성을 확신하기 어렵습니다"))
    try:
        offs = fetch_offering_history(ticker)
        if offs:
            d = pd.to_datetime(offs[0].get("date"), errors="coerce", utc=True)
            if pd.notna(d):
                days_ago = max((pd.Timestamp.now(tz="UTC") - d).days, 0)
                if days_ago <= 30:
                    rows.append(("down" if days_ago <= 7 else "neu",
                                 f"<strong>오퍼링 관련 공시 {days_ago}일 전</strong> "
                                 f"({_safe_html(offs[0].get('type', ''))}) — 희석 위험, 원문 확인"))
    except Exception as _e:
        _log_err("render_daytrade_panel:offering", _e)

    # 5) 가까운 저항 + ATR 손절 / 손익비
    res = calc_near_resistances(ticker, price, today, yesterday)
    if res:
        chips = "".join(
            f'<span class="v5d-chip">{n} ${v:.2f} (+{(v / price - 1) * 100:.1f}%)</span>'
            for n, v in res[:4])
        rows.append(("neu", f'<strong>가까운 저항</strong>'
                            f'<div class="v5d-chips" style="margin-top:6px;">{chips}</div>'))
    atr = calc_atr(hist)
    if atr > 0:
        stop = max(price - atr, 0.0)
        note = f"ATR 1배 손절가 ${stop:.2f} (-{atr / price * 100:.1f}%)"
        rr_cls = ""
        if res:
            rr = (res[0][1] - price) / atr
            note += f" · 첫 저항({res[0][0]})까지 손익비 {rr:.1f} : 1"
            rr_cls = "v5d-up" if rr >= 2 else ""
        stats.append(("ATR (14)", f"${atr:.2f}", note, rr_cls))

    cells = "".join(_v5d_stat(label, value, note, cls) for label, value, note, cls in stats)
    body = f'<div class="v5d-grid">{cells}</div>'
    if rows:
        body += '<div style="margin-top:10px;">' + "".join(_v5d_row(d, t) for d, t in rows) + "</div>"
    body += ('<div class="v5d-foot">ATR 1배 손절과 손익비는 가격 변동폭 기준의 단순 계산입니다. '
             '실제 손절가는 본인 매매 계획에 맞게 정하세요.</div>')
    st.markdown(_v5d_card("단타 보조 분석", body), unsafe_allow_html=True)

def render_technical_analysis(ticker_input, hist, today, yesterday, vol_ratio,
                               vol_ma20_ratio, trading_value_krw_eok, threshold_eok,
                               high_52w, low_52w, spike_df=None, offering_list=None,
                               nasdaq_compliance=None, top_cards_front="", top_cards_end=""):
    """종목 상세 화면 — 주제별 카드로 표시한다 (계산·판정은 기존과 동일).

    순서: 신호·주의 → 핵심 지표 → 나스닥 $1 규정 → 수급·기술 지표 →
    매물대 저항 → 돌파 가능성 → 급등 전 매집 → 단타 보조 분석 →
    합병·인수·파산 신호 → 급등/오퍼링 이력.
    긴 설명 문장은 각 카드 아래 접이식(expander, 기본 접힘)에 그대로 둔다.
    top_cards_front/top_cards_end는 '핵심 지표' 카드 그리드의 앞/뒤 스탯 셀이다.
    """

    # ── 종목 정보 조회 (국적 판별 등에 사용) ─────────────────────
    info = fetch_ticker_info(ticker_input)
    country = str(info.get("country") or "").strip()
    is_china = country in {"China", "Hong Kong"}

    # ── 변수 계산 ────────────────────────────────────────────────
    pct_chg      = (today['Close'] - yesterday['Close']) / yesterday['Close'] * 100
    rsi_val      = today['RSI']
    macd_val     = today['MACD']
    macd_sig_val = today['MACD_SIG']
    macd_cross   = macd_val > macd_sig_val and yesterday['MACD'] <= yesterday['MACD_SIG']
    macd_dead    = macd_val < macd_sig_val and yesterday['MACD'] >= yesterday['MACD_SIG']
    gap_up_pct   = (today['Open'] - yesterday['Close']) / yesterday['Close'] * 100
    _ma20        = calc_ma20_breakout(hist)
    _events      = detect_corporate_events(ticker_input)

    # ── 급등 신호 ─────────────────────────────────────────────
    alert_signals = []
    if vol_ma20_ratio >= 200:    alert_signals.append(f"거래량 MA20 대비 {_fmt_vol_ratio(vol_ma20_ratio)}")
    # 아래 4개는 스윙용(느린) 신호라 SHOW_SWING_SIGNALS=True일 때만 칩에 표시한다
    if SHOW_SWING_SIGNALS and macd_cross:
        alert_signals.append("MACD 골든크로스")
    if SHOW_SWING_SIGNALS and rsi_val <= 35:
        alert_signals.append("RSI 과매도")
    if SHOW_SWING_SIGNALS and today['Close'] > today['MA120'] and yesterday['Close'] <= yesterday['MA120']:
        alert_signals.append("120일선 돌파")
    if SHOW_SWING_SIGNALS and _ma20["breakout"]:
        alert_signals.append("20일선 돌파" + (" (거래량 동반)" if _ma20["vol_confirm"] else ""))
    if pct_chg >= 5:             alert_signals.append(f"당일 +{pct_chg:.1f}%")
    if gap_up_pct >= 5:          alert_signals.append(f"갭업 시초가 +{gap_up_pct:.1f}%")

    # ── 이벤트 빔 (병합/인수/파산) ──────────────────────────────
    try:
        beam_events = detect_event_beams(get_beam_news(ticker_input))
    except Exception as _e:
        _log_err("beam_events", _e)
        beam_events = []
    is_surging = (pct_chg >= 5) or (vol_ma20_ratio >= 200) or (gap_up_pct >= 5)
    for ev in beam_events:
        if is_surging:
            tag = "" if ev["strong"] else " (관련 가능성)"
            alert_signals.append(f"{ev['kind']} 가능성{tag} — 뉴스+급등 동반")

    # ── 신호·주의 카드 (중국 기업 / 급등 신호 / 이벤트) ──────────
    banner_rows = ""
    if is_china:
        banner_rows += _v5d_row(
            "down", f"<strong>중국 기업</strong> (China-based Company) · 본사 소재지 {_safe_html(country)}"
                    f"<div class='v5d-note'>VIE 구조, 회계 투명성, 규제 리스크 등을 반드시 확인하세요</div>")
    if alert_signals:
        chips = "".join(f'<span class="v5d-chip">{_safe_html(sig)}</span>' for sig in alert_signals)
        banner_rows += _v5d_row(
            "up", f'<strong>급등 신호 감지</strong>'
                  f'<div class="v5d-chips" style="margin-top:6px;">{chips}</div>')
    banner_rows += build_event_banner_html(_events)
    if banner_rows:
        st.markdown(_v5d_card("신호 · 주의", banner_rows), unsafe_allow_html=True)

    # ── 상장폐지 확정·청산·피인수 확정 경고 (리스크라 상단에) ──
    render_delist_banner(ticker_input)

    # ── 핵심 지표 카드 ───────────────────────────────────────────
    gap_52w_high = ((high_52w - today['Close']) / high_52w) * 100
    gap_52w_low  = ((today['Close'] - low_52w) / low_52w) * 100

    MC_LOW  = 4_000_000
    MC_HIGH = 500_000_000
    FLOAT_MAX = 20_000_000

    try:
        market_cap_raw   = info.get("marketCap") or 0
        shares_float_raw = info.get("floatShares") or info.get("sharesOutstanding") or 0
        if market_cap_raw >= 1_000_000_000_000:
            market_cap_str = f"${market_cap_raw / 1_000_000_000_000:.2f}T"
        elif market_cap_raw >= 1_000_000_000:
            market_cap_str = f"${market_cap_raw / 1_000_000_000:.2f}B"
        elif market_cap_raw > 0:
            market_cap_str = f"${market_cap_raw / 1_000_000:.1f}M"
        else:
            market_cap_str = "N/A"
        if shares_float_raw >= 1_000_000_000:
            shares_str = f"{shares_float_raw / 1_000_000_000:.2f}B주"
        elif shares_float_raw > 0:
            shares_str = f"{shares_float_raw / 1_000_000:.1f}M주"
        else:
            shares_str = "N/A"
        mc_star     = (market_cap_raw > 0) and (MC_LOW <= market_cap_raw <= MC_HIGH)
        shares_star = (shares_float_raw > 0) and (shares_float_raw <= FLOAT_MAX)
    except Exception:
        market_cap_str = "N/A"
        shares_str     = "N/A"
        mc_star        = False
        shares_star    = False

    mc_star_html     = ""
    shares_star_html = ""

    stat_cells = (
        top_cards_front
        + _v5d_stat("시가총액", f"{market_cap_str}{mc_star_html}",
                    '<span class="v5d-up">$4M~$500M 최적 구간</span>' if mc_star else "Market Cap")
        + _v5d_stat("유통주식수", f"{shares_str}{shares_star_html}",
                    '<span class="v5d-up">20M주 이하 저부동주</span>' if shares_star else "Float Shares")
        + _v5d_stat("52주 최고가", f"${high_52w:.2f}", f"↓ {gap_52w_high:.1f}% 하단")
        + _v5d_stat("52주 최저가", f"${low_52w:.2f}",
                    f'<span class="v5d-up">↑ {gap_52w_low:.1f}% 상단</span>')
        + top_cards_end
    )
    st.markdown(_v5d_card("핵심 지표", f'<div class="v5d-grid">{stat_cells}</div>'),
                unsafe_allow_html=True)

    # ── 나스닥 $1 최소 호가 규정 준수 체크 ───────────────────────
    if nasdaq_compliance and nasdaq_compliance.get("applicable"):
        if nasdaq_compliance["phase"] == "notice_issued_est":
            days_left = nasdaq_compliance["days_left"]
            if days_left > 0:
                dl_text = (
                    f"<strong>나스닥 최소 호가($1) 결핍 상태</strong> — 약 {nasdaq_compliance['streak_days']}영업일 "
                    f"연속 $1 미만 · 결핍통지 추정일 <strong>{nasdaq_compliance['notice_date_est']}</strong> · "
                    f"유예기간(180일) 만료 추정일 <strong>{nasdaq_compliance['deadline_est']}</strong> "
                    f"(약 <strong>{days_left}일</strong> 남음)"
                )
            else:
                dl_text = (
                    f"<strong>나스닥 최소 호가($1) 유예기간 만료 추정일 경과</strong> "
                    f"(추정 만료일: {nasdaq_compliance['deadline_est']}, {abs(days_left)}일 경과) — "
                    f"상장폐지 절차 또는 역병합(reverse split) 등 조치 여부 확인 필요"
                )
            dl_foot = ("실제 결핍통지 발송일은 공개 시세 데이터로 확인할 수 없어 30영업일 연속 미달 시점을 "
                       "기준으로 추정한 값입니다. 참고용으로만 사용하세요.")
        else:
            days_to_notice = nasdaq_compliance["days_to_notice"]
            dl_text = (
                f"<strong>$1 미만 거래 중</strong> — 연속 {nasdaq_compliance['streak_days']}영업일째 · "
                f"나스닥 결핍통지 기준(연속 30영업일)까지 약 <strong>{days_to_notice}영업일</strong> 남음"
            )
            dl_foot = "Nasdaq Listing Rule 5550(a)(2) 기준 추정치이며, 실제 결핍통지 여부는 공식 공시를 확인하세요."
        st.markdown(_v5d_card("나스닥 $1 규정",
                              _v5d_row("down", dl_text) + f'<div class="v5d-foot">{dl_foot}</div>',
                              risk=True),
                    unsafe_allow_html=True)

    # ── 수급 · 기술 지표 카드 ────────────────────────────────────
    vol_text = (f"<strong>거래량 폭증!</strong> MA20 대비 <strong>{_fmt_vol_ratio(vol_ma20_ratio)}</strong> "
                f"(전일 대비 {vol_ratio:.0f}%)"
                if vol_ma20_ratio >= 200
                else f"거래량 MA20 대비 {_fmt_vol_ratio(vol_ma20_ratio)} (전일 대비 {vol_ratio:.0f}%)")
    tv_text  = (f"<strong>거래대금 통과!</strong> 약 <strong>{trading_value_krw_eok:.0f}억 원</strong> 유입 "
                f"(₩{fetch_usd_to_krw():,.0f} 기준)"
                if trading_value_krw_eok >= threshold_eok
                else f"거래대금 {trading_value_krw_eok:.0f}억 원 ({threshold_eok}억 이상 추천)")

    if today['MA5'] > today['MA20'] > today['MA120']:
        ma_dot, ma_short = "up", "완전 정배열"
        ma_text = "<strong>완전 정배열</strong> — 강력한 상승 추세 유지 중"
    elif today['Close'] > today['MA120'] and yesterday['Close'] <= yesterday['MA120']:
        ma_dot, ma_short = "up", "120일선 돌파"
        ma_text = "<strong>120일선 돌파!</strong> — 급등 초입 타점"
    else:
        ma_dot, ma_short = "neu", "이평선 밀집"
        ma_text = f"이평선 밀집 — 에너지 응축 횡보 구간 &nbsp;|&nbsp; MA5 <strong>${today['MA5']:.1f}</strong> / MA20 <strong>${today['MA20']:.1f}</strong>"

    ma20_dot_raw, ma20_txt = ma20_status(_ma20)
    ma20_dot = {"dot-up": "up", "dot-down": "down"}.get(ma20_dot_raw, "neu")
    if not _ma20.get("valid"):
        ma20_short, ma20_note = "데이터 부족", f"{_ma20.get('n', 0)}일 / 최소 21일 필요"
    elif _ma20["breakout"]:
        ma20_short, ma20_note = "20일선 돌파", f"이격 {_ma20['gap_pct']:+.1f}%"
    elif _ma20["breakdown"]:
        ma20_short, ma20_note = "20일선 이탈", f"이격 {_ma20['gap_pct']:+.1f}% · MA20 ${_ma20['ma20']:,.2f}"
    elif _ma20["recent"]:
        ma20_short = f"돌파 {_ma20['days_since']}일 경과"
        ma20_note = f"이격 {_ma20['gap_pct']:+.1f}%"
    elif _ma20["gap_pct"] is not None and _ma20["gap_pct"] > 0:
        ma20_short = f"20일선 위 {_ma20['days_above']}일째"
        ma20_note = f"이격 {_ma20['gap_pct']:+.1f}%"
    else:
        need_pct = (_ma20["ma20"] / _ma20["close"] - 1) * 100 if _ma20.get("close") else 0.0
        ma20_short, ma20_note = "20일선 아래", f"돌파까지 +{need_pct:.1f}% · MA20 ${_ma20['ma20']:,.2f}"

    if rsi_val >= 70:
        # 급등주는 일봉 RSI 70 이상이 정상(강한 모멘텀)이라 경고 대신 참고 문구만 표시
        rsi_dot, rsi_txt = "neu", f"<strong>RSI {rsi_val:.1f}</strong> — 강세 모멘텀 구간 (급등주에서는 정상, 과열 판단은 5분봉 RSI로)"
    elif rsi_val <= 30:
        rsi_dot, rsi_txt = "neu", f"<strong>RSI {rsi_val:.1f} — 과매도</strong> (급등주에서는 매수 신호가 아님, 참고용)"
    else:
        rsi_dot, rsi_txt = "neu", f"RSI <strong>{rsi_val:.1f}</strong> — 중립 구간 (30~70)"

    bb_range = today['BB_UPPER'] - today['BB_LOWER']
    bb_pct   = (today['Close'] - today['BB_LOWER']) / bb_range * 100 if bb_range else 50
    if today['Close'] >= today['BB_UPPER']:
        bb_dot, bb_short = "neu", "상단 터치 · 과열"
        bb_txt = f"<strong>볼린저 상단 터치 ({bb_pct:.0f}%)</strong> — 과열 구간"
    elif today['Close'] <= today['BB_LOWER']:
        bb_dot, bb_short = "up", "하단 터치 · 반등"
        bb_txt = f"<strong>볼린저 하단 터치 ({bb_pct:.0f}%)</strong> — 반등 구간"
    else:
        bb_dot, bb_short = "neu", "밴드 내부"
        bb_txt = f"밴드 내부 <strong>{bb_pct:.0f}%</strong> 위치 &nbsp;|&nbsp; 밴드폭 {today['BB_WIDTH']:.1f}%"

    hist_val  = today['MACD_HIST']
    prev_hist = yesterday['MACD_HIST']
    if macd_cross:
        mc_dot, mc_short = "up", "골든크로스"
        mc_txt = "<strong>MACD 골든크로스 발생!</strong> — 상승 전환 신호"
    elif macd_dead:
        mc_dot, mc_short = "down", "데드크로스"
        mc_txt = "<strong>MACD 데드크로스 발생</strong> — 하락 전환 주의"
    elif hist_val > 0 and hist_val > prev_hist:
        mc_dot, mc_short = "neu", "히스토그램 확대"
        mc_txt = "MACD 히스토그램 확대 — 상승 모멘텀 강화"
    else:
        mc_dot, mc_short = "neu", "상승 배열" if macd_val > macd_sig_val else "약세 배열"
        mc_txt = f"MACD <strong>{macd_val:.3f}</strong> / Signal <strong>{macd_sig_val:.3f}</strong> / Hist {hist_val:.3f}"

    tech_cells = (
        _v5d_stat("거래량 · MA20 대비", _fmt_vol_ratio(vol_ma20_ratio),
                  f"{'폭증 · ' if vol_ma20_ratio >= 200 else ''}전일 대비 {vol_ratio:.0f}%",
                  "v5d-up" if vol_ma20_ratio >= 200 else "")
        + _v5d_stat("거래대금", f"{trading_value_krw_eok:.0f}억 원",
                    (f"통과 · ₩{fetch_usd_to_krw():,.0f} 기준"
                     if trading_value_krw_eok >= threshold_eok
                     else f"{threshold_eok}억 이상 추천"),
                    "v5d-up" if trading_value_krw_eok >= threshold_eok else "")
        + _v5d_stat("이평선 배열", ma_short,
                    f"MA5 ${today['MA5']:.1f} · MA20 ${today['MA20']:.1f}",
                    "v5d-up" if ma_dot == "up" else "")
        + _v5d_stat("20일선", ma20_short, ma20_note,
                    "v5d-up" if ma20_dot == "up" else ("v5d-down" if ma20_dot == "down" else ""))
        + _v5d_stat("볼린저밴드 위치", f"{bb_pct:.0f}%",
                    f"{bb_short} · 밴드폭 {today['BB_WIDTH']:.1f}%",
                    "v5d-up" if bb_dot == "up" else "")
        + _v5d_stat("MACD", mc_short,
                    f"{macd_val:.3f} / Signal {macd_sig_val:.3f} / Hist {hist_val:.3f}",
                    "v5d-up" if mc_dot == "up" else ("v5d-down" if mc_dot == "down" else ""))
    )
    st.markdown(_v5d_card("수급 · 기술 지표", f'<div class="v5d-grid">{tech_cells}</div>',
                          sub="스윙용 · 참고"),
                unsafe_allow_html=True)
    with st.expander("지표 상세 설명 보기", expanded=False):
        detail_rows = (
            _v5d_row("up" if vol_ma20_ratio >= 200 else "neu", vol_text)
            + _v5d_row("up" if trading_value_krw_eok >= threshold_eok else "neu", tv_text)
            + _v5d_row(ma_dot, ma_text)
            + _v5d_row(ma20_dot, ma20_txt)
            + _v5d_row(rsi_dot, rsi_txt)
            + _v5d_row(bb_dot, bb_txt)
            + _v5d_row(mc_dot, mc_txt)
        )
        st.markdown(detail_rows, unsafe_allow_html=True)

    # ── 악성매물대 저항 + 돌파 가능성 ────────────────────────────
    supply_data = calc_supply_zones(
        hist, float(today['Close']),
        n_bins=supply_n_bins,
        lookback_days=supply_lookback_days,
        heavy_mult=supply_heavy_mult,
        max_zones=supply_max_zones,
    )
    breakout_calc = calc_breakout_probability(
        float(today['Close']), supply_data,
        rsi_val=rsi_val, vol_ma20_ratio=vol_ma20_ratio,
        macd_val=macd_val, macd_sig_val=macd_sig_val, macd_cross=macd_cross,
    )
    render_supply_zones(float(today['Close']), supply_data)
    render_breakout_probability(breakout_calc)

    # ── 급등 전 매집 · 돌파 임박 (변동성 축소 · 거래량 선행 · 20일선 직전) ──
    render_prebreakout_panel(hist)

    # ── 단타 보조 분석 (시간보정 RVOL · 플로트 회전율 · 저항 · ATR 손절) ──
    render_daytrade_panel(ticker_input, hist, today, yesterday, info)

    # ── 합병·인수·파산 이벤트 신호 ─────────────────────────────
    render_event_signals(_events)

    # ── 급등 이력 / 오퍼링 이력 ──────────────────────────────────
    history_rows = ""
    if spike_df is not None and not spike_df.empty:
        _latest_idx, _latest = spike_df.index[0], spike_df.iloc[0]
        history_rows += _v5d_row(
            "up", f"<strong>하루 +100% 급등 총 {len(spike_df)}회</strong> · 최근 {_latest_idx.date()} "
                  f"<span class='v5d-up'>▲ {_latest['PctChange']:.1f}%</span> (종가 ${_latest['Close']:.2f})")
    else:
        history_rows += _v5d_row(
            "neu", "하루 +100% 급등 이력 없음 (상장 이후 조회 가능한 전체 기간 기준)")
    if offering_list:
        _o0 = offering_list[0]
        history_rows += _v5d_row(
            "neu", f"<strong>오퍼링 관련 공시 총 {len(offering_list)}건</strong> · 최근 "
                   f"{_safe_html(_o0['date'])} {_safe_html(_o0['type'])}")
    else:
        history_rows += _v5d_row(
            "neu", "오퍼링 관련 공시 이력 없음 (S-1 / S-3 / 424B 계열 조회 기준)")
    st.markdown(_v5d_card("급등 · 오퍼링 이력", history_rows), unsafe_allow_html=True)

    if spike_df is not None and not spike_df.empty:
        with st.expander(f"급등 이력 전체 보기 (최근 {min(len(spike_df), 15)}건)", expanded=False):
            rows_html = ""
            for dt_idx, row in spike_df.head(15).iterrows():
                rows_html += _v5d_row(
                    "up", f"{dt_idx.date()} — 종가 ${row['Close']:.2f} "
                          f"<span class='v5d-up'><strong>▲ {row['PctChange']:.1f}%</strong></span> "
                          f"(거래량 {int(row['Volume']):,})")
            if len(spike_df) > 15:
                rows_html += f'<div class="v5d-foot">총 {len(spike_df)}회 중 최근 15건 표시</div>'
            st.markdown(rows_html, unsafe_allow_html=True)
    if offering_list:
        with st.expander(f"오퍼링 공시 전체 보기 (최근 {min(len(offering_list), 3)}건)", expanded=False):
            rows_html = ""
            for o in offering_list[:3]:
                _ou = _safe_url(o.get("url"))
                link_html = f" <a href='{_ou}' target='_blank' rel='noopener'>공시 원문 →</a>" if _ou else ""
                rows_html += _v5d_row(
                    "neu", f"{_safe_html(o['date'])} &nbsp;<strong>{_safe_html(o['type'])}</strong> "
                           f"— {_safe_html(o['title'])}{link_html}")
            if len(offering_list) > 3:
                rows_html += f'<div class="v5d-foot">총 {len(offering_list)}건 중 최근 3건 표시</div>'
            st.markdown(rows_html, unsafe_allow_html=True)


# ════════════════════════════════════════════════════════════════
# 렌더링 함수 — 섹터 히트맵 (비례 면적 트리맵)
# ════════════════════════════════════════════════════════════════
# 타일 면적 기준: S&P 500 11개 섹터의 시가총액 비중(근사치, %). 합계 대비 비율만 쓴다.
# (yfinance 섹터 ETF 시세에는 비중 데이터가 없어 시각화용 상수로 둔다 — 등락률 계산·수집과는 무관.)
SECTOR_WEIGHT_PCT = {
    "XLK": 33.6, "XLF": 13.0, "XLY": 10.4, "XLC": 9.5, "XLV": 9.4,
    "XLI": 8.6, "XLP": 5.9, "XLE": 3.0, "XLU": 2.4, "XLRE": 2.1, "XLB": 2.1,
}
# 한국식 등락 색: 상승 = 레드(연한 코랄 → 진한 크림슨), 하락 = 블루(연한 블루 → 딥 블루), 보합 = 회색.
_SECTOR_UP_LIGHT, _SECTOR_UP_DARK = "#F25C66", "#C81E2E"
_SECTOR_DOWN_LIGHT, _SECTOR_DOWN_DARK = "#60A5FA", "#1D4ED8"
_SECTOR_FLAT = "#737373"
_SECTOR_TILE_FG = "#FFFFFF"
# 트리맵 캔버스(px) — swiss_grid.css의 .hm-treemap 비율(padding-bottom)과 같은 값.
# 타일 좌표(%)와 글자 크기 단계(xl/lg/md/sm/xs) 산정에만 쓴다.
_HEATMAP_CANVAS = {"d": (1072.0, 456.0), "m": (369.0, 380.0)}


def _hex_mix(c1: str, c2: str, t: float) -> str:
    """두 #RRGGBB 색을 t(0~1) 비율로 선형 혼합."""
    t = max(0.0, min(1.0, float(t)))
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(a[i] + (b[i] - a[i]) * t):02X}" for i in range(3))


def _sector_color(pct: float) -> tuple[str, str]:
    """등락률에 따른 (배경색, 글자색) — 한국식 등락 색(상승 레드·하락 블루).
    |등락률| 0.3% 미만은 보합 회색(범례 ±0.3%와 일치), 그 외에는 0.3~3%를
    연한 색 → 진한 색으로 보간한다."""
    p = float(pct or 0.0)
    if abs(p) < 0.3:
        return _SECTOR_FLAT, _SECTOR_TILE_FG
    t = min((abs(p) - 0.3) / 2.7, 1.0) ** 0.6
    if p > 0:
        return _hex_mix(_SECTOR_UP_LIGHT, _SECTOR_UP_DARK, t), _SECTOR_TILE_FG
    return _hex_mix(_SECTOR_DOWN_LIGHT, _SECTOR_DOWN_DARK, t), _SECTOR_TILE_FG


def _fmt_sector_pct(pct: float) -> str:
    """표시용 부호 포함 등락률 — '-0.0%'가 나오지 않게 반올림 뒤 0을 정리한다."""
    p = float(pct or 0.0)
    if abs(p) < 0.05:
        return "0.0%"
    return f"{p:+.1f}%"


def _sector_dir_class(pct: float) -> str:
    """글자색 클래스 — 타일 색 기준(±0.3% 보합)과 같은 구간."""
    p = float(pct or 0.0)
    if abs(p) < 0.3:
        return "hm-flat"
    return "hm-pos" if p > 0 else "hm-neg"


def _sector_treemap_layout(items, width: float, height: float):
    """Squarified treemap(Bruls·Huizing·van Wijk, 2000).
    items: [(key, weight)] — weight 큰 순서. 반환: [(key, fx, fy, fw, fh)] (0~1 비율 좌표)."""
    vals = [(k, float(w)) for k, w in items if w is not None and float(w) > 0]
    total = sum(w for _, w in vals)
    if not vals or total <= 0:
        return []
    W, H = float(width), float(height)
    x, y, w, h = 0.0, 0.0, W, H
    scale = (W * H) / total
    areas = [(k, wt * scale) for k, wt in vals]
    out = []

    def _worst(row, side):
        s = sum(a for _, a in row)
        mx = max(a for _, a in row)
        mn = min(a for _, a in row)
        return max((side * side * mx) / (s * s), (s * s) / (side * side * mn))

    i, n = 0, len(areas)
    while i < n:
        side = min(w, h)
        row = [areas[i]]
        j = i + 1
        while j < n and _worst(row + [areas[j]], side) <= _worst(row, side):
            row.append(areas[j])
            j += 1
        s = sum(a for _, a in row)
        if w >= h:                       # 남은 영역이 가로로 길면 오른쪽에 세로 띠
            strip = s / h
            ty = y
            for k, a in row:
                th = a / strip
                out.append((k, x / W, ty / H, strip / W, th / H))
                ty += th
            x += strip
            w -= strip
        else:                            # 세로로 길면 아래쪽에 가로 띠
            strip = s / w
            tx = x
            for k, a in row:
                tw = a / strip
                out.append((k, tx / W, y / H, tw / W, strip / H))
                tx += tw
            y += strip
            h -= strip
        i = j
    return out


def _sector_tile_tier(share: float, wpx: float, hpx: float) -> str:
    """타일 면적 비중과 픽셀 크기로 글자 단계를 정한다 (xs = 이름만 표시)."""
    if wpx < 56 or hpx < 38:
        return "xs"
    if share >= 0.20:
        return "xl"
    if share >= 0.08:
        return "lg"
    if share >= 0.05:
        return "md"
    return "sm"


def _sector_treemap_html(tiles: list, key: str, cls: str, W: float, H: float) -> str:
    """타일 절대배치 HTML. key: 등락률 키(d1/w1/m1), cls: 'hm-d'(데스크톱) / 'hm-m'(모바일).
    흰 바탕 위에 2px 흰 간격을 남기려고 각 타일을 1px 안쪽으로 넣고 2px씩 줄인다."""
    items = [(str(t["ticker"]), float(SECTOR_WEIGHT_PCT.get(t["ticker"], 5.0))) for t in tiles]
    by_key = {str(t["ticker"]): t for t in tiles}
    total = sum(w for _, w in items) or 1.0
    out = ""
    for tk, fx, fy, fw, fh in _sector_treemap_layout(items, W, H):
        t = by_key[tk]
        pct = float(t.get(key, 0.0) or 0.0)
        bg, _fg = _sector_color(pct)
        share = float(SECTOR_WEIGHT_PCT.get(tk, 5.0)) / total
        tier = _sector_tile_tier(share, fw * W, fh * H)
        tip = (f"{t['sector']} ({tk}) · 당일 {_fmt_sector_pct(t.get('d1', 0))} · "
               f"1주 {_fmt_sector_pct(t.get('w1', 0))} · 1개월 {_fmt_sector_pct(t.get('m1', 0))} · "
               f"${t.get('price', '')}")
        pct_html = "" if tier == "xs" else f'<div class="hm-pct">{_fmt_sector_pct(pct)}</div>'
        out += (
            f'<div class="hm-tile {cls} hm-{tier}" title="{_safe_html(tip)}" '
            f'style="left:calc({fx * 100:.3f}% + 1px);top:calc({fy * 100:.3f}% + 1px);'
            f'width:calc({fw * 100:.3f}% - 2px);height:calc({fh * 100:.3f}% - 2px);'
            f'background:{bg} !important;">'
            f'<div class="hm-nm">{_safe_html(t["sector"])}</div>{pct_html}</div>'
        )
    return out


def _sector_solo_html(t: dict, key: str) -> str:
    """섹터 필터로 한 섹터만 골랐을 때의 확대 타일 — 그 섹터의 당일/1주/1개월을 함께 보여 준다."""
    pct = float(t.get(key, 0.0) or 0.0)
    bg, _fg = _sector_color(pct)
    cells = ""
    for _lb, _k in (("당일", "d1"), ("1주", "w1"), ("1개월", "m1")):
        _p = float(t.get(_k, 0.0) or 0.0)
        _cur = " hm-cur" if _k == key else ""
        cells += (f'<div class="hm-solo-cell{_cur}"><span>{_lb}</span>'
                  f'<b>{_fmt_sector_pct(_p)}</b></div>')
    return (
        '<div class="hm-treemap hm-solo-wrap">'
        f'<div class="hm-tile hm-solo" style="left:1px;top:1px;width:calc(100% - 2px);'
        f'height:calc(100% - 2px);background:{bg} !important;">'
        f'<div class="hm-solo-name">{_safe_html(t["sector"])} <span>{_safe_html(t["ticker"])}</span></div>'
        f'<div class="hm-solo-pct">{_fmt_sector_pct(pct)}</div>'
        f'<div class="hm-solo-price">${_safe_html(t.get("price", ""))}</div>'
        f'<div class="hm-solo-row">{cells}</div>'
        '</div></div>'
    )


def render_sector_heatmap():
    """S&P 500 섹터 히트맵 — 비례 면적 트리맵 (당일/1주/1개월)"""
    with st.spinner("섹터 ETF 데이터 로딩 중..."):
        sector_data = fetch_sector_data()

    if not sector_data:
        st.warning("섹터 데이터를 불러올 수 없습니다. 잠시 후 다시 시도해 주세요.")
        return

    _period_map = {"당일": "d1", "1주": "w1", "1개월": "m1"}

    # ── 헤더: 제목(좌) + 기간 세그먼트(우) ──
    with st.container(key="heat_head"):
        _hc_l, _hc_r = st.columns([2.4, 1], vertical_alignment="center")
        with _hc_l:
            st.markdown('<div class="hm-title">증시 동향</div>', unsafe_allow_html=True)
        with _hc_r:
            _period = st.segmented_control(
                "기간", list(_period_map), default="당일", key="heatmap_period",
                required=True, label_visibility="collapsed",
            ) or "당일"
    _key = _period_map[_period]

    sorted_data = sorted(sector_data, key=lambda x: float(x.get(_key, 0.0) or 0.0), reverse=True)
    _top, _bot = sorted_data[0], sorted_data[-1]
    st.markdown(
        f'<div class="hm-sub">S&amp;P 500 섹터 ETF · 최강 '
        f'<b class="{_sector_dir_class(_top[_key])}">{_safe_html(_top["sector"])} {_fmt_sector_pct(_top[_key])}</b>'
        f' · 최약 '
        f'<b class="{_sector_dir_class(_bot[_key])}">{_safe_html(_bot["sector"])} {_fmt_sector_pct(_bot[_key])}</b></div>',
        unsafe_allow_html=True,
    )

    # ── 섹터 필터 칩(가로 스크롤): 전체 + 등락률 내림차순 섹터 ──
    _chip_map = {}
    _chips = ["전체"]
    for s in sorted_data:
        _lb = f'{s["sector"]} {_fmt_sector_pct(s[_key])}'
        _chip_map[_lb] = s["ticker"]
        _chips.append(_lb)
    with st.container(key="heat_chips"):
        _picked = st.pills(
            "섹터 필터", _chips, selection_mode="single", default="전체",
            key="heat_sector_filter", label_visibility="collapsed",
        )
    _sel_ticker = _chip_map.get(_picked) if _picked and _picked != "전체" else None

    # ── 트리맵: 선택 섹터가 있으면 확대 1장, 없으면 11개 전체 ──
    if _sel_ticker:
        _sel = next((s for s in sorted_data if s["ticker"] == _sel_ticker), None)
        if _sel:
            st.markdown(_sector_solo_html(_sel, _key), unsafe_allow_html=True)
    else:
        _tiles = sorted(sector_data, key=lambda x: SECTOR_WEIGHT_PCT.get(x["ticker"], 5.0), reverse=True)
        _dw, _dh = _HEATMAP_CANVAS["d"]
        _mw, _mh = _HEATMAP_CANVAS["m"]
        st.markdown(
            '<div class="hm-treemap">'
            + _sector_treemap_html(_tiles, _key, "hm-d", _dw, _dh)
            + _sector_treemap_html(_tiles, _key, "hm-m", _mw, _mh)
            + '</div>',
            unsafe_allow_html=True,
        )

    # ── 색상 범례 (한국식: 상승 레드 · 하락 블루 · 보합 회색) ──
    _LEG = [("≥ +3%", 3.5), ("+1.5~3%", 2.0), ("+0.3~1.5%", 0.8), ("±0.3%", 0.0),
            ("-0.3~-1.5%", -0.8), ("-1.5~-3%", -2.0), ("≤ -3%", -3.5)]
    _leg_items = ""
    for _lb, _sv in _LEG:
        _lbg, _ = _sector_color(_sv)
        _leg_items += (f'<div class="legend-item"><div class="legend-dot" '
                       f'style="background:{_lbg} !important;"></div>{_lb}</div>')
    st.markdown(
        f'<div class="sector-legend"><span class="legend-title">강도</span>{_leg_items}'
        f'<span class="hm-legend-note">타일 크기 = S&amp;P 500 섹터 비중(근사)</span></div>',
        unsafe_allow_html=True,
    )

    # ── 종목 더 보기: 11개 섹터 상세 표 (접힘) ──
    _rows = ""
    for s in sorted_data:
        _cells = ""
        for _k in ("d1", "w1", "m1"):
            _p = float(s.get(_k, 0.0) or 0.0)
            _cells += f'<td class="{_sector_dir_class(_p)}">{_fmt_sector_pct(_p)}</td>'
        _rows += (f'<tr><td class="hm-td-name">{_safe_html(s["sector"])} '
                  f'<span>{_safe_html(s["ticker"])}</span></td>{_cells}'
                  f'<td>${_safe_html(s.get("price", ""))}</td></tr>')
    st.markdown(
        '<details class="hm-more"><summary>종목 더 보기 <span class="hm-more-ar">›</span></summary>'
        '<table class="hm-table"><thead><tr><th>섹터</th><th>당일</th><th>1주</th><th>1개월</th>'
        f'<th>가격</th></tr></thead><tbody>{_rows}</tbody></table></details>',
        unsafe_allow_html=True,
    )


# ════════════════════════════════════════════════════════════════
# 렌더링 함수 — 급등주 검색기 (Yahoo Finance 실시간 스크리너)
# ════════════════════════════════════════════════════════════════
# ════════════════════════════════════════════════════════════════
# 단타 셋업 점수 (A/B/C/D 등급) — 기존 "종합점수"를 대체하는 구조
#
# 기존 점수의 문제: 등락률·거래량처럼 "이미 일어난 일"을 더하는 방식이라 이미 다 오른 종목이 1등,
# 초기 진입 후보가 꼴찌가 됐고, 재료 없음·오퍼링 같은 약점이 합산에 묻혔습니다.
#
# 새 구조
#  1) 게이트(상한): 오퍼링·나스닥 경고·재료 없음·스프레드 과대·유통주식 불명이면 점수 상한을 건다 (감점이 아님)
#  2) 셋업 점수(곱셈형): 재료 × 수급 × 진입위치 × 손익비 × 거래 가능성 — 하나라도 약하면 전체가 낮아진다
#  3) 출력: 등급 + 이유 태그 + 경고 태그
# 가중치(0.30/0.25/0.25/0.10/0.10)와 구간은 경험칙입니다. 아래 '결과 기록'으로 실제 성과를 쌓아 보정하세요.
# ════════════════════════════════════════════════════════════════
import math as _math

SETUP_WEIGHTS = {"catalyst": 0.30, "participation": 0.25, "extension": 0.25, "rr": 0.10, "tradability": 0.10}
GRADE_CUTS = (("A", 75), ("B", 60), ("C", 45))     # 이 점수 이상이면 해당 등급, 미만이면 D


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def _clean_ticker(r: dict) -> str:
    return str(r.get("ticker", "")).strip()


def _extension_factor(pct: float) -> float:
    """등락률(또는 프리마켓 갭)이 '초기 진입'에 얼마나 적합한지 구간으로 평가.
    높을수록 좋은 게 아니라 +10~40%가 최적, 80% 넘으면 이미 늦은 자리라고 본다."""
    if pct is None:
        return 0.5
    if pct < 3:
        return 0.25
    if pct < 5:
        return 0.5
    if pct < 10:
        return 0.8
    if pct <= 40:
        return 1.0
    if pct <= 80:
        return 1.0 - (pct - 40) / 80          # 40%→1.0, 80%→0.5
    if pct <= 150:
        return 0.5 - (pct - 80) / 70 * 0.3    # 80%→0.5, 150%→0.2
    return 0.15


def attach_intraday_context(rows: list, limit: int = 30, max_workers: int = 6) -> None:
    """상위 limit개 종목에 장중 맥락(VWAP·당일 고가·저항·ATR 손익비·시간보정 RVOL·프리마켓 거래량)을 병렬로 붙인다.
    결과는 r["ctx_*"] 키로 저장. 장중 데이터를 못 받으면 r["ctx_ok"]=False."""
    targets = rows[:limit]

    def _one(r):
        t = _clean_ticker(r)
        out = {"ctx_ok": False}
        try:
            intr = fetch_intraday_5min(t)
            if intr is None or intr.empty:
                return r, out
            has_session = "Session" in intr.columns
            has_reg = bool((intr["Session"] == "REG").any()) if has_session else True
            base = intr[intr["Session"] == "REG"] if (has_session and has_reg) else intr
            price = float(intr["Close"].iloc[-1])
            vol = base["Volume"].astype(float)
            tp = (base["High"] + base["Low"] + base["Close"]) / 3
            vwap = float((tp * vol).sum() / vol.sum()) if vol.sum() > 0 else None
            day_high = float(base["High"].max())
            off_high = (day_high - price) / day_high * 100 if day_high > 0 else None

            # 전일 종가/고가: 장 시작 전엔 일봉 마지막 행이 '어제', 장중엔 두 번째 행이 '어제'
            intr_date = intr.index[-1].date()
            last_dt = r.get("last_date")
            use_last = last_dt is not None and last_dt < intr_date
            prev_close = r.get("last_close") if use_last else r.get("prev2_close")
            prev_high = r.get("last_high") if use_last else r.get("prev2_high")
            live_pct = (price / prev_close - 1) * 100 if prev_close else None

            res = calc_near_resistances(t, price, {"High": day_high}, {"High": prev_high or day_high})
            atr = r.get("atr") or 0
            stop = (price - atr) if atr > 0 else None
            res1 = res[0] if res else None
            rr = ((res1[1] - price) / atr) if (res1 and atr > 0) else None

            rvol_t = None
            if has_reg:     # 장 시작 전에는 직전 거래일 전체와 비교하게 되어 의미가 없으므로 계산하지 않음
                _rv = calc_time_adjusted_rvol(t)
                rvol_t = _rv.get("rvol") if _rv else None

            pm_vol = None
            if has_session:
                mins = intr.index.hour * 60 + intr.index.minute
                pre = intr[(intr["Session"] == "EXT") & (mins < 570)]
                pm_vol = int(pre["Volume"].sum()) if not pre.empty else 0

            out.update({
                "ctx_ok": True, "ctx_has_reg": has_reg, "ctx_price": price, "ctx_vwap": vwap,
                "ctx_above_vwap": (price >= vwap) if vwap else None,
                "ctx_day_high": day_high, "ctx_off_high": off_high, "ctx_live_pct": live_pct,
                "ctx_res1_name": res1[0] if res1 else None, "ctx_res1": res1[1] if res1 else None,
                "ctx_stop": stop, "ctx_rr": rr, "ctx_rvol_t": rvol_t, "ctx_pm_vol": pm_vol,
            })
        except Exception as _e:
            _log_err("attach_intraday_context:" + t, _e)
        return r, out

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for r, out in ex.map(_one, targets):
            r.update(out)


def calc_trade_setup(r: dict) -> dict:
    """한 종목의 단타 셋업을 평가해 {grade, score, setup, why, warn, factors, ...}를 반환.
    필요한 값: attach_catalysts + attach_intraday_context 가 붙인 키들 (없으면 중립값으로 처리하고 경고)."""
    why, warn, caps = [], [], []     # caps: (상한점수, 이유)

    # ── ① 재료 ──────────────────────────────────────────────
    if r.get("catalyst_checked"):
        f_cat = r.get("catalyst_score") or 0.0
        if f_cat <= 0:
            f_cat = 0.3
            caps.append((55, "호재성 재료 없음"))
        else:
            why.append(f"재료 {r.get('catalyst', '')}")
        if r.get("catalyst_offering_news"):
            warn.append("오퍼링 뉴스(72시간 내)")
            caps.append((50, "오퍼링 뉴스"))
    else:
        f_cat = 0.5
        warn.append("재료 미조회")

    # ── ② 수급(참여도) ─────────────────────────────────────
    ctx_ok = bool(r.get("ctx_ok"))
    has_reg = r.get("ctx_has_reg", True) if ctx_ok else True
    fl = r.get("float_shares")
    if has_reg:
        rvol = r.get("ctx_rvol_t")
        rvol_src = "시간보정"
        if rvol is None:
            rvol = (r.get("vol_ma20_ratio") or 0) / 100.0      # 일봉 기준 대체값(장 초반엔 낮게 나옴)
            rvol_src = "일봉"
        rvol_s = _clamp01(_math.log(max(rvol, 1.0)) / _math.log(8))     # 1배→0, 8배→1
        turn = r.get("float_turnover")
        if turn is None:
            f_part, why_part = rvol_s * 0.9, f"RVOL {rvol:.1f}배({rvol_src})"
        else:
            f_part = 0.6 * rvol_s + 0.4 * _clamp01(turn / 60.0)
            why_part = f"RVOL {rvol:.1f}배({rvol_src}) · 회전 {turn:.0f}%"
    else:
        # 프리마켓: 프리마켓 거래량이 평소 하루 거래량·유통주식수 대비 얼마나 되는지
        pm_vol = r.get("ctx_pm_vol") or r.get("pm_volume") or 0
        avg20 = r.get("avg_vol20") or 0
        rel = (pm_vol / avg20) if avg20 else 0.0
        pm_turn = (pm_vol / fl * 100) if fl else None
        if pm_turn is None:
            f_part = 0.9 * _clamp01(rel / 0.5)
        else:
            f_part = 0.5 * _clamp01(rel / 0.5) + 0.5 * _clamp01(pm_turn / 20.0)
        why_part = f"프리거래량 평소의 {rel * 100:.0f}%" + (f" · 프리회전 {pm_turn:.0f}%" if pm_turn is not None else "")
    f_part = max(f_part, 0.05)
    why.append(why_part)
    if fl is None:
        warn.append("유통주식수 불명")
        caps.append((70, "유통주식수 불명"))

    # ── ③ 진입 위치(확장도) ────────────────────────────────
    pct = r.get("ctx_live_pct") if r.get("ctx_live_pct") is not None else r.get("pct_change")
    f_ext = _extension_factor(pct)
    why.append(f"{'갭' if not has_reg else '등락'} {pct:+.0f}%" if pct is not None else "등락률 불명")
    if pct is not None and pct > 80:
        warn.append(f"이미 {pct:.0f}% 상승(늦은 자리)")
    if ctx_ok:
        if r.get("ctx_above_vwap") is False:
            f_ext *= 0.65
            warn.append("VWAP 아래")
        off = r.get("ctx_off_high")
        if off is not None:
            if off > 20:
                f_ext *= 0.6
                warn.append(f"고점 대비 -{off:.0f}% (꺾임)")
            elif off > 8:
                f_ext *= 0.85
                why.append(f"고점 대비 -{off:.0f}% 눌림")
    else:
        f_ext *= 0.8
        warn.append("장중 데이터 없음")
    f_ext = max(f_ext, 0.05)

    # ── ④ 손익비(첫 저항까지 / ATR 1배 손절) ───────────────
    rr = r.get("ctx_rr")
    if rr is None:
        f_rr = 0.7
    elif rr >= 3:
        f_rr = 1.0
    elif rr >= 2:
        f_rr = 0.85
    elif rr >= 1:
        f_rr = 0.5
    else:
        f_rr = 0.25
        warn.append("저항이 가까움(손익비 1 미만)")
    if rr is not None:
        why.append(f"손익비 {rr:.1f}")

    # ── ⑤ 거래 가능성(스프레드·거래대금) ──────────────────
    sp = r.get("spread_pct")
    f_trd = 1.0 if (sp is None or sp <= 1) else (0.8 if sp <= 3 else 0.5)
    if sp is not None and sp > 3:
        warn.append(f"스프레드 {sp:.1f}%")
        caps.append((50, "스프레드 과대"))
    tv = r.get("trading_value_eok") or 0
    f_trd *= 0.6 + 0.4 * _clamp01(tv / 270.0)

    # ── 게이트: 오퍼링·나스닥 경고 ─────────────────────────
    off_days = r.get("offering_days")
    if off_days is not None:
        if off_days <= 7:
            caps.append((40, f"오퍼링 공시 {off_days}일 전"))
            warn.append(f"오퍼링 공시 {off_days}일 전")
        elif off_days <= 30:
            caps.append((60, f"오퍼링 공시 {off_days}일 전"))
            warn.append(f"오퍼링 공시 {off_days}일 전")
    nr = r.get("nasdaq_risk") or {}
    if nr.get("applicable"):
        if nr.get("phase") == "notice_issued_est":
            caps.append((40, "나스닥 $1 유예기간"))
            warn.append(f"나스닥 유예 D-{nr.get('days_left', '?')}")
        else:
            caps.append((60, "나스닥 $1 미달"))
            warn.append(f"나스닥 $1 미달 {nr.get('streak_days', 0)}일째")
    if r.get("is_china"):
        warn.append("중국/홍콩계")

    # ── 곱셈형 합성 (가중 기하평균) ───────────────────────
    w = SETUP_WEIGHTS
    raw = (f_cat ** w["catalyst"]) * (f_part ** w["participation"]) * (f_ext ** w["extension"]) \
        * (f_rr ** w["rr"]) * (f_trd ** w["tradability"])
    score = raw * 100
    cap_val = min([c[0] for c in caps], default=100)
    score = min(score, cap_val)
    grade = "D"
    for g, cut in GRADE_CUTS:
        if score >= cut:
            grade = g
            break

    # A등급은 '손익비 2 이상 + VWAP 위'를 충족해야 한다 (점수가 높아도 자리가 나쁘면 B로 낮춤)
    if grade == "A":
        rr_ok = (rr is None) or rr >= 2
        vwap_ok = r.get("ctx_above_vwap") is not False
        if not (rr_ok and vwap_ok):
            grade = "B"
            warn.append("A 조건 미충족(손익비 2 이상·VWAP 위 필요)")

    # ── 셋업 유형 ─────────────────────────────────────────
    if not has_reg:
        setup = "갭앤고(프리마켓)"
    elif ctx_ok and r.get("ctx_above_vwap") is False:
        setup = "관망(VWAP 아래)"
    elif ctx_ok and (r.get("ctx_off_high") or 0) > 8:
        setup = "눌림 후 재상승 대기"
    else:
        setup = "장중 모멘텀"

    return {
        "grade": grade, "score": round(score, 1), "raw_score": round(raw * 100, 1), "setup": setup,
        "why": " · ".join(why), "warn": " · ".join(warn), "cap": cap_val if caps else None,
        "cap_reason": min(caps, key=lambda c: c[0])[1] if caps else "",
        "factors": {"catalyst": round(f_cat, 2), "participation": round(f_part, 2),
                    "extension": round(f_ext, 2), "rr": round(f_rr, 2), "tradability": round(f_trd, 2)},
    }


def apply_setup_to_rows(rows: list) -> None:
    """각 행에 calc_trade_setup 결과를 r["grade"], r["setup_score"] 등으로 붙인다."""
    for r in rows:
        if "catalyst_checked" not in r and "ctx_ok" not in r:
            r.update({"grade": "—", "setup_score": None, "setup": "", "why": "", "warn": "", "factors": {}})
            continue
        su = calc_trade_setup(r)
        r.update({"grade": su["grade"], "setup_score": su["score"], "setup": su["setup"],
                  "why": su["why"], "warn": su["warn"], "factors": su["factors"],
                  "setup_raw": su["raw_score"], "setup_cap": su["cap"]})


@st.cache_data(ttl=60, show_spinner=False)
def compute_setup_for_ticker(ticker: str) -> dict:
    """종목 상세 화면용: 한 종목에 대해 검색기와 같은 방식으로 셋업 평가를 수행."""
    try:
        enr = enrich_screener_results((ticker,)).get(ticker) or {}
        if not enr or enr.get("error"):
            return {}
        row = {"ticker": ticker, "price": enr.get("last_close"), "pct_change": enr.get("last_pct"), **enr}
        attach_catalysts([row], limit=1)
        attach_intraday_context([row], limit=1)
        su = calc_trade_setup(row)
        su["row"] = {k: row.get(k) for k in ("ctx_price", "ctx_stop", "ctx_res1_name", "ctx_res1", "ctx_rr")}
        return su
    except Exception as _e:
        _log_err("compute_setup_for_ticker:" + ticker, _e)
        return {}


# ════════════════════════════════════════════════════════════════
# 결과 기록 — 검색 후보와 점수 구성요소를 CSV로 남기고, 장 마감 후 실제 성과를 채워 등급별로 비교
# 저장 위치: 환경변수 SCREEN_LOG_PATH (기본 screen_log.csv).
# Streamlit Cloud 등은 재시작 시 파일이 초기화되므로 아래 '기록 CSV 다운로드'로 정기 백업하세요.
# ════════════════════════════════════════════════════════════════
SCREEN_LOG_PATH = os.environ.get("SCREEN_LOG_PATH", "screen_log.csv")
_SCREEN_LOG_LOCK = threading.Lock()
SCREEN_LOG_COLUMNS = [
    "run_id", "logged_at_utc", "scan_mode", "ticker", "price", "grade", "score", "setup", "why", "warn",
    "f_catalyst", "f_participation", "f_extension", "f_rr", "f_tradability",
    "pct", "rvol", "float_turnover", "catalyst", "offering_days", "rr", "stop", "res1_name", "res1",
    "vwap", "off_high_pct", "atr",
    "out_status", "out_mfe_pct", "out_mae_pct", "out_close_pct", "out_R",
]


def _read_screen_log() -> pd.DataFrame:
    try:
        if os.path.exists(SCREEN_LOG_PATH):
            df = pd.read_csv(SCREEN_LOG_PATH)
            for c in SCREEN_LOG_COLUMNS:
                if c not in df.columns:
                    df[c] = np.nan
            df = df[SCREEN_LOG_COLUMNS].copy()
            df["out_status"] = df["out_status"].astype(object)      # 'done' 같은 문자열을 넣을 수 있게
            return df
    except Exception as _e:
        _log_err("_read_screen_log", _e)
    return pd.DataFrame(columns=SCREEN_LOG_COLUMNS)


def _write_screen_log(df: pd.DataFrame) -> None:
    tmp = SCREEN_LOG_PATH + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, SCREEN_LOG_PATH)          # 임시 파일로 쓴 뒤 교체 → 쓰는 도중 깨지는 것 방지


def log_screen_results(rows: list, scan_mode: str) -> int:
    """등급이 계산된 후보(상위 종목)를 기록 파일에 추가하고 기록한 건수를 반환. 실패해도 앱은 계속 동작."""
    try:
        now = pd.Timestamp.now(tz="UTC")
        run_id = now.strftime("%Y%m%d%H%M%S")
        new = []
        for r in rows:
            if r.get("setup_score") is None:
                continue
            f = r.get("factors") or {}
            price = r.get("ctx_price") or r.get("price")
            if not price:
                continue
            rvol = r.get("ctx_rvol_t") if r.get("ctx_rvol_t") is not None else (r.get("vol_ma20_ratio") or 0) / 100
            new.append({
                "run_id": run_id, "logged_at_utc": now.isoformat(), "scan_mode": scan_mode,
                "ticker": _clean_ticker(r), "price": float(price), "grade": r.get("grade"),
                "score": r.get("setup_score"), "setup": r.get("setup"), "why": r.get("why"), "warn": r.get("warn"),
                "f_catalyst": f.get("catalyst"), "f_participation": f.get("participation"),
                "f_extension": f.get("extension"), "f_rr": f.get("rr"), "f_tradability": f.get("tradability"),
                "pct": r.get("ctx_live_pct") if r.get("ctx_live_pct") is not None else r.get("pct_change"),
                "rvol": rvol, "float_turnover": r.get("float_turnover"), "catalyst": r.get("catalyst"),
                "offering_days": r.get("offering_days"), "rr": r.get("ctx_rr"), "stop": r.get("ctx_stop"),
                "res1_name": r.get("ctx_res1_name"), "res1": r.get("ctx_res1"), "vwap": r.get("ctx_vwap"),
                "off_high_pct": r.get("ctx_off_high"), "atr": r.get("atr"), "out_status": "",
            })
        if not new:
            return 0
        with _SCREEN_LOG_LOCK:
            df = pd.concat([_read_screen_log(), pd.DataFrame(new)], ignore_index=True)
            _write_screen_log(df[SCREEN_LOG_COLUMNS])
        return len(new)
    except Exception as _e:
        _log_err("log_screen_results", _e)
        return 0


def _compute_outcome(row) -> dict:
    """기록된 한 건의 '기록 시점 이후 같은 날' 성과를 5분봉으로 계산.
    - MFE/MAE: 기록가 대비 이후 최고가/최저가 변동(%)
    - R 결과: 손절 = 기록가 − ATR 1배(1R), 목표 = +2R. 먼저 닿는 쪽이 결과, 같은 봉에서 둘 다면 손절 우선(보수적).
      둘 다 안 닿으면 정규장 종가 기준 R."""
    t, price = str(row["ticker"]), float(row["price"])
    logged = pd.to_datetime(row["logged_at_utc"], utc=True).tz_convert("America/New_York")
    raw = yf.Ticker(t).history(period="5d", interval="5m", prepost=True)
    if raw is None or raw.empty:
        return {}
    raw.index = pd.to_datetime(raw.index)
    if raw.index.tz is None:
        raw.index = raw.index.tz_localize("UTC")
    idx = raw.index.tz_convert("America/New_York")
    mins = idx.hour * 60 + idx.minute
    same_day = np.array(idx.date) == logged.date()
    bars = raw[(idx >= logged) & same_day & (mins < 960)]       # 기록 이후 ~ 정규장 마감(16:00)
    if bars.empty:
        bars = raw[(idx >= logged) & same_day]
    if bars.empty:
        return {}
    mfe = (float(bars["High"].max()) / price - 1) * 100
    mae = (float(bars["Low"].min()) / price - 1) * 100
    close_pct = (float(bars["Close"].iloc[-1]) / price - 1) * 100
    out = {"out_status": "done", "out_mfe_pct": round(mfe, 2), "out_mae_pct": round(mae, 2),
           "out_close_pct": round(close_pct, 2), "out_R": np.nan}
    stop = row.get("stop")
    if pd.notna(stop) and float(stop) < price:
        risk = price - float(stop)
        target = price + 2 * risk
        r_val = (float(bars["Close"].iloc[-1]) - price) / risk
        for _, b in bars.iterrows():
            if float(b["Low"]) <= float(stop):
                r_val = -1.0
                break
            if float(b["High"]) >= target:
                r_val = 2.0
                break
        out["out_R"] = round(r_val, 2)
    return out


def update_screen_outcomes(max_rows: int = 80) -> tuple:
    """장 마감(16:10 ET) 이후가 된 미완료 기록의 결과를 채운다. 반환: (갱신 건수, 대기 건수)."""
    with _SCREEN_LOG_LOCK:
        df = _read_screen_log()
    if df.empty:
        return 0, 0
    now_et = pd.Timestamp.now(tz="America/New_York")
    todo = df[(df["out_status"].isna()) | (df["out_status"] == "")]
    updated = waiting = 0
    for i, row in todo.head(max_rows).iterrows():
        try:
            logged = pd.to_datetime(row["logged_at_utc"], utc=True).tz_convert("America/New_York")
            if now_et < logged.normalize() + pd.Timedelta(hours=16, minutes=10):
                waiting += 1
                continue
            res = _compute_outcome(row)
            if res:
                for k, v in res.items():
                    df.at[i, k] = v
                updated += 1
            elif (now_et - logged).days >= 4:
                df.at[i, "out_status"] = "no_data"      # 5분봉 보관 기간이 지나 더는 채울 수 없음
        except Exception as _e:
            _log_err("update_screen_outcomes", _e)
    with _SCREEN_LOG_LOCK:
        cur = _read_screen_log()
        # 다른 세션이 그 사이 추가한 기록은 유지하고, 우리가 채운 건만 덮어쓴다
        key = ["run_id", "ticker"]
        upd = df.dropna(subset=["out_status"]).query("out_status != ''")
        cur = cur.drop_duplicates(key, keep="last").set_index(key)
        upd = upd.drop_duplicates(key).set_index(key)
        cur.update(upd[["out_status", "out_mfe_pct", "out_mae_pct", "out_close_pct", "out_R"]])
        _write_screen_log(cur.reset_index()[SCREEN_LOG_COLUMNS])
    return updated, waiting


def _summarize_log(df: pd.DataFrame, by: str) -> pd.DataFrame:
    d = df[df["out_status"] == "done"].copy()
    for c in ("out_R", "out_mfe_pct", "out_mae_pct", "out_close_pct"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    if d.empty:
        return pd.DataFrame()
    g = d.groupby(by)
    out = pd.DataFrame({
        "건수": g["ticker"].count(),
        "승률(R>0,%)": g["out_R"].apply(lambda x: (x.dropna() > 0).mean() * 100 if x.notna().any() else np.nan),
        "평균R": g["out_R"].mean(),
        "평균MFE(%)": g["out_mfe_pct"].mean(),
        "평균MAE(%)": g["out_mae_pct"].mean(),
        "평균종가(%)": g["out_close_pct"].mean(),
    }).round(2)
    return out


# ════════════════════════════════════════════════════════════════
# 상장폐지 확정 · 피인수(합병 확정) 종목 제외
#   상장폐지가 확정됐거나 인수가 확정돼 가격이 고정된 종목은 변동성이 줄고 거래량이 몰려서
#   '급등 전 매집' 패턴처럼 보이므로 순위에서 걸러낸다. (사이드바 체크박스로 켜고 끔)
#   판정 근거: ① 거래소가 OTC/핑크시트 ② 최근 6개월 SEC Form 25·15(상장폐지·등록말소)
#             ③ 최근 뉴스 제목의 확정 표현(delisting determination, will be delisted, 거래정지, 청산 등)
#   '결손 통지(deficiency notice)'·'규정 준수 기간 부여'처럼 아직 확정이 아닌 소식은 제외하지 않고 경고만 한다.
#   키워드 기반이라 오탐이 있을 수 있어, 제외된 종목은 화면의 '제외된 종목'에서 사유·원문을 확인할 수 있다.
# ════════════════════════════════════════════════════════════════
DELIST_NEWS_DAYS = 120
DELIST_SEC_DAYS = 180
_DL_STRIP = _EV_STRIP     # 'Foo Acquisition Corp' 같은 SPAC 상호는 먼저 지운다
_DL_CONFIRM = [re.compile(p, re.I) for p in (
    r"\bwill be delisted\b", r"\bto be delisted\b", r"\bdelisting (?:determination|decision)\b",
    r"\b(?:determination|determined|decision|decided) to delist\b", r"\bstaff (?:delisting )?determination\b",
    r"\bsuspen(?:d|ds|ded|sion)\b[^.]{0,40}\btrading\b", r"\btrading suspension\b", r"\bform 25\b",
    r"\bvoluntar(?:y|ily)\b[^.]{0,30}\bdelist", r"\bdelist\w*\b[^.]{0,40}\b(?:effective|completed|completes|finalized)\b",
    r"\bremoved? from (?:the )?(?:nasdaq|nyse|nyse american|nyse arca)\b",
    r"\b(?:move|moves|moved|transfer|transfers|transferred)\b[^.]{0,30}\b(?:to|onto) (?:the )?otc",
    r"\bdelisted from\b", r"\bdelisting of (?:its |the )?(?:common|ordinary|shares|stock)\b")]
_DL_LIQ = [re.compile(p, re.I) for p in (
    r"\bchapter\s*7\b", r"\bplan of (?:complete )?(?:liquidation|dissolution)\b", r"\bvoluntary liquidation\b",
    r"\bliquidat(?:e|ing) the company\b", r"\bcease[sd]? (?:all )?operations\b",
    r"\bwind(?:ing)?[\s-]*down (?:the )?(?:company|operations|business)\b")]
_DL_ACQ = [re.compile(p, re.I) for p in (
    r"\b(?:to|will|agrees? to|agreed to) be (?:acquired|taken private|bought|purchased)\b",
    r"\bgo(?:es|ing)?[\s-]private\b", r"\btake[\s-]private\b",
    r"\b(?:\$\s?)?\d+(?:\.\d+)? per share in cash\b", r"\ball[\s-]cash (?:deal|transaction|offer)\b")]
_DL_KIND_LABEL = {"delisting": "상장폐지 확정", "liquidation": "파산·청산 진행", "acquired": "피인수(합병 확정)",
                  "otc": "OTC/핑크시트(상장폐지 후 거래 추정)"}


def classify_delisting_text(text):
    """뉴스 제목 한 줄 → 'delisting'(상장폐지 확정) / 'liquidation'(청산) / 'acquired'(피인수 확정) / None"""
    t = _DL_STRIP.sub(" ", str(text or ""))
    if any(p.search(t) for p in _DL_CONFIRM):
        return "delisting"
    if any(p.search(t) for p in _DL_LIQ):
        return "liquidation"
    if any(p.search(t) for p in _DL_ACQ):
        return "acquired"
    return None


@st.cache_data(ttl=3600, show_spinner=False)
def detect_delisting(ticker: str) -> dict:
    """한 종목의 상장폐지·청산·피인수 확정 여부를 판정. 반환: {"kind", "label", "title", "date", "link", "source"} / 해당 없으면 {}
    우선순위: 상장폐지 > 청산 > 피인수 (더 심각한 쪽을 반환)."""
    now = pd.Timestamp.now(tz="UTC")
    found = []      # (심각도 순위, 결과 dict)
    rank = {"delisting": 0, "liquidation": 1, "acquired": 2}
    try:       # ① SEC 서식: Form 25(상장폐지)·Form 15(등록 말소)
        for f in fetch_sec_filings(ticker) or []:
            t = re.sub(r"[\s\-_/]", "", str(f.get("type") or "").upper())
            if not (t in {"25", "25NSE", "25NSEA"} or t.startswith(("1512", "1515", "15F"))):
                continue
            dt = pd.to_datetime(f.get("date"), utc=True, errors="coerce")
            if pd.isna(dt) or (now - dt) > pd.Timedelta(days=DELIST_SEC_DAYS):
                continue
            found.append((0, {"kind": "delisting", "title": f"SEC {f.get('type')} — {f.get('title') or ''}".strip(" —"),
                              "date": dt.strftime("%Y-%m-%d"), "link": f.get("url", ""), "source": "SEC 공시"}))
    except Exception as _e:
        _log_err("detect_delisting_sec:" + ticker, _e)
    try:       # ② 뉴스 제목
        for raw in fetch_yahoo_news(ticker) or []:
            p = parse_yahoo_news_item(raw)
            dt = _news_dt(raw)
            if dt is not None and (now - dt) > pd.Timedelta(days=DELIST_NEWS_DAYS):
                continue
            kind = classify_delisting_text(p.get("title", ""))
            if kind:
                found.append((rank[kind], {"kind": kind, "title": p.get("title", ""),
                                           "date": dt.strftime("%Y-%m-%d") if dt is not None else "",
                                           "link": p.get("link", ""), "source": "뉴스"}))
    except Exception as _e:
        _log_err("detect_delisting_news:" + ticker, _e)
    if not found:
        return {}
    found.sort(key=lambda x: (x[0], x[1].get("date") or ""), reverse=False)
    best = found[0][1]
    best["label"] = _DL_KIND_LABEL[best["kind"]]
    return best


def _delist_excluded(kind: str) -> bool:
    """사이드바 설정에 따라 이 종류를 제외할지 여부. 상장폐지·OTC·청산은 '상장폐지 제외', 피인수는 '피인수 제외' 설정을 따른다."""
    if kind in ("delisting", "liquidation", "otc"):
        return bool(st.session_state.get("excl_delisted", True))
    if kind == "acquired":
        return bool(st.session_state.get("excl_acquired", True))
    return False


def filter_delisted(rows: list, limit: int = 60, max_workers: int = 10) -> tuple:
    """순위 후보에서 상장폐지 확정(·청산·피인수 확정) 종목을 제거. 반환: (남은 행, 제외된 행 목록)
    상위 limit개만 뉴스·공시를 조회한다(속도). OTC/핑크시트 상장 종목은 조회 없이 바로 제외."""
    if not (st.session_state.get("excl_delisted", True) or st.session_state.get("excl_acquired", True)):
        return rows, []
    excluded, status = [], {}
    otc_re = re.compile(r"otc|pink|pnk|grey|gray", re.I)

    def _clean(r):
        return str(r.get("ticker", "")).strip()

    to_check = []
    for r in rows[:limit]:
        if otc_re.search(str(r.get("exchange") or "")):
            status[_clean(r)] = {"kind": "otc", "label": _DL_KIND_LABEL["otc"], "title": str(r.get("exchange")),
                                 "date": "", "link": "", "source": "거래소"}
        else:
            to_check.append(_clean(r))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for t, res in zip(to_check, ex.map(detect_delisting, to_check)):
            if res:
                status[t] = res
    kept = []
    for r in rows:
        st_ = status.get(_clean(r))
        if st_ and _delist_excluded(st_["kind"]):
            excluded.append({"티커": _clean(r), "종목명": (r.get("name") or "")[:24], "사유": st_["label"],
                             "출처": st_["source"], "일자": st_["date"], "근거": st_["title"][:120], "링크": st_.get("link", "")})
        else:
            kept.append(r)
    return kept, excluded


def render_excluded_expander(state_key: str):
    """제외된 종목을 사유·원문 링크와 함께 보여주는 접이식 표 (오탐 확인용)."""
    ex = st.session_state.get(state_key) or []
    if not ex:
        return
    with st.expander(f"제외된 종목 {len(ex)}개 (상장폐지 확정·피인수·청산 등)", expanded=False):
        st.dataframe(pd.DataFrame(ex), use_container_width=True, hide_index=True,
                     column_config={"링크": st.column_config.LinkColumn("링크", display_text="원문")})
        st.caption("키워드 기반 판정이라 오탐이 있을 수 있습니다. 잘못 제외된 종목이 있으면 사이드바 설정을 끄거나 원문을 확인하세요.")


def render_delist_banner(ticker: str):
    """종목 상세 화면 경고 카드 (설정과 무관하게 항상 표시)."""
    res = detect_delisting(ticker)
    if res:
        link = _safe_url(res.get("link", ""))
        link_html = f' · <a href="{link}" target="_blank" rel="noopener">원문 →</a>' if link else ""
        body = (
            _v5d_row("down", f"<strong>{_safe_html(res['label'])} 감지</strong> "
                             f"({_safe_html(res['source'])} · {_safe_html(res['date'])})")
            + _v5d_row("neu", f"{_safe_html(res['title'])}{link_html}")
            + '<div class="v5d-foot">키워드 기반 자동 판정이라 원문 확인이 필요합니다. '
              '이 종목의 점수는 신뢰하지 마세요.</div>'
        )
        st.markdown(_v5d_card("상장폐지·청산 경고", body, risk=True), unsafe_allow_html=True)


# ════════════════════════════════════════════════════════════════
# 급등 전 매집 · 돌파 임박 예측 점수 (calc_prebreakout_score)
#
# 기존 종합점수는 등락률·거래량처럼 '이미 터진 뒤'의 값을 더해서, 급등한 종목일수록 점수가 높았습니다.
# 이 점수는 반대로 "아직 안 올랐는데 터질 준비가 된 자리"를 찾습니다 (일봉 기준).
#
#   ① 변동성 축소 (25%) : 볼린저밴드 폭이 최근 6개월 중 얼마나 좁은지 + 최근 5일 일중 변동폭이 이전 20일보다 줄었는지
#   ② 거래량 선행·매집 (35%) : 가격은 조용한데 거래량이 먼저 늘었는가 (5일/이전 평균 배율, 상승일/하락일 거래량 비,
#                              OBV 20일 변화)
#   ③ 20일선 직전 (25%) : 20일선 바로 아래~위 2% 이내인지, 20일선이 꺾이지 않았는지, 20일 고점까지 거리가 가까운지
#   ④ 미과열 (15%)      : 최근 5일·당일 상승률이 작고 RSI가 과열(75↑)이 아닌지
#   → 가중 기하평균(곱셈형): 한 요소라도 약하면 전체가 낮아집니다.
#   게이트: 이미 급등(당일 +10% 또는 5일 +25% 이상)이면 상한 30점, 20일 평균 거래대금 $50만 미만이면 상한 40점
#   단계: 75↑ 임박 / 60↑ 준비 / 45↑ 관찰 / 미만 해당없음
# 구간·가중치는 경험칙입니다. '급등 전 스캐너' 하단의 기록으로 단계별 5일 내 +10% 적중률을 확인하며 보정하세요.
# 2026-12-24 가중치·필터 감사 승인 개정: contraction 30→25, accumulation 30→35 (거래량 선행·매집 비중 확대, 합계 1.00 유지),
#   '이미 급등' 상한 45→30(주석과 일치), 유동성 게이트 평균 거래대금 $30만→$50만.
# ════════════════════════════════════════════════════════════════
PREBREAK_WEIGHTS = {"contraction": 0.25, "accumulation": 0.35, "ma20": 0.25, "notext": 0.15}
PREBREAK_MIN_ADV = 500_000     # 20일 평균 거래대금($) 하한 — 미만이면 상한 40점 (2026-12-24: $30만→$50만)
PREBREAK_CUTS = (("임박", 75), ("준비", 60), ("관찰", 45))


def calc_prebreakout_score(hist: pd.DataFrame) -> dict:
    """일봉(calc_indicators 적용 완료)으로 '급등 전 매집·돌파 임박' 점수를 계산.
    반환: {score, stage, why, warn, factors{...}, metrics{...}}  — 데이터가 부족하면 {}"""
    try:
        d = hist.dropna(subset=["Close", "High", "Low", "Volume"])
        if len(d) < 45:
            return {}
        c, h, l, v = d["Close"].astype(float), d["High"].astype(float), d["Low"].astype(float), d["Volume"].astype(float)
        price = float(c.iloc[-1])
        if price <= 0:
            return {}
        why, warn, caps = [], [], []

        # ── ① 변동성 축소 ─────────────────────────────────
        bbw = d["BB_WIDTH"].dropna().tail(126)                   # 최근 약 6개월 볼린저밴드 폭
        bb_rank = float((bbw <= bbw.iloc[-1]).mean()) if len(bbw) >= 30 else 0.5   # 0에 가까울수록 가장 좁음
        day_rng = (h - l) / c * 100                              # 일중 변동폭(%)
        rng5 = float(day_rng.tail(5).mean())
        rng_base = float(day_rng.iloc[-25:-5].mean())
        contraction = (rng5 / rng_base) if rng_base > 0 else 1.0   # 1 미만이면 최근 변동폭이 줄어든 것
        f_con = 0.6 * _clamp01(1 - bb_rank / 0.5) + 0.4 * _clamp01((1.0 - contraction) / 0.5)
        f_con = max(f_con, 0.05)
        why.append(f"BB폭 하위 {bb_rank * 100:.0f}%")
        if contraction < 0.85:
            why.append(f"변동폭 {contraction:.2f}배로 축소")

        # ── ② 거래량 선행 · 매집 ──────────────────────────
        v_base = float(v.iloc[-65:-5].mean())
        vr5 = (float(v.tail(5).mean()) / v_base) if v_base > 0 else 0.0
        a1 = _clamp01((vr5 - 0.8) / 1.0)                          # 0.8배→0, 1.8배→1
        last15 = d.tail(15)
        up_mask = last15["Close"].astype(float).diff() > 0
        dn_mask = last15["Close"].astype(float).diff() < 0
        up_vol = float(last15.loc[up_mask, "Volume"].sum())
        dn_vol = float(last15.loc[dn_mask, "Volume"].sum())
        ud = (up_vol / dn_vol) if dn_vol > 0 else (3.0 if up_vol > 0 else 1.0)
        a2 = _clamp01((ud - 0.9) / 1.1)                            # 0.9→0, 2.0→1
        obv = (np.sign(c.diff().fillna(0)) * v).cumsum()
        vol20 = float(v.tail(20).sum())
        obv_chg = float(obv.iloc[-1] - obv.iloc[-21]) / vol20 if vol20 > 0 and len(obv) > 21 else 0.0
        a3 = _clamp01(obv_chg / 0.3)
        f_acc = max(0.4 * a1 + 0.35 * a2 + 0.25 * a3, 0.05)
        why.append(f"5일 거래량 {vr5:.1f}배")
        if ud >= 1.3:
            why.append(f"상승일/하락일 거래량 {ud:.1f}배")
        if obv_chg > 0.1:
            why.append("OBV 상승")

        # ── ③ 20일선 직전 ─────────────────────────────────
        ma20 = float(d["MA20"].iloc[-1])
        dist = (price / ma20 - 1) * 100 if ma20 > 0 else 0.0       # +면 20일선 위
        if -4 <= dist <= 2:
            p1 = 1.0
        elif 2 < dist <= 6:
            p1 = 1 - (dist - 2) / 4 * 0.7
        elif dist > 6:
            p1 = 0.15
        else:
            p1 = max(0.1, 1 - (-4 - dist) / 8)
        ma20_prev = float(d["MA20"].iloc[-6])
        slope = (ma20 / ma20_prev - 1) * 100 if ma20_prev > 0 else 0.0
        p2 = 1.0 if slope >= -0.5 else 0.6
        hi20 = float(h.tail(20).max())
        to_hi = (hi20 / price - 1) * 100
        p3 = 1.0 if to_hi <= 5 else (1.0 - (to_hi - 5) / 7 * 0.5 if to_hi <= 12 else 0.3)
        f_ma = max(0.55 * p1 + 0.20 * p2 + 0.25 * p3, 0.05)
        why.append(f"20일선 대비 {dist:+.1f}%")
        why.append(f"20일 고점까지 {to_hi:.1f}%")
        if slope < -0.5:
            warn.append("20일선 하락 중")

        # ── ④ 미과열(아직 안 오른 상태) ────────────────────
        today_pct = (price / float(c.iloc[-2]) - 1) * 100
        r5 = (price / float(c.iloc[-6]) - 1) * 100
        if today_pct > 10 or r5 > 25:
            n_ext = 0.1
            caps.append((30, "이미 급등"))
            warn.append(f"이미 급등(당일 {today_pct:+.0f}% · 5일 {r5:+.0f}%)")
        elif r5 > 12 or today_pct > 6:
            n_ext = 0.4
            warn.append(f"단기 상승 진행(5일 {r5:+.0f}%)")
        elif r5 > 8:
            n_ext = 0.7
        elif r5 >= -8:
            n_ext = 1.0
        else:
            n_ext = 0.6
            warn.append(f"5일 {r5:+.0f}% 하락")
        rsi = float(d["RSI"].iloc[-1]) if pd.notna(d["RSI"].iloc[-1]) else 50.0
        rsi_f = 1.0 if 40 <= rsi <= 65 else (0.8 if rsi <= 75 and rsi > 65 else (0.5 if rsi > 75 else 0.7))
        if rsi > 75:
            warn.append(f"RSI {rsi:.0f} 과열")
        f_not = max(0.7 * n_ext + 0.3 * rsi_f, 0.05)

        # ── 게이트: 유동성 ────────────────────────────────
        adv = float((c * v).tail(20).mean())                       # 20일 평균 거래대금($)
        if adv < PREBREAK_MIN_ADV:
            caps.append((40, "거래대금 부족"))
            warn.append(f"20일 평균 거래대금 ${adv / 1000:,.0f}K")

        w = PREBREAK_WEIGHTS
        raw = (f_con ** w["contraction"]) * (f_acc ** w["accumulation"]) * (f_ma ** w["ma20"]) * (f_not ** w["notext"])
        score = raw * 100
        cap_val = min([x[0] for x in caps], default=100)
        score = min(score, cap_val)
        stage = "해당없음"
        for name, cut in PREBREAK_CUTS:
            if score >= cut:
                stage = name
                break
        return {
            "score": round(score, 1), "raw_score": round(raw * 100, 1), "stage": stage,
            "why": " · ".join(why), "warn": " · ".join(warn),
            "cap": cap_val if caps else None, "cap_reason": min(caps, key=lambda x: x[0])[1] if caps else "",
            "factors": {"contraction": round(f_con, 2), "accumulation": round(f_acc, 2),
                        "ma20": round(f_ma, 2), "notext": round(f_not, 2)},
            "metrics": {"price": price, "today_pct": today_pct, "r5": r5, "bb_rank": bb_rank * 100,
                        "contraction": contraction, "vr5": vr5, "ud": ud, "obv_chg": obv_chg,
                        "ma20_dist": dist, "to_hi20": to_hi, "rsi": rsi, "adv": adv},
        }
    except Exception as _e:
        _log_err("calc_prebreakout_score", _e)
        return {}


@st.cache_data(ttl=300, show_spinner=False)
def prebreakout_enrich(tickers: tuple) -> dict:
    """후보 종목들의 일봉을 병렬로 받아 돌파 임박 점수를 계산. 반환: {티커: 결과 dict}"""
    def _one(t):
        try:
            hist = fetch_history(t)
            if hist is None or hist.empty or len(hist) < 45:
                return t, {}
            res = calc_prebreakout_score(calc_indicators(hist.dropna()))
            return t, res
        except Exception as _e:
            _log_err("prebreakout_enrich:" + t, _e)
            return t, {}
    out = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for t, res in ex.map(_one, tickers):
            out[t] = res
    return out


# ════════════════════════════════════════════════════════════════
# 급등 전 매집 스캐너 v0.4 — 프리마켓 '갭 이어가기(Gap & Go)' 후보 선별 (당일~익일 단타용)
#
# 설계 근거(실전 자료 종합, 검증된 백테스트 아님):
#   · 대부분의 갭은 꺾인다. 이어가는 갭은 '종목 고유 촉매 + 평소보다 높은 프리마켓 거래량 + 작은 플로트' 프로필을 가진다.
#   · 갭 5~15%가 이어갈 가능성이 높은 구간, 개장 후 프리마켓 고점 돌파 + VWAP 유지가 진입 확인.
#   · 호재와 증자(오퍼링)가 같이 나오면 오히려 하락 → 제외. 역분할은 제외 대신 등급 상한 B(2026-12-06 백테스트 개정). 인수 확정(가격 고정)·상장폐지도 제외.
#
# v0.4 — 프리마켓 전용 보정 (일반 일봉 점수와 다르게 매기는 부분)
#   ① 시간대 보정: 프리마켓 거래량은 시간이 갈수록 쌓이므로, 지금까지 거래량을 '그 시각까지 보통 쌓이는 비율'로 나눠
#      프리마켓 마감 시점 예상 거래량으로 환산해 평가한다 (곡선 GAPGO_PM_CURVE는 가정값, 기록으로 보정).
#   ② 신뢰도: 07:00 ET 이전이거나 최근 1시간 동안 체결이 듬성듬성하면 가격이 불안정 → 등급 상한 B + 경고.
#   ③ 강도(20점): 프리마켓 VWAP 위 위치 + 프리마켓 고점 유지 + 최근 30분 거래량 가속 (일봉 대신 실시간 힘을 본다).
#   ④ 촉매 신선도: 24시간 넘은 뉴스는 갭의 재료로 보기 어려워 촉매 점수 ×0.7 + 등급 상한 B.
#   ⑤ 대형·중형주 모드(시총 20억$ 이상 또는 플로트 상한 초과): 플로트 대신 '시장(QQQ 프리마켓) 동조'를 보고,
#      거래량·갭 기준을 낮춘다. 대형주는 종목 고유 수급보다 시장·섹터 흐름이 더 크게 작용하기 때문.
#
#   [제외 필터]  평균거래량 부족 · (소형) 플로트 초과 · 증자 뉴스/공시 직후 · 상장폐지/피인수/OTC
#               (역분할 뉴스는 2026-12-06 백테스트 개정으로 제외 → 등급 상한 B)
#   [점수 100]  소형: 촉매25 + 프리마켓거래량25 + 강도20 + 갭10 + 플로트10 + 일봉위치10
#               대형: 촉매25 + 프리마켓거래량20 + 강도20 + 갭10 + 시장동조15 + 일봉위치10
#   [등급]      A 75↑ / B 60↑ / C 45↑ / 미만 —
#   [등급 상한] 1달러 미만 · 증자 공시 14일 이내 · 역분할 뉴스 30일 이내 · 갭 과대 · 프리마켓 고점 대비 -10%↓ · 07:00 ET 이전 · 체결 듬성듬성 · 24시간 넘은 촉매 → 최대 B
#               촉매 미확인 → 최대 C
#   [시장 보정] 소형: IWM이 20일선 아래+5일 하락(일봉) 또는 프리마켓 -1%↓ / 대형: QQQ 프리마켓 -1%↓ → 등급 한 단계 하향
# 가중치·구간은 초안입니다. 하단 '예측 검증' 기록(등급·모드·스캔 시간대별 적중률)으로 보정하세요.
# ════════════════════════════════════════════════════════════════
GAPGO_WEIGHTS = {
    "small": {"catalyst": 25, "pm_volume": 25, "strength": 20, "gap": 10, "float": 10, "daily": 10},
    "large": {"catalyst": 25, "pm_volume": 20, "strength": 20, "gap": 10, "market": 15, "daily": 10},
}
GAPGO_GRADES = (("A", 75), ("B", 60), ("C", 45))
GAPGO_GRADE_ORDER = ["A", "B", "C", "—"]
GAPGO_MIN_AVG_VOL = 200_000          # 소형: 평균거래량 하한(주) (2026-12-06 백테스트 개정: 40만→20만 주)
GAPGO_LARGE_MIN_AVG_VOL = 1_000_000  # 대형·중형: 평균거래량 하한(주)
GAPGO_LARGE_MCAP = 2_000_000_000     # 이 시가총액 이상이면 대형·중형 모드
GAPGO_MAX_FLOAT = 20_000_000         # 소형: 플로트 상한(주)
GAPGO_OFFER_EXCLUDE_DAYS = 3         # 증자 관련 공시가 이 일수 이내면 제외
GAPGO_OFFER_CAP_DAYS = 14            # 이 일수 이내면 등급 상한 B
GAPGO_REVERSE_SPLIT_DAYS = 30
GAPGO_EARLY_MIN = 420                # 07:00 ET (04:00부터의 분이 아니라 하루 중 분)
# 04:00 ET부터 해당 시각(ET 하루 중 분)까지 프리마켓 거래량이 전체의 몇 %쯤 쌓이는지에 대한 '가정' 곡선
GAPGO_PM_CURVE = ((240, 0.00), (300, 0.03), (360, 0.07), (420, 0.15), (480, 0.32), (510, 0.45), (540, 0.70), (570, 1.00))


def _gg_clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(x)))


def gapgo_expected_fraction(minute) -> float:
    """04:00 ET부터 minute(ET 하루 중 분, 예: 07:00=420)까지 프리마켓 거래량이 전체의 몇 %쯤 쌓이는 게 보통인지(가정 곡선, 0~1).
    minute이 None이거나 09:30(570) 이후면 1.0."""
    if minute is None:
        return 1.0
    m = float(minute)
    pts = GAPGO_PM_CURVE
    if m >= pts[-1][0]:
        return 1.0
    if m <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= m <= x1:
            return y0 + (y1 - y0) * (m - x0) / (x1 - x0)
    return 1.0


def gapgo_project_volume(pm_volume: float, minute) -> float:
    """지금까지 프리마켓 거래량을 프리마켓 마감 시점 예상 거래량으로 환산. 너무 이른 시각의 과대 환산을 막으려고
    기대 비율의 하한을 0.15로 둔다 (07:00 ET 이전은 보수적으로 환산)."""
    return float(pm_volume) / max(gapgo_expected_fraction(minute), 0.15)


def gapgo_gap_factor(gap_pct: float, large: bool = False) -> float:
    """갭 크기 점수(0~1). 소형: 5~15% 만점·15~30% 1.0→0.5·30% 초과 0.3. 대형·중형: 3~10% 만점·10~20% 1.0→0.5·20% 초과 0.3."""
    g = float(gap_pct)
    if g <= 0:
        return 0.0
    lo, hi, top = (3.0, 10.0, 20.0) if large else (5.0, 15.0, 30.0)
    if g < lo:
        return g / lo
    if g <= hi:
        return 1.0
    if g <= top:
        return 1.0 - (g - hi) / (top - hi) * 0.5
    return 0.3


def gapgo_pmvol_factor(projected_volume: float, avg_volume, large: bool = False) -> float:
    """프리마켓 '예상 마감 거래량' ÷ 평균 일거래량. 소형 5%→0점·50%→만점, 대형·중형 2%→0점·20%→만점. 평균을 모르면 0.3."""
    if not avg_volume or float(avg_volume) <= 0:
        return 0.3
    lo, hi = (0.02, 0.20) if large else (0.05, 0.50)
    return _gg_clamp((float(projected_volume) / float(avg_volume) - lo) / (hi - lo))


def gapgo_float_factor(float_shares, pm_volume: float, rot_full: float = 0.25) -> float:
    """플로트 점수(0~1) = 0.7×크기 + 0.3×프리마켓 회전율. 1천만 주 이하 만점, 2천만 주에서 0.6. 플로트를 모르면 중립 0.5."""
    if not float_shares or float(float_shares) <= 0:
        return 0.5
    f = float(float_shares)
    base = 1.0 if f <= 10_000_000 else _gg_clamp(1.0 - (f - 10_000_000) / 10_000_000 * 0.4)
    rot = _gg_clamp((float(pm_volume) / f) / rot_full)    # 회전율 만점 기준: 프리마켓 25%, 정규장·마감 후는 하루 100%
    return 0.7 * base + 0.3 * rot


def gapgo_strength_factor(price, pm_vwap, pm_high, vol30, pm_volume, elapsed_min) -> float:
    """프리마켓 강도(0~1) = 0.4×VWAP 위 위치 + 0.4×고점 유지 + 0.2×최근 30분 거래 가속. 정보가 없는 항목은 중립 0.5.
    · VWAP: 가격이 프리마켓 VWAP보다 -3%면 0, +2% 이상이면 1
    · 고점 유지: 프리마켓 고점 대비 0%면 1, -10%면 0
    · 가속: 최근 30분 거래량이 전체 평균 30분 몫의 1.5배 이상이면 1, 0.5배 이하면 0 (경과 60분 미만이면 중립)"""
    px = float(price or 0)
    if pm_vwap and px > 0:
        vwap = _gg_clamp(((px / float(pm_vwap) - 1) * 100 + 3.0) / 5.0)
    else:
        vwap = 0.5
    if pm_high and px > 0 and float(pm_high) > 0:
        hold = _gg_clamp(1.0 + ((px / float(pm_high) - 1) * 100) / 10.0)
    else:
        hold = 0.5
    if vol30 is not None and pm_volume and elapsed_min and float(elapsed_min) >= 60:
        accel = _gg_clamp((float(vol30) / (float(pm_volume) * 30.0 / float(elapsed_min)) - 0.5) / 1.0)
    else:
        accel = 0.5
    return 0.4 * vwap + 0.4 * hold + 0.2 * accel


def gapgo_market_factor(qqq_pm) -> float:
    """대형·중형주용 시장 동조 점수(0~1): QQQ 프리마켓이 -1%면 0, +0.3% 이상이면 1. 모르면 중립 0.5."""
    if qqq_pm is None:
        return 0.5
    return _gg_clamp((float(qqq_pm) + 1.0) / 1.3)


def gapgo_daily_factor(daily_score, pm_price: float, hi20, day2: bool = False) -> float:
    """일봉 위치 점수(0~1) = 0.6×(돌파임박 점수/75) + 0.4×(프리마켓 가격이 20일 고점을 뚫었거나 가까운 정도).
    전일 급등(2일차 갭)은 '이미 급등' 감점을 적용하지 않고 중립 0.5로 둔다. 정보가 없으면 중립."""
    if day2 or daily_score is None:
        part1 = 0.5
    else:
        part1 = _gg_clamp(float(daily_score) / 75.0)
    if hi20 and pm_price and float(pm_price) > 0:
        if float(pm_price) >= float(hi20) * 0.99:
            part2 = 1.0
        else:
            part2 = _gg_clamp(1.0 - ((float(hi20) / float(pm_price) - 1) * 100) / 10.0)
    else:
        part2 = 0.5
    return 0.6 * part1 + 0.4 * part2


def gapgo_grade(score: float) -> str:
    for name, cut in GAPGO_GRADES:
        if score >= cut:
            return name
    return "—"


def _gg_demote(grade: str) -> str:
    i = GAPGO_GRADE_ORDER.index(grade) if grade in GAPGO_GRADE_ORDER else len(GAPGO_GRADE_ORDER) - 1
    return GAPGO_GRADE_ORDER[min(i + 1, len(GAPGO_GRADE_ORDER) - 1)]


def _gg_cap_grade(grade: str, cap: str) -> str:
    """등급이 cap보다 좋으면 cap으로 낮춘다 (A가 가장 좋음)."""
    gi = GAPGO_GRADE_ORDER.index(grade) if grade in GAPGO_GRADE_ORDER else 3
    ci = GAPGO_GRADE_ORDER.index(cap)
    return GAPGO_GRADE_ORDER[max(gi, ci)]


def gapgo_cheap_exclusion(avg_volume, float_shares, min_avg_vol: int = GAPGO_MIN_AVG_VOL,
                          max_float: int = GAPGO_MAX_FLOAT) -> str:
    """네트워크 없이 판단되는 제외 사유. 통과하면 빈 문자열. 값을 모르면(None) 제외하지 않는다."""
    if avg_volume is not None and float(avg_volume) < min_avg_vol:
        return f"평균거래량 부족({float(avg_volume) / 1000:,.0f}K주)"
    if float_shares is not None and float(float_shares) > max_float:
        return f"플로트 초과({float(float_shares) / 1e6:,.1f}M주)"
    return ""


def calc_gapgo_score(r: dict) -> dict:
    """갭 이어가기 점수. 입력 r 키(없으면 None 취급):
      mode('small'/'large'), pm_gap, pm_volume, pm_price, pm_high, pm_vwap, pm_last_min(ET 하루 중 분), pm_vol_30, pm_active60,
      avg_volume, float_shares, catalyst_score, catalyst_hours, offering_days, offering_news, reverse_split,
      daily_score, daily_cap_reason, hi20, regime, iwm_pm, qqq_pm, min_avg_vol, max_float
    반환: {excluded(사유 또는 ''), score, grade, mode, proj_ratio(예상 마감 거래량÷평균), parts{항목: 0~1}, why, warn}"""
    large = (r.get("mode") == "large")
    gap = float(r.get("pm_gap") or 0)
    pm_vol = float(r.get("pm_volume") or 0)
    pm_px = float(r.get("pm_price") or 0)
    avg_vol, fl = r.get("avg_volume"), r.get("float_shares")
    off_days = r.get("offering_days")
    last_min = r.get("pm_last_min")
    why, warn = [], []

    # ── 제외 필터 ─────────────────────────────────────
    min_avg = r.get("min_avg_vol", GAPGO_LARGE_MIN_AVG_VOL if large else GAPGO_MIN_AVG_VOL)
    max_fl = float("inf") if large else r.get("max_float", GAPGO_MAX_FLOAT)
    ex = gapgo_cheap_exclusion(avg_vol, fl, min_avg, max_fl)
    if not ex and r.get("offering_news"):
        ex = "증자·오퍼링 뉴스(72시간 이내)"
    if not ex and off_days is not None and off_days <= GAPGO_OFFER_EXCLUDE_DAYS:
        ex = f"증자 관련 공시 {off_days}일 전"
    if ex:
        return {"excluded": ex, "score": 0.0, "grade": "—", "mode": "large" if large else "small",
                "proj_ratio": None, "parts": {}, "why": "", "warn": ""}

    # ── 점수 ──────────────────────────────────────────
    # 야후 프리마켓 봉은 거래량이 0으로 내려와 pm_vol이 사실상 항상 0이다.
    # 거래량을 0점으로 매기면 전 종목이 25점을 일률로 잃으므로, 모르는 거래량은
    # 중립(0.5)으로 처리하고 예상 거래량 비율도 표시하지 않는다.
    proj = gapgo_project_volume(pm_vol, last_min) if pm_vol > 0 else None
    proj_ratio = (proj / float(avg_vol)) if (proj is not None and avg_vol) else None
    elapsed = (float(last_min) - 240.0) if last_min is not None else None
    cat_s = _gg_clamp(r.get("catalyst_score") or 0.0)
    cat_h = r.get("catalyst_hours")
    stale = cat_s > 0 and cat_h is not None and cat_h > 24
    day2 = (r.get("daily_cap_reason") == "이미 급등")
    parts = {
        "catalyst": cat_s * (0.7 if stale else 1.0),
        "pm_volume": gapgo_pmvol_factor(proj, avg_vol, large) if proj is not None else 0.5,
        "strength": gapgo_strength_factor(pm_px, r.get("pm_vwap"), r.get("pm_high"), r.get("pm_vol_30"), pm_vol, elapsed),
        "gap": gapgo_gap_factor(gap, large),
        "daily": gapgo_daily_factor(r.get("daily_score"), pm_px, r.get("hi20"), day2),
    }
    if large:
        parts["market"] = gapgo_market_factor(r.get("qqq_pm"))
    else:
        parts["float"] = gapgo_float_factor(fl, proj if proj is not None else 0)
    W = GAPGO_WEIGHTS["large" if large else "small"]
    score = sum(W[k] * parts[k] for k in W)
    grade = gapgo_grade(score)

    # ── 근거·경고, 등급 상한 ───────────────────────────
    why.append(f"갭 {gap:+.1f}%")
    if proj_ratio is not None:
        why.append(f"예상 프리마켓 거래량 평균의 {proj_ratio * 100:.0f}%")
    if large:
        why.append("대형·중형주 모드")
    if cat_s > 0:
        why.append("촉매 있음")
    else:
        warn.append("촉매 미확인(뉴스 지연 가능)")
        grade = _gg_cap_grade(grade, "C")
    if stale:
        warn.append(f"촉매가 {cat_h:.0f}시간 전 뉴스(갭의 직접 재료 아닐 수 있음)")
        grade = _gg_cap_grade(grade, "B")
    if last_min is not None and last_min < GAPGO_EARLY_MIN:
        warn.append("07:00 ET 이전: 거래가 얇아 잠정 점수")
        grade = _gg_cap_grade(grade, "B")
    # 야후 프리마켓 봉은 Volume=0이라 pm_active60(거래 있던 분 수)이 항상 0이다 → 거래량을 모르면 이 검사는 건너뛴다
    if pm_vol > 0 and last_min is not None and r.get("pm_active60") is not None:
        den = max(1.0, min(60.0, float(last_min) - 240.0 + 1.0))
        if float(r["pm_active60"]) / den < 0.20:
            warn.append("최근 1시간 체결이 듬성듬성(가격 신뢰↓)")
            grade = _gg_cap_grade(grade, "B")
    if fl is None or not fl:
        if not large:
            warn.append("플로트 확인 필요")
    if day2:
        warn.append("전일 급등(2일차 갭)")
    if pm_px and pm_px < NASDAQ_MIN_BID:
        warn.append("1달러 미만: 나스닥 최저가 요건·역분할 위험")
        grade = _gg_cap_grade(grade, "B")
    if off_days is not None and off_days <= GAPGO_OFFER_CAP_DAYS:
        warn.append(f"증자 관련 공시 {off_days}일 전(희석 위험)")
        grade = _gg_cap_grade(grade, "B")
    if r.get("reverse_split"):
        # 2026-12-06 백테스트 개정: 역분할 30일 이내 종목은 제외하지 않고 등급 상한 B를 적용한다.
        warn.append(f"역분할 뉴스({GAPGO_REVERSE_SPLIT_DAYS}일 이내) → 등급 상한 B")
        grade = _gg_cap_grade(grade, "B")
    pm_high = r.get("pm_high")
    if pm_high and pm_px and float(pm_high) > 0 and pm_px < float(pm_high) * 0.90:
        warn.append(f"프리마켓 고점 대비 {(pm_px / float(pm_high) - 1) * 100:.0f}% (꺾이는 중)")
        grade = _gg_cap_grade(grade, "B")
    if gap > (20 if large else 30):
        warn.append(f"갭 {20 if large else 30}% 초과(소진 위험)")
        grade = _gg_cap_grade(grade, "B")
    if large:
        q = r.get("qqq_pm")
        weak, wtxt = (q is not None and q <= -1.0), "나스닥(QQQ) 프리마켓 -1%↓: 등급 한 단계 하향"
    else:
        i = r.get("iwm_pm")
        weak = (r.get("regime") == "약세") or (i is not None and i <= -1.0)
        wtxt = "소형주 약세장: 등급 한 단계 하향"
    if weak:
        warn.append(wtxt)
        grade = _gg_demote(grade)
    return {"excluded": "", "score": round(score, 1), "grade": grade, "mode": "large" if large else "small",
            "proj_ratio": proj_ratio, "parts": {k: round(v, 2) for k, v in parts.items()},
            "why": " · ".join(why), "warn": " · ".join(warn)}


@st.cache_data(ttl=300, show_spinner=False)
def fetch_market_regime() -> dict:
    """소형주(IWM)·대형주(SPY) 일봉으로 시장 환경 라벨: 강세/중립/약세. 실패하면 '알 수 없음'.
    약세 = IWM 종가가 20일선 아래 + 최근 5일 하락 / 강세 = 20일선 위 + 5일 상승."""
    try:
        out = {}
        for sym in ("IWM", "SPY"):
            c = yf.Ticker(sym).history(period="3mo")["Close"].dropna()
            if len(c) < 25:
                return {"label": "알 수 없음"}
            out[sym] = {"vs_ma20": (float(c.iloc[-1]) / float(c.tail(20).mean()) - 1) * 100,
                        "ret5": (float(c.iloc[-1]) / float(c.iloc[-6]) - 1) * 100}
        iw = out["IWM"]
        label = "약세" if (iw["vs_ma20"] < 0 and iw["ret5"] < 0) else ("강세" if (iw["vs_ma20"] > 0 and iw["ret5"] > 0) else "중립")
        return {"label": label, "iwm_vs_ma20": iw["vs_ma20"], "iwm_ret5": iw["ret5"], "spy_ret5": out["SPY"]["ret5"]}
    except Exception as _e:
        _log_err("fetch_market_regime", _e)
        return {"label": "알 수 없음"}


@st.cache_data(ttl=60, show_spinner=False)
def fetch_index_premarket() -> dict:
    """QQQ(나스닥100)·IWM(러셀2000)의 프리마켓 등락률(%, 전일 정규장 종가 대비). 체결이 없으면 해당 값은 None.
    대형·중형주의 '시장 동조' 점수와 소형주 약세 보정(IWM -1%↓)에 쓴다."""
    out = {"QQQ": None, "IWM": None}
    for sym in list(out):
        try:
            stats = compute_pm_stats(yf.Ticker(sym).history(period="5d", interval="30m", prepost=True))
            if stats:
                out[sym] = stats["pm_gap"]
        except Exception as _e:
            _log_err("fetch_index_premarket:" + sym, _e)
    return out


def _recent_reverse_split(ticker: str, days: int = GAPGO_REVERSE_SPLIT_DAYS) -> bool:
    """최근 days일 야후 뉴스 제목에 역분할(주식병합) 키워드가 있으면 True."""
    now = pd.Timestamp.now(tz="UTC")
    try:
        for raw in fetch_yahoo_news(ticker) or []:
            dt = _news_dt(raw)
            if dt is not None and (now - dt) > pd.Timedelta(days=days):
                continue
            title = parse_yahoo_news_item(raw).get("title", "")
            if any(p.search(title) for p in _REVERSE_SPLIT_PATTERNS):
                return True
    except Exception as _e:
        _log_err("_recent_reverse_split:" + ticker, _e)
    return False


def _et_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="America/New_York")


def _premarket_status_text() -> str:
    """지금이 미국 프리마켓(04:00~09:30 ET, 평일)인지 알려주는 안내 문구. 프리마켓이면 빈 문자열."""
    t = _et_now()
    mins = t.hour * 60 + t.minute
    if t.weekday() < 5 and 240 <= mins < 570:
        return ""
    return (f"지금은 프리마켓 시간이 아닙니다(미국 동부 {t.strftime('%a %H:%M')}). "
            "가장 최근 프리마켓 데이터 기준이거나 결과가 비어 있을 수 있습니다. "
            "프리마켓은 한국시간 11월~3월 18:00~23:30, 3월~11월 17:00~22:30입니다.")


def run_gapgo_scan(min_gap: float, max_gap: float, price_lo: float, price_hi: float, min_pm_vol: int,
                   max_cap_m: int, min_avg_vol: int, max_float: int, include_large: bool = False) -> dict:
    """프리마켓 갭 후보 수집 → 평균거래량·플로트 확인(소형/대형 모드 결정) → 상장폐지/피인수 제외 → 촉매·증자·역분할(등급 상한)
    → 일봉 위치 → 점수. include_large=True면 시총 상한을 풀고 대형·중형주를 별도 점수로 평가한다.
    반환: {rows(점수순), excluded(사유 목록), delist_excluded, regime, idx_pm, n_base, data_min(마지막 체결 ET 분)}"""
    regime = fetch_market_regime()
    idx_pm = fetch_index_premarket()
    try:
        base = fetch_premarket_gappers(min_gap, price_lo, price_hi, int(min_pm_vol), 0 if include_large else int(max_cap_m))
    except Exception as _e:
        _log_err("run_gapgo_scan:candidates", _e)
        st.error("프리마켓 후보 조회 실패: " + _safe_error_text(_e))
        base = []
    base = [dict(r) for r in base if r.get("pm_gap", 0) <= max_gap]
    _dsn = data_source_notice()
    if _dsn:
        st.caption("안내 · " + _dsn)
    mins_seen = [r["pm_last_min"] for r in base if r.get("pm_last_min") is not None]
    result = {"rows": [], "excluded": [], "delist_excluded": [], "regime": regime, "idx_pm": idx_pm,
              "n_base": len(base), "data_min": (max(mins_seen) if mins_seen else None)}
    if not base:
        return result

    # ①-0 프리마켓 봉 날짜 가드 (2026-12-30 보완, 통합 스캔과 동일 기준)
    base, _stale_pm, _pm_ref, _pm_expected = _filter_pm_stale(base)
    for r in _stale_pm:
        result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24],
                                    "사유": f"프리마켓 봉 stale — 최종 프리마켓 {r.get('pm_date')}(기준 {_pm_ref})"})
    if not base:
        if _pm_expected:
            result["data_stale"] = True
            st.error(f"프리마켓 데이터 stale — 당일({_pm_expected} ET) 봉이 없어 스캔 중단")
        return result

    # ① 평균거래량·플로트 (yfinance info, 1시간 캐시) → 소형/대형 모드 결정 + 싼 제외 필터
    def _info(r):
        info = fetch_ticker_info(r["ticker"]) or {}
        avg = info.get("averageVolume") or info.get("averageDailyVolume3Month") or info.get("averageVolume10days")
        r["sector_yf"] = info.get("sector") or ""
        return r, (float(avg) if avg else None), (float(info["floatShares"]) if info.get("floatShares") else None)

    kept = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for r, avg, fl in ex.map(_info, base):
            r["avg_volume"], r["float_shares"] = avg, fl
            mcap = float(r.get("market_cap") or 0)
            large = bool(include_large and (mcap >= GAPGO_LARGE_MCAP or (fl and fl > max_float)))
            r["mode"] = "large" if large else "small"
            why_ex = gapgo_cheap_exclusion(avg, fl, GAPGO_LARGE_MIN_AVG_VOL if large else min_avg_vol,
                                           float("inf") if large else max_float)
            if why_ex:
                result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24], "사유": why_ex})
            else:
                kept.append(r)

    # ② 상장폐지·청산·피인수 확정·OTC 제외 (기존 함수, 사이드바 설정 따름)
    kept, delist_ex = filter_delisted(kept, limit=60)
    result["delist_excluded"] = delist_ex
    kept = kept[:60]
    if not kept:
        return result

    # ③ 촉매·증자 공시(기존 함수) + 일봉 위치(돌파임박 점수) + 역분할 뉴스
    attach_catalysts(kept, limit=len(kept))
    daily = prebreakout_enrich(tuple(r["ticker"] for r in kept))
    with ThreadPoolExecutor(max_workers=12) as ex:
        splits = list(ex.map(lambda r: _recent_reverse_split(r["ticker"]), kept))

    rows = []
    for r, rs in zip(kept, splits):
        d = daily.get(r["ticker"]) or {}
        m = d.get("metrics") or {}
        hi20 = (m["price"] * (1 + m["to_hi20"] / 100)) if m.get("price") and m.get("to_hi20") is not None else None
        inp = {**r, "daily_score": d.get("score"), "daily_cap_reason": d.get("cap_reason"), "hi20": hi20,
               "offering_news": r.get("catalyst_offering_news"), "reverse_split": rs, "regime": regime.get("label"),
               "iwm_pm": idx_pm.get("IWM"), "qqq_pm": idx_pm.get("QQQ"),
               "min_avg_vol": (GAPGO_LARGE_MIN_AVG_VOL if r["mode"] == "large" else min_avg_vol), "max_float": max_float}
        res = calc_gapgo_score(inp)
        if res["excluded"]:
            result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24], "사유": res["excluded"]})
            continue
        if r["price"] < NASDAQ_MIN_BID:       # 1달러 미만: 나스닥 결핍통지 추정치를 경고에 덧붙인다
            try:
                comp = calc_nasdaq_compliance(fetch_history(r["ticker"]), r["price"])
                if comp.get("applicable"):
                    txt = (f"결핍통지 추정 후 {comp['days_left']}일 남음" if comp.get("phase") == "notice_issued_est"
                           else f"1달러 미만 {comp['streak_days']}일째(30일이면 결핍통지)")
                    res["warn"] = (res["warn"] + " · " if res["warn"] else "") + txt
            except Exception as _e:
                _log_err("run_gapgo_scan:compliance:" + r["ticker"], _e)
        rows.append({**r, "gg_score": res["score"], "gg_grade": res["grade"], "gg_parts": res["parts"],
                     "gg_why": res["why"], "gg_warn": res["warn"], "gg_daily": d.get("score"),
                     "gg_hi20": hi20, "gg_regime": regime.get("label"), "gg_mode": res["mode"],
                     "gg_proj": res["proj_ratio"]})
    rows.sort(key=lambda x: x["gg_score"], reverse=True)
    result["rows"] = rows
    return result


# ── 예측 결과 기록: 당일(시가→고가·종가)과 익일(고가) 결과를 추적 ────────────────────
GAPGO_LOG_PATH = os.environ.get("GAPGO_LOG_PATH", "gapgo_log.csv")
_GAPGO_LOCK = threading.Lock()
GAPGO_LOG_COLUMNS = [
    "run_id", "logged_at_utc", "ticker", "mode", "session", "scan_bucket", "scan_et", "ref_date", "tags",
    "pm_price", "gap_pct", "pm_volume", "proj_ratio", "score", "grade", "why", "warn", "regime",
    "f_catalyst", "f_pm_volume", "f_strength", "f_gap", "f_float", "f_market", "f_daily",
    "f_activity", "f_move", "f_accum", "f_struct", "f_sector",
    "float_shares", "market_cap", "vwap_pos_pct", "off_high_pct",
    "st_watchers", "st_msgs_24h", "st_bull_pct",
    "out_status", "out_open", "out_open_to_high", "out_open_to_close", "out_hit5", "out_hit10", "out_green",
    "out_next_high_vs_close", "out_gap_open", "out_high_vs_prev_close",
]
GAPGO_BUCKETS = ("04:00~07:00", "07:00~08:00", "08:00~09:00", "09:00~09:30")


def _gapgo_bucket(now_et=None):
    """스캔한 시각(미국 동부)이 프리마켓의 어느 시간대인지. 프리마켓이 아니면(주말·정규장·장 마감 후) None."""
    t = now_et if now_et is not None else _et_now()
    if t.weekday() >= 5:
        return None
    m = t.hour * 60 + t.minute
    if m < 240 or m >= 570:
        return None
    return GAPGO_BUCKETS[0 if m < 420 else 1 if m < 480 else 2 if m < 540 else 3]


_GAPGO_OUT_COLS = ["out_status", "out_open", "out_open_to_high", "out_open_to_close", "out_hit5", "out_hit10",
                   "out_green", "out_next_high_vs_close", "out_gap_open", "out_high_vs_prev_close"]


def _read_gapgo_log() -> pd.DataFrame:
    try:
        if os.path.exists(GAPGO_LOG_PATH):
            df = pd.read_csv(GAPGO_LOG_PATH)
            for c in GAPGO_LOG_COLUMNS:
                if c not in df.columns:
                    df[c] = np.nan
            df = df[GAPGO_LOG_COLUMNS].copy()
            df["out_status"] = df["out_status"].astype(object)
            return df
    except Exception as _e:
        _log_err("_read_gapgo_log", _e)
    return pd.DataFrame(columns=GAPGO_LOG_COLUMNS)


def _write_gapgo_log(df: pd.DataFrame) -> None:
    tmp = GAPGO_LOG_PATH + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, GAPGO_LOG_PATH)


def log_gapgo_results(rows: list, top_n: int = 30, now_et=None) -> int:
    """점수 상위 top_n 후보를 기록. 프리마켓 시간(평일 04:00~09:30 ET)에 스캔했을 때만 기록한다.
    같은 날 같은 종목도 스캔 시간대(04~07/07~08/08~09/09~09:30)가 다르면 따로 기록해, 나중에 시간대별 적중률을 비교한다.
    (등급별 요약은 같은 날 같은 종목의 '마지막 스캔'만 센다.) now_et는 테스트용으로 시각을 지정할 때만 쓴다."""
    try:
        t = now_et if now_et is not None else _et_now()
        bucket = _gapgo_bucket(t)
        if bucket is None:
            return 0
        now = t.tz_convert("UTC")
        today_key = now.strftime("%Y-%m-%d")
        with _GAPGO_LOCK:
            cur = _read_gapgo_log()
            done_keys = set(zip(cur["logged_at_utc"].astype(str).str[:10], cur["ticker"], cur["scan_bucket"].astype(str)))
            new = []
            for r in rows[:top_n]:
                if (today_key, r["ticker"], bucket) in done_keys:
                    continue
                p = r.get("gg_parts") or {}
                proj = r.get("gg_proj")
                new.append({
                    "run_id": now.strftime("%Y%m%d%H%M%S"), "logged_at_utc": now.isoformat(), "ticker": r["ticker"],
                    "mode": r.get("gg_mode"), "session": "pre", "scan_bucket": bucket, "scan_et": t.strftime("%H:%M"),
                    "pm_price": r.get("price"), "gap_pct": round(float(r.get("pm_gap") or 0), 2),
                    "pm_volume": r.get("pm_volume"), "proj_ratio": (round(float(proj), 3) if proj is not None else None),
                    "score": r.get("gg_score"), "grade": r.get("gg_grade"),
                    "why": r.get("gg_why"), "warn": r.get("gg_warn"), "regime": r.get("gg_regime"),
                    "f_catalyst": p.get("catalyst"), "f_pm_volume": p.get("pm_volume"), "f_strength": p.get("strength"),
                    "f_gap": p.get("gap"), "f_float": p.get("float"), "f_market": p.get("market"),
                    "f_daily": p.get("daily"), "out_status": "",
                })
            if new:
                _write_gapgo_log(pd.concat([cur, pd.DataFrame(new)], ignore_index=True)[GAPGO_LOG_COLUMNS])
            return len(new)
    except Exception as _e:
        _log_err("log_gapgo_results", _e)
        return 0


def update_gapgo_outcomes(max_rows: int = 80) -> tuple:
    """기록한 후보의 결과를 일봉으로 채운다. 반환: (갱신 건수, 대기 건수)
    · 평가일(D): 프리마켓 스캔(또는 세션 정보가 없는 예전 기록)은 스캔한 그날, 정규장·마감 후 스캔은 기준 거래일(ref_date)의 '다음 거래일'
    · 시가→고가(%)·시가→종가(%)·양봉 여부, 시가→고가 +5%/+10% 적중
    · 갭(전일 종가→시가 %)과 전일 종가 대비 고가(%) — 정규장·마감 후 스캔은 이 갭을 못 먹고 들어가므로 같이 본다
    · 평가일 다음 거래일 일봉이 생기면 '평가일 종가 대비 다음날 고가(%)'
    평가일이 아직 끝나지 않았으면(미국 동부 16:05 이전) 대기."""
    with _GAPGO_LOCK:
        df = _read_gapgo_log()
    if df.empty:
        return 0, 0
    need = df[(df["out_status"].isna()) | (df["out_status"] == "") |
              ((df["out_status"] == "done") & (pd.to_numeric(df["out_next_high_vs_close"], errors="coerce").isna()))]
    now_et = _et_now()
    updated = waiting = 0
    for i, row in need.head(max_rows).iterrows():
        try:
            logged = pd.to_datetime(row["logged_at_utc"], utc=True).tz_convert("America/New_York")
            sess = str(row.get("session") or "")
            ref = row.get("ref_date")
            if sess in ("regular", "after"):
                base_day = pd.Timestamp(ref) if (isinstance(ref, str) and ref) else pd.Timestamp(logged.date())
                d0 = (base_day + pd.Timedelta(days=1)).date()
            else:
                d0 = logged.date() if (logged.hour * 60 + logged.minute) < 16 * 60 else (logged + pd.Timedelta(days=1)).date()
            raw = yf.Ticker(str(row["ticker"])).history(period="1mo")
            if raw is None or raw.empty:
                continue
            idx = pd.to_datetime(raw.index)
            dates = np.array(idx.tz_localize(None).date if idx.tz is None else idx.tz_convert("America/New_York").date)
            day_rows = raw[dates >= d0]
            if day_rows.empty:
                waiting += 1
                continue
            bar_date = np.array(dates[dates >= d0])[0]
            if bar_date == now_et.date() and (now_et.hour * 60 + now_et.minute) < 16 * 60 + 5:
                waiting += 1
                continue
            b = day_rows.iloc[0]
            o, h, l, c = float(b["Open"]), float(b["High"]), float(b["Low"]), float(b["Close"])
            if o <= 0:
                continue
            if df.at[i, "out_status"] != "done":
                oh, oc = (h / o - 1) * 100, (c / o - 1) * 100
                df.at[i, "out_status"], df.at[i, "out_open"] = "done", round(o, 4)
                df.at[i, "out_open_to_high"], df.at[i, "out_open_to_close"] = round(oh, 2), round(oc, 2)
                df.at[i, "out_hit5"], df.at[i, "out_hit10"] = float(oh >= 5), float(oh >= 10)
                df.at[i, "out_green"] = float(c > o)
                before = raw[dates < d0]
                if not before.empty and float(before["Close"].iloc[-1]) > 0:
                    pc = float(before["Close"].iloc[-1])
                    df.at[i, "out_gap_open"] = round((o / pc - 1) * 100, 2)
                    df.at[i, "out_high_vs_prev_close"] = round((h / pc - 1) * 100, 2)
                updated += 1
            if len(day_rows) >= 2:
                nb = day_rows.iloc[1]
                df.at[i, "out_next_high_vs_close"] = round((float(nb["High"]) / c - 1) * 100, 2)
        except Exception as _e:
            _log_err("update_gapgo_outcomes", _e)
    with _GAPGO_LOCK:
        cur = _read_gapgo_log()
        key = ["run_id", "ticker"]
        upd = df[df["out_status"] == "done"].drop_duplicates(key).set_index(key)
        cur = cur.drop_duplicates(key, keep="last").set_index(key)
        cur.update(upd[_GAPGO_OUT_COLS])
        _write_gapgo_log(cur.reset_index()[GAPGO_LOG_COLUMNS])
    return updated, waiting


def _summarize_gapgo(df: pd.DataFrame, by: str = "grade", dedupe: bool = True) -> pd.DataFrame:
    """결과가 확정된 기록을 by 열(grade/scan_bucket/mode/session)별로 요약. dedupe=True면 같은 날 같은 종목·같은 세션은 마지막 스캔만 센다."""
    d = df[df["out_status"] == "done"].copy()
    if d.empty or by not in d.columns:
        return pd.DataFrame()
    if dedupe:
        d["_day"] = d["logged_at_utc"].astype(str).str[:10]
        d["_sess"] = d["session"].astype(str) if "session" in d.columns else ""
        d = d.sort_values("logged_at_utc").drop_duplicates(["_day", "ticker", "_sess"], keep="last")
    d = d[d[by].notna() & (d[by].astype(str) != "")]
    if d.empty:
        return pd.DataFrame()
    num = ["out_open_to_high", "out_open_to_close", "out_hit5", "out_hit10", "out_green", "out_next_high_vs_close",
           "out_gap_open", "out_high_vs_prev_close"]
    for c in num:
        d[c] = pd.to_numeric(d[c], errors="coerce")

    def _agg(g):
        return pd.Series({"건수": len(g), "시가→고가 +5% 적중(%)": g["out_hit5"].mean() * 100,
                          "시가→고가 +10% 적중(%)": g["out_hit10"].mean() * 100,
                          "평균 시가→고가(%)": g["out_open_to_high"].mean(),
                          "평균 시가→종가(%)": g["out_open_to_close"].mean(),
                          "종가 양봉 비율(%)": g["out_green"].mean() * 100,
                          "평균 갭(전일종가→시가 %)": g["out_gap_open"].mean(),
                          "평균 고가(전일종가 대비 %)": g["out_high_vs_prev_close"].mean(),
                          "평균 다음날고가(종가대비 %)": g["out_next_high_vs_close"].mean()})
    out = d.groupby(by).apply(_agg)
    out.loc["전체(기준선)"] = _agg(d)
    order_list = {"grade": GAPGO_GRADE_ORDER, "scan_bucket": list(GAPGO_BUCKETS), "mode": ["small", "large"],
                  "session": ["pre", "regular", "after"]}.get(by, [])
    rank = lambda i: 100 if i == "전체(기준선)" else (order_list.index(i) if i in order_list else 50)
    return out.sort_index(key=lambda ix: [rank(i) for i in ix]).round(1)


# ── 돌파임박 점수 교정 로그 (prebreak_log.csv) ─────────────────────────────
# 갭앤고 로그와 같은 패턴: 통합 스캔 때 후보의 단계·점수·요소를 기록하고, 5거래일 뒤 결과를 채워
# 단계별 5일 내 +10% 적중률을 집계한다. 임계값 45/60/75의 실측 보정 근거로 쓴다.
# Streamlit Cloud는 재시작 시 로컬 파일이 날아갈 수 있으니 정기적으로 CSV를 내려받아 백업한다.
# (구글 시트/DB 연동은 범위 밖 — 이 로그는 갭앤고 로그와 같은 로컬 CSV 방식이다.)
PREBREAK_LOG_PATH = os.environ.get("PREBREAK_LOG_PATH", "prebreak_log.csv")
_PREBREAK_LOCK = threading.Lock()
PREBREAK_LOG_COLUMNS = [
    "run_id", "logged_at_utc", "ticker", "score", "raw_score", "stage", "cap_reason",
    "f_contraction", "f_accumulation", "f_ma20", "f_notext",
    "price", "today_pct", "r5", "bb_rank", "vr5", "ud", "obv_chg", "ma20_dist", "to_hi20", "rsi", "adv",
    "ref_date", "session",
    "out_status", "out_hit5", "out_hit10", "out_high5", "out_close5",
]


def _read_prebreak_log() -> pd.DataFrame:
    try:
        if os.path.exists(PREBREAK_LOG_PATH):
            df = pd.read_csv(PREBREAK_LOG_PATH)
            for c in PREBREAK_LOG_COLUMNS:
                if c not in df.columns:
                    df[c] = np.nan
            df = df[PREBREAK_LOG_COLUMNS].copy()
            df["out_status"] = df["out_status"].astype(object)
            return df
    except Exception as _e:
        _log_err("_read_prebreak_log", _e)
    return pd.DataFrame(columns=PREBREAK_LOG_COLUMNS)


def _write_prebreak_log(df: pd.DataFrame) -> None:
    tmp = PREBREAK_LOG_PATH + ".tmp"
    df.to_csv(tmp, index=False, encoding="utf-8")
    os.replace(tmp, PREBREAK_LOG_PATH)


def log_prebreakout_results(rows: list, session: str, top_n: int = 60, now_et=None) -> int:
    """돌파임박 점수 후보를 기록. rows 항목: {ticker, score, raw_score, stage, cap_reason,
    factors{contraction, accumulation, ma20, notext}, metrics{...}, ref_date(기준 일봉 날짜)}.
    같은 날·같은 종목은 중복 기록하지 않는다 (일봉 기준 점수는 하루에 한 번이면 충분하다)."""
    try:
        t = now_et if now_et is not None else _et_now()
        now = t.tz_convert("UTC")
        today_key = now.strftime("%Y-%m-%d")
        with _PREBREAK_LOCK:
            cur = _read_prebreak_log()
            done_keys = set(zip(cur["logged_at_utc"].astype(str).str[:10], cur["ticker"]))
            new = []
            for r in rows[:top_n]:
                if r.get("score") is None:
                    continue
                if (today_key, r["ticker"]) in done_keys:
                    continue
                f = r.get("factors") or {}
                m = r.get("metrics") or {}
                new.append({
                    "run_id": now.strftime("%Y%m%d%H%M%S"), "logged_at_utc": now.isoformat(), "ticker": r["ticker"],
                    "score": r.get("score"), "raw_score": r.get("raw_score"), "stage": r.get("stage"),
                    "cap_reason": r.get("cap_reason") or "",
                    "f_contraction": f.get("contraction"), "f_accumulation": f.get("accumulation"),
                    "f_ma20": f.get("ma20"), "f_notext": f.get("notext"),
                    "price": m.get("price"), "today_pct": m.get("today_pct"), "r5": m.get("r5"),
                    "bb_rank": m.get("bb_rank"), "vr5": m.get("vr5"), "ud": m.get("ud"), "obv_chg": m.get("obv_chg"),
                    "ma20_dist": m.get("ma20_dist"), "to_hi20": m.get("to_hi20"), "rsi": m.get("rsi"), "adv": m.get("adv"),
                    "ref_date": r.get("ref_date") or today_key, "session": session, "out_status": "",
                })
            if new:
                _write_prebreak_log(pd.concat([cur, pd.DataFrame(new)], ignore_index=True)[PREBREAK_LOG_COLUMNS])
            return len(new)
    except Exception as _e:
        _log_err("log_prebreakout_results", _e)
        return 0


def update_prebreakout_outcomes(max_rows: int = 80) -> tuple:
    """기록한 돌파임박 후보의 5거래일 결과를 일봉으로 채운다. 반환: (갱신 건수, 대기 건수)
    · 기준일(ref_date): 점수 계산에 쓴 마지막 일봉 날짜. 그다음 5거래일의 고가·종가를 본다.
    · out_high5: 기준가 대비 5거래일 내 최고가 등락(%). out_close5: 5거래일 후 종가 등락(%).
    · out_hit5/out_hit10: 5거래일 내 고가 +5%/+10% 달성 여부(1/0).
    · 5거래일이 아직 지나지 않았으면 대기한다. 10일이 지나도 5거래일치가 안 모이면(상장폐지 등) no_data로 닫는다."""
    with _PREBREAK_LOCK:
        df = _read_prebreak_log()
    if df.empty:
        return 0, 0
    need = df[(df["out_status"].isna()) | (df["out_status"] == "")]
    updated = waiting = 0
    for i, row in need.head(max_rows).iterrows():
        try:
            ref = pd.Timestamp(row.get("ref_date")) if row.get("ref_date") else None
            price = float(row.get("price") or 0)
            if ref is None or not price:
                continue
            hist = fetch_history(str(row["ticker"]))
            if hist.empty:
                continue
            hist = hist.dropna()
            fut = hist[pd.to_datetime(hist.index).date > ref.date()]
            if len(fut) < 5:
                last_d = pd.to_datetime(hist.index[-1]).date()
                if (last_d - ref.date()).days > 10:
                    df.loc[i, "out_status"] = "no_data"
                    updated += 1
                else:
                    waiting += 1
                continue
            fut5 = fut.head(5)
            hi5 = float(fut5["High"].max())
            cl5 = float(fut5["Close"].iloc[-1])
            df.loc[i, "out_high5"] = round((hi5 / price - 1) * 100, 2)
            df.loc[i, "out_close5"] = round((cl5 / price - 1) * 100, 2)
            df.loc[i, "out_hit5"] = 1 if hi5 >= price * 1.05 else 0
            df.loc[i, "out_hit10"] = 1 if hi5 >= price * 1.10 else 0
            df.loc[i, "out_status"] = "done"
            updated += 1
        except Exception as _e:
            _log_err("update_prebreakout_outcomes", _e)
    if updated:
        with _PREBREAK_LOCK:
            _write_prebreak_log(df[PREBREAK_LOG_COLUMNS])
    return updated, waiting


def summarize_prebreakout(df: pd.DataFrame) -> pd.DataFrame:
    """결과가 확정된 기록을 단계(stage)별로 요약: 건수, 5일 내 +5%/+10% 적중률, 평균 5일 고가·종가 등락."""
    d = df[df["out_status"] == "done"].copy()
    if d.empty:
        return pd.DataFrame()
    for c in ("out_hit5", "out_hit10", "out_high5", "out_close5"):
        d[c] = pd.to_numeric(d[c], errors="coerce")

    def _agg(g):
        return pd.Series({"건수": len(g), "5일 내 +5% 적중(%)": g["out_hit5"].mean() * 100,
                          "5일 내 +10% 적중(%)": g["out_hit10"].mean() * 100,
                          "평균 5일 내 고가(%)": g["out_high5"].mean(),
                          "평균 5일 후 종가(%)": g["out_close5"].mean()})
    out = d.groupby("stage").apply(_agg)
    out.loc["전체(기준선)"] = _agg(d)
    order = ["임박", "준비", "관찰", "해당없음"]
    rank = lambda i: 100 if i == "전체(기준선)" else (order.index(i) if i in order else 50)
    return out.sort_index(key=lambda ix: [rank(i) for i in ix]).round(1)


def render_gapgo_log_panel():
    with st.expander("예측 검증 (점수 기록 · 당일/익일 결과 추적)", expanded=False):
        df = _read_gapgo_log()
        done = int((df["out_status"] == "done").sum()) if not df.empty else 0
        st.caption(f"기록 {len(df)}건 · 결과 확정 {done}건. 각 시간대(프리마켓·정규장·마감 후) 시간에 스캔하면 상위 후보가 자동 기록됩니다. "
                   "프리마켓 스캔은 그날, 정규장·마감 후 스캔은 다음 거래일의 시가→고가·종가·갭이 장 마감 후 '결과 업데이트'로 채워집니다. "
                   "해당 시간대가 아닌 시각의 스캔(예: 주말에 프리마켓 선택)은 기록하지 않습니다.")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("결과 업데이트", key="update_gapgo", use_container_width=True):
                with st.spinner("당일/익일 결과 계산 중..."):
                    u, w = update_gapgo_outcomes()
                st.success(f"{u}건 갱신 · 장 미종료/데이터 대기 {w}건")
                df = _read_gapgo_log()
        with c2:
            if not df.empty:
                st.download_button("기록 CSV 다운로드", df.to_csv(index=False).encode("utf-8-sig"),
                                   file_name="gapgo_log.csv", mime="text/csv", use_container_width=True)
        up = st.file_uploader("이전 기록 CSV 병합", type=["csv"], key="gapgo_upload")
        if up is not None and st.button("업로드한 기록 병합", key="merge_gapgo"):
            try:
                add = pd.read_csv(up)
                for c in GAPGO_LOG_COLUMNS:
                    if c not in add.columns:
                        add[c] = np.nan
                with _GAPGO_LOCK:
                    merged = pd.concat([_read_gapgo_log(), add[GAPGO_LOG_COLUMNS]], ignore_index=True)
                    _write_gapgo_log(merged.drop_duplicates(subset=["run_id", "ticker"], keep="last"))
                st.success("병합 완료")
                df = _read_gapgo_log()
            except Exception as _e:
                st.error(f"병합 실패: {_e}")
        # ── 돌파임박 점수 교정 (prebreak_log.csv) ──
        _pb_df = _read_prebreak_log()
        _pb_done = int((_pb_df["out_status"] == "done").sum()) if not _pb_df.empty else 0
        st.markdown("**돌파임박 점수 교정** (단계별 5일 내 +10% 적중률)")
        st.caption(f"기록 {len(_pb_df)}건 · 결과 확정 {_pb_done}건. 통합 스캐너 실행 시 후보의 돌파임박 점수가 자동 기록되고, "
                   "5거래일 뒤 '돌파임박 결과 업데이트'를 누르면 5일 내 고가 +5%/+10% 달성 여부가 채워집니다. "
                   "임박·준비·관찰 단계의 적중률이 '전체(기준선)'보다 뚜렷하게 높아야 점수가 의미 있는 것입니다.")
        if st.button("돌파임박 결과 업데이트", key="update_prebreak", use_container_width=True):
            with st.spinner("5거래일 결과 계산 중..."):
                _u2, _w2 = update_prebreakout_outcomes()
            st.success(f"{_u2}건 갱신 · 대기 {_w2}건")
            _pb_df = _read_prebreak_log()
            _pb_done = int((_pb_df["out_status"] == "done").sum()) if not _pb_df.empty else 0
        _pb_summ = summarize_prebreakout(_pb_df) if _pb_done else pd.DataFrame()
        if not _pb_summ.empty:
            st.dataframe(_pb_summ, use_container_width=True)
        if not _pb_df.empty:
            st.download_button("돌파임박 기록 CSV 다운로드", _pb_df.to_csv(index=False).encode("utf-8-sig"),
                               file_name="prebreak_log.csv", mime="text/csv", use_container_width=True)
        summ = _summarize_gapgo(df) if done else pd.DataFrame()
        if summ.empty:
            st.info("아직 결과가 확정된 기록이 없습니다. 프리마켓에 스캔한 날 미국 장이 끝난 뒤 '결과 업데이트'를 눌러 주세요.")
            return
        st.markdown("**등급별** (같은 날 같은 종목은 마지막 스캔 기준)")
        st.dataframe(summ, use_container_width=True)
        by_sess = _summarize_gapgo(df, "session")
        if not by_sess.empty and len(by_sess) > 2:
            st.markdown("**시간대(세션)별**")
            st.dataframe(by_sess.rename(index={"pre": "프리마켓", "regular": "정규장", "after": "마감 후"}), use_container_width=True)
        by_bucket = _summarize_gapgo(df, "scan_bucket", dedupe=False)
        if not by_bucket.empty:
            st.markdown("**스캔 시간대별** (ET 기준, 시간 보정이 맞는지 확인용)")
            st.dataframe(by_bucket, use_container_width=True)
        by_mode = _summarize_gapgo(df, "mode")
        if not by_mode.empty and len(by_mode) > 2:
            st.markdown("**소형 vs 대형·중형 모드별**")
            st.dataframe(by_mode, use_container_width=True)
        st.caption("A·B 등급의 적중률이 '전체(기준선)'보다 뚜렷하게 높아야 점수가 의미 있는 것입니다. "
                   "시간대별로 적중률이 크게 다르면 시간 보정 곡선(GAPGO_PM_CURVE)이나 07:00 ET 이전 상한을 조정하세요. "
                   "표본이 30건 미만이면 우연일 수 있으니 참고만 하세요.")


# ════════════════════════════════════════════════════════════════
# 통합 스캐너 v1.0 — 급등주 검색기 + 거래량 급증 + 급등 전 매집을 '종목별 점수 하나'로 합친 스캐너
#
# 후보 풀(합집합·중복 제거, 어디서 잡혔는지 태그):
#   프리마켓: 프리마켓 갭 종목                          갭
#   정규장  : 정규장 급등 종목(등락률 상위)              급등
#   마감 후 : 당일 급등 종목 + 거래량 급증 상위 종목     급등 · 거래량급증  (내일 후보)
#   모든 시간대 공통 태그: 거래량급증(3일/3개월 평균 ≥3배) · 수축(일봉 돌파임박 점수 ≥50) · 촉매
#
# 점수 100 = 촉매 + 거래 활동 + 강도 + 움직임 크기 + 매집 흔적 + 수급 구조 (시간대별 가중치가 다름)
#   · 거래 활동: 프리마켓·정규장은 '시간 보정'한 예상 마감 거래량 ÷ 평균 (이른 시각의 적은 거래량을 불리하게 보지 않음)
#   · 강도    : 프리마켓·정규장은 VWAP 위 위치 + 고점 유지 + 최근 30분 거래 가속, 마감 후는 종가 위치(고가 근처 마감) + VWAP + 시간외 등락
#   · 매집 흔적: 거래량 급증 배율(3일/3개월)과 일봉 수축·돌파임박 점수 — 마감 후(내일 준비)에서 비중이 가장 큼
#   · 수급 구조: 소형=플로트·회전율, 대형·중형(시총 20억$↑ 또는 플로트 상한 초과)=시장(QQQ) 동조
# 제외·등급 상한·시장 보정은 v0.4와 같은 규칙(증자·인수확정·상장폐지 제외, 역분할·1달러 미만·고점 꺾임 등은 최대 B — 역분할은 2026-12-06 백테스트 개정으로 제외 → 등급 상한 B).
# 가중치·곡선·임계값은 모두 초안입니다. 하단 '예측 검증'(세션·시간대·등급별 적중률)로 보정하세요.
# ════════════════════════════════════════════════════════════════
UNI_SESSION_LABEL = {"pre": "프리마켓", "regular": "정규장", "after": "마감 후(내일 준비)"}
# 스코어링 버전(2026-12-30 보완): 가중치·필터 개정이 있을 때마다 개정일(YYYYMMDD)로 올린다.
# scan_outcomes.csv의 scoring_version 컬럼과 러너 출력에 실려 개정 전후 성과 분리 집계에 쓴다.
# 현재값은 2026-12-24 승인 개정(정규장·소형 가중치 + 고점 꺾임 감점 등). 개정 전 행은 빈칸으로 둔다.
SCORING_VERSION = "20261224"
# 섹터 모멘텀 5점: move 비중을 10→5로 줄이고(프리마켓·정규장), 마감 후 세션은 move가 이미 5라 accum 30→25로 조정해 총합 100 유지.
# 2026-12-24 승인 개정(정규장·소형): 촉매 25→30, 활동 20→15, 수급 15→10, 섹터 5→10 (합계 100 유지).
#   → 촉매는 로그상 유일한 일관 +신호(평균 +11.7%·83% 상승), 활동은 1~3배가 최적(5배↑ 과열), 섹터는 0~2% 선형 보간으로 전환.
#   다른 프리셋(프리마켓·마감 후·대형)은 이번 개정 대상이 아니므로 유지(각 합계 100). 프리마켓은 calc_unified_score에서 유효 항목 재정규화.
UNI_WEIGHTS = {
    "pre": {"small": {"catalyst": 25, "activity": 25, "strength": 15, "move": 5, "accum": 15, "struct": 10, "sector": 5},
            "large": {"catalyst": 25, "activity": 20, "strength": 15, "move": 5, "accum": 15, "struct": 15, "sector": 5}},
    "regular": {"small": {"catalyst": 30, "activity": 15, "strength": 20, "move": 5, "accum": 10, "struct": 10, "sector": 10},  # 2026-12-24 개정(위 주석): 촉매 25→30, 활동 20→15, 수급 15→10, 섹터 5→10 (2026-12-06: 촉매 20→25, 활동 25→20)
                "large": {"catalyst": 20, "activity": 20, "strength": 20, "move": 5, "accum": 10, "struct": 20, "sector": 5}},
    "after": {"small": {"catalyst": 25, "activity": 15, "strength": 10, "move": 5, "accum": 25, "struct": 15, "sector": 5},
              "large": {"catalyst": 25, "activity": 10, "strength": 10, "move": 5, "accum": 25, "struct": 20, "sector": 5}},
}
# 정규장 시작(09:30 ET=570분)부터 해당 시각(ET 하루 중 분)까지 거래량이 하루 전체의 몇 %쯤 쌓이는지 '가정' 곡선(U자형)
UNI_REG_CURVE = ((570, 0.00), (600, 0.13), (630, 0.22), (690, 0.35), (750, 0.46), (810, 0.57),
                 (870, 0.70), (900, 0.78), (930, 0.88), (960, 1.00))
UNI_MIN_VSURGE_TAG = 3.0     # 이 배율 이상이면 거래량급증 태그
UNI_VSURGE_FULL = 3.0        # 이 배율에서 매집 점수 만점 (2026-12-05 승인 개정: 5배→3배. 근거 59행 로그: 거래량 급증 1~3배 구간 평균 +22.8%로 최적, 5배 이상은 평균 -0.1%. uni_accum_factor에서만 쓰임)
UNI_FALLING_VOL_FACTOR = 0.5  # 스캔 시점 등락<0이면 거래량 요소(activity·accum)에 곱하는 비율
# 근거(26행 로그): 점수 45점 이상·등락<0 종목 4/4 하락, 평균 -29.0%
# (KIDZ -13.2%, TGHL -30.4%, DCX -65.3%, VESI -7.1%). 하락 중 거래량 급증은
# 매집이 아니라 매도 물량일 가능성이 높아 거래량 점수를 절반으로 깎는다.
# 유일한 상승 예외 POM(+30.3%)은 이미 38.5점으로 45점 컷 아래라 영향 없음.
UNI_OPEN_PULLBACK_PCT = -25.0    # 개장 초반 고점(프리마켓 포함) 대비 꺾임이 이 % 이하이면 감점
UNI_OPEN_PULLBACK_PENALTY = 15.0 # 감점 폭(점)
UNI_OPEN_PULLBACK_LAST_MIN = 600 # 개장 후 30분(09:30~10:00 ET)까지만 적용
# 근거(2026-12-17 아침 검토, 유효 341행): 개장 스캔 행 중 고점 대비 꺾임 ≤-25% 구간
# n=20 평균 -18.39%, 중앙값 -16.98%, 상승 25%로 최악 구간. 12/16 NXL은 프리마켓 고점
# 대비 -28% 꺾인 상태로 65.9점 최종픽이 돼 -50.5%로 마감했다. 장중 전체(00:30·01:30 포함)
# 로는 같은 구간 효과가 사라져(+0.04%, n=51) 개장 초반에만 적용한다.
# 2026-12-17 사용자 승인 파일럿: 아침 검토에서 감점 적용 행의 반사실 성과를 추적하고,
# 2주간 감점 행이 감점 없는 최종픽보다 우세하면 원복을 제안한다.
# 존폐 기준(2026-12-30 고정, 판정은 2026-12-31 아침 검토): 누적 16행 평균 +3.84%이나
# DOGZ·BNKK 제외 시 -5.76%이고 최종픽을 바꾼 날이 아직 없다. 판정에서 근거가 약하면
# "최종픽 변경 사례가 나올 때까지 유지"로 존폐 기준을 명시하고, 그 기준 충족 전에는
# 임의로 제거·변경하지 않는다. 판정 결과는 아침 검토 기록(review_*.md)에 남긴다.
# 고점 대비 꺾임 등급 상한 B + 점수 감점 (2026-12-24 승인 개정: 등급·점수 괴리 해소)
# 기존 규칙(프리마켓·정규장에서 세션 고점 대비 -10% 이하 → 등급 상한 B)은 그대로 두고,
# 같은 조건이 걸리면 점수에서도 -10%에 -5점, 깊어질수록 선형으로 -25% 이하에서 -8점 cap을 뺀다.
UNI_HIGH_PULLBACK_PCT = -10.0
UNI_HIGH_PULLBACK_PENALTY_MIN = 5.0
UNI_HIGH_PULLBACK_PENALTY_MAX = 8.0
UNI_HIGH_PULLBACK_CAP_PCT = -25.0
# 소형 플로트 미확인 시 수급(플로트) 점수 보수값 — 중립 0.5를 주면 플로트 초과 제외를 피해가는 역전이 생겨,
# 확인된 소형 플로트의 최저값(상한 20M·회전 0 → 0.42)보다 낮은 0.25로 깎고 경고를 남긴다.
UNI_FLOAT_UNKNOWN_FACTOR = 0.25


def detect_session(now_et=None) -> str:
    """미국 동부 시각으로 지금이 pre(프리마켓 04:00~09:30) / regular(09:30~16:00) / after(그 외: 마감 후·휴장·새벽·주말)인지."""
    t = now_et if now_et is not None else _et_now()
    if t.weekday() >= 5:
        return "after"
    m = t.hour * 60 + t.minute
    if 240 <= m < 570:
        return "pre"
    if 570 <= m < 960:
        return "regular"
    return "after"


def _uni_interp(points, m: float) -> float:
    if m >= points[-1][0]:
        return 1.0
    if m <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= m <= x1:
            return y0 + (y1 - y0) * (m - x0) / (x1 - x0)
    return 1.0


def uni_expected_fraction(session: str, minute) -> float:
    """해당 시각까지 거래량이 '그 세션 전체'의 몇 %쯤 쌓이는 게 보통인지(0~1, 가정 곡선). 마감 후는 1.0."""
    if minute is None:
        return 1.0
    if session == "pre":
        return gapgo_expected_fraction(minute)
    if session == "regular":
        return _uni_interp(UNI_REG_CURVE, float(minute))
    return 1.0


def uni_project_volume(session: str, volume: float, minute) -> float:
    """지금까지 거래량을 세션 마감 시점 예상 거래량으로 환산 (이른 시각 과대 환산 방지: 프리마켓 하한 0.15, 정규장 0.10)."""
    if session not in ("pre", "regular"):
        return float(volume)
    return float(volume) / max(uni_expected_fraction(session, minute), 0.15 if session == "pre" else 0.10)


def uni_activity_factor(session: str, projected: float, avg_volume, large: bool = False) -> float:
    """거래 활동(0~1). 프리마켓: 예상 프리마켓 거래량÷평균(5%→0, 50%→1). 정규장·마감 후: 예상 하루 거래량÷평균(1배→0, 5배→1, 대형 3배)."""
    if session == "pre":
        return gapgo_pmvol_factor(projected, avg_volume, large)
    if not avg_volume or float(avg_volume) <= 0:
        return 0.3
    hi = 3.0 if large else 5.0
    return _gg_clamp((float(projected) / float(avg_volume) - 1.0) / (hi - 1.0))


def uni_move_factor(session: str, pct: float, large: bool = False) -> float:
    """움직임 크기(0~1). 프리마켓은 갭(소형 5~15%·대형 3~10% 만점), 정규장·마감 후는 당일 등락률(소형 5~20%·대형 3~10% 만점, 50%/20% 넘으면 0.3)."""
    if session == "pre":
        return gapgo_gap_factor(pct, large)
    g = float(pct)
    if g <= 0:
        return 0.0
    lo, hi, top = (3.0, 10.0, 20.0) if large else (5.0, 20.0, 50.0)
    if g < lo:
        return g / lo
    if g <= hi:
        return 1.0
    if g <= top:
        return 1.0 - (g - hi) / (top - hi) * 0.5
    return 0.3


def uni_strength_factor(session: str, s: dict) -> float:
    """강도(0~1). 프리마켓·정규장: VWAP 위 위치·고점 유지·최근 30분 거래 가속(gapgo_strength_factor).
    마감 후: 0.5×종가 위치(고가 근처 마감일수록 높음) + 0.3×종가의 VWAP 위 위치 + 0.2×시간외 등락(-2%→0, +3%→1)."""
    if session in ("pre", "regular"):
        return gapgo_strength_factor(s.get("price"), s.get("vwap"), s.get("high"), s.get("vol30"), s.get("volume"), s.get("elapsed"))
    cp = s.get("close_pos")
    cp = 0.5 if cp is None else _gg_clamp(cp)
    px, vw = s.get("price"), s.get("vwap")
    vwap_part = _gg_clamp(((float(px) / float(vw) - 1) * 100 + 3.0) / 5.0) if (px and vw) else 0.5
    ah = s.get("ah_pct")
    ah_part = 0.5 if ah is None else _gg_clamp((float(ah) + 2.0) / 5.0)
    return 0.5 * cp + 0.3 * vwap_part + 0.2 * ah_part


def uni_accum_factor(vol_surge_ratio, daily_factor: float) -> float:
    """매집 흔적(0~1) = 0.5×거래량 급증 배율(1배→0, 3배→1) + 0.5×일봉 위치(수축·돌파임박). 배율을 모르면 일봉 위치만."""
    if vol_surge_ratio is None:
        return float(daily_factor)
    vs = _gg_clamp((float(vol_surge_ratio) - 1.0) / (UNI_VSURGE_FULL - 1.0))
    return 0.5 * vs + 0.5 * float(daily_factor)


def uni_tags(session: str, move, vol_surge_ratio, daily_score, catalyst_score, last_pct=None) -> list:
    """어떤 신호에서 잡혔는지 보여주는 태그."""
    tags = []
    if session == "pre" and move is not None and move >= 3:
        tags.append("갭")
    if session in ("regular", "after") and move is not None and move >= 5:
        tags.append("급등")
    if session == "pre" and last_pct is not None and last_pct >= 10:
        tags.append("전일급등")
    if vol_surge_ratio is not None and vol_surge_ratio >= UNI_MIN_VSURGE_TAG:
        tags.append("거래량급증")
    if daily_score is not None and daily_score >= 50:
        tags.append("수축")
    if catalyst_score and catalyst_score > 0:
        tags.append("촉매")
    return tags


def calc_unified_score(r: dict) -> dict:
    """통합 점수. 입력 r 키(없으면 None 취급):
      session('pre'/'regular'/'after'), mode('small'/'large'), move_pct, volume(세션 누적 거래량), price, high, vwap, last_min,
      vol_30, active60, close_pos, ah_pct, avg_volume, float_shares, vol_surge_ratio, catalyst_score, catalyst_hours,
      offering_days, offering_news, reverse_split, daily_score, daily_cap_reason, hi20, regime, iwm_chg, mkt_chg(QQQ 등락),
      sector_rel(섹터 당일 등락 − 시장 등락), sector_name, min_avg_vol, max_float
    반환: {excluded, score, grade, session, mode, proj_ratio, parts{항목:0~1}, why, warn}"""
    sess = r.get("session") or "pre"
    large = (r.get("mode") == "large")
    move = float(r.get("move_pct") or 0)
    vol = float(r.get("volume") or 0)
    px = float(r.get("price") or 0)
    avg_vol, fl = r.get("avg_volume"), r.get("float_shares")
    off_days = r.get("offering_days")
    last_min = r.get("last_min")
    why, warn = [], []

    # ── 제외 필터 (v0.4와 동일) ────────────────────────────
    min_avg = r.get("min_avg_vol", GAPGO_LARGE_MIN_AVG_VOL if large else GAPGO_MIN_AVG_VOL)
    max_fl = float("inf") if large else r.get("max_float", GAPGO_MAX_FLOAT)
    ex = gapgo_cheap_exclusion(avg_vol, fl, min_avg, max_fl)
    if not ex and r.get("offering_news"):
        ex = "증자·오퍼링 뉴스(72시간 이내)"
    if not ex and off_days is not None and off_days <= GAPGO_OFFER_EXCLUDE_DAYS:
        ex = f"증자 관련 공시 {off_days}일 전"
    mode_name = "large" if large else "small"
    if ex:
        return {"excluded": ex, "score": 0.0, "grade": "—", "session": sess, "mode": mode_name,
                "proj_ratio": None, "parts": {}, "why": "", "warn": ""}

    # ── 점수 ──────────────────────────────────────────
    # 야후 프리마켓 봉은 거래량이 0으로 내려와 프리마켓 거래량(vol)이 사실상 항상 0이다.
    # 거래량을 0점으로 매기면 전 종목이 활동 점수를 일률로 잃으므로, 프리마켓에서
    # 거래량(또는 평균 거래량)을 모를 때는 예상 거래량을 표시하지 않고 activity 항목을
    # 채점·가중치 분모에서 아예 뺀 뒤 나머지 유효 항목으로 재정규화한다(중립 0.5로 공짜 점수를 주지 않는다).
    _pm_vol_unknown = (sess == "pre" and vol <= 0)
    _activity_unknown = _pm_vol_unknown or (sess == "pre" and not avg_vol)
    proj = None if _pm_vol_unknown else uni_project_volume(sess, vol, last_min)
    proj_ratio = (proj / float(avg_vol)) if (proj is not None and avg_vol) else None
    start_min = 240.0 if sess == "pre" else 570.0
    elapsed = (float(last_min) - start_min) if (last_min is not None and sess in ("pre", "regular")) else None
    cat_s = _gg_clamp(r.get("catalyst_score") or 0.0)
    cat_h = r.get("catalyst_hours")
    stale = cat_s > 0 and cat_h is not None and cat_h > 24
    day2 = (r.get("daily_cap_reason") == "이미 급등")
    daily_f = gapgo_daily_factor(r.get("daily_score"), px, r.get("hi20"), day2)
    _fl_unknown = (not large) and (fl is None or not fl)
    parts = {
        "catalyst": cat_s * (0.7 if stale else 1.0),
        "activity": (0.5 if _activity_unknown else uni_activity_factor(sess, proj, avg_vol, large)),
        "strength": uni_strength_factor(sess, {"price": px, "vwap": r.get("vwap"), "high": r.get("high"),
                                               "vol30": r.get("vol_30"), "volume": vol, "elapsed": elapsed,
                                               "close_pos": r.get("close_pos"), "ah_pct": r.get("ah_pct")}),
        "move": uni_move_factor(sess, move, large),
        "accum": uni_accum_factor(r.get("vol_surge_ratio"), daily_f),
        # 소형 수급(플로트): 플로트를 모르면 중립 0.5 대신 보수값 0.25 — 모른다는 이유로
        # 플로트 초과 제외를 피해가거나 확인된 소형주보다 유리해지지 않게 한다(경고도 남김).
        "struct": (gapgo_market_factor(r.get("mkt_chg")) if large
                   else (UNI_FLOAT_UNKNOWN_FACTOR if _fl_unknown
                         else gapgo_float_factor(fl, proj if proj is not None else 0, 0.25 if sess == "pre" else 1.0))),
        # 섹터 모멘텀(0~1): 시장 대비 0%→0, +2% 이상→1로 0~2% 구간 선형 보간(계단 함수 제거).
        # 데이터가 없으면 0이고, 프리마켓은 아래에서 가중치 분모에서 제외한다.
        "sector": _gg_clamp(float(r.get("sector_rel") or 0.0) / 2.0),
    }
    W = UNI_WEIGHTS[sess]["large" if large else "small"]
    if move < 0:
        # 하락 중 거래량 급증 감점: 거래량 요소(activity·accum) 절반.
        # (26행 로그 근거 — 점수 45점 이상·등락<0 종목 4/4 하락, 평균 -29.0%.)
        parts["activity"] *= UNI_FALLING_VOL_FACTOR
        parts["accum"] *= UNI_FALLING_VOL_FACTOR
        warn.append(f"당일 {move:+.1f}% 하락 중 거래량 급증(매도 물량 가능) → 거래량 점수 절반")
    # 동적 재정규화: 데이터가 없는 항목은 가중치 분모에서 빼고 남은 유효 항목 가중치 합으로 100점 환산.
    #  · 프리마켓 거래량 미상(activity 데이터 없음) → activity 제외 (기존 중립 0.5로 12.5점 공짜 지급 제거)
    #  · 프리마켓은 섹터 당일 등락이 없음 → sector 제외
    _drop = set()
    if _activity_unknown:
        _drop.add("activity")
    if sess == "pre":
        _drop.add("sector")
    W_eff = {k: w for k, w in W.items() if k not in _drop}
    _wsum = sum(W_eff.values())
    score = (sum(W_eff[k] * parts[k] for k in W_eff) * (100.0 / _wsum)) if _wsum > 0 else 0.0
    # 개장 꺾임 감점(파일럿): 개장 후 30분 안에 프리마켓 포함 고점 대비 -25% 이상 꺾인
    # 종목은 이미 고점을 찍고 무너지는 중일 가능성이 높아 15점 감점 + 등급 상한 C.
    _scan_hi = r.get("scan_high") or r.get("high")
    _open_pullback = None
    if (sess == "regular" and last_min is not None and float(last_min) <= UNI_OPEN_PULLBACK_LAST_MIN
            and _scan_hi and px and float(_scan_hi) > 0):
        _pb = (px / float(_scan_hi) - 1) * 100
        if _pb <= UNI_OPEN_PULLBACK_PCT:
            _open_pullback = _pb
            score = max(0.0, score - UNI_OPEN_PULLBACK_PENALTY)
            warn.append(f"개장 고점 대비 {_pb:.0f}% 꺾임 → {UNI_OPEN_PULLBACK_PENALTY:.0f}점 감점(파일럿)")
    # 고점 대비 꺾임 감점(2026-12-24 승인): 기존 등급 상한 B 규칙(프리마켓·정규장, 고점 대비 -10% 이하)은
    # 그대로 두고 점수에도 비례 감점 — -10%에서 -5점, 깊어질수록 선형으로 -25% 이하에서 -8점 cap.
    hi_px = r.get("high")
    _high_pb = None
    if sess in ("pre", "regular") and hi_px and px and float(hi_px) > 0:
        _hpb = (px / float(hi_px) - 1) * 100
        if _hpb <= UNI_HIGH_PULLBACK_PCT + 1e-9:
            _high_pb = _hpb
            _span = (-UNI_HIGH_PULLBACK_CAP_PCT) - (-UNI_HIGH_PULLBACK_PCT)   # 15%p
            _over = max(0.0, min(-_hpb, -UNI_HIGH_PULLBACK_CAP_PCT) + UNI_HIGH_PULLBACK_PCT)  # 0~15%p
            _pen = UNI_HIGH_PULLBACK_PENALTY_MIN + _over / _span * (UNI_HIGH_PULLBACK_PENALTY_MAX - UNI_HIGH_PULLBACK_PENALTY_MIN)
            score = max(0.0, score - _pen)
            warn.append(f"{'프리마켓' if sess == 'pre' else '당일'} 고점 대비 {_hpb:.0f}% (꺾이는 중) → {_pen:.1f}점 감점 + 등급 상한 B")
    grade = gapgo_grade(score)
    if _open_pullback is not None:
        grade = _gg_cap_grade(grade, "C")
    if _high_pb is not None:
        grade = _gg_cap_grade(grade, "B")

    # ── 근거·경고, 등급 상한 ───────────────────────────
    why.append(f"{'갭' if sess == 'pre' else '등락'} {move:+.1f}%")
    if _drop:
        _drop_ko = {"activity": "거래활동", "sector": "섹터"}
        why.append("가중치 재정규화(" + "·".join(_drop_ko.get(k, k) for k in W if k in _drop) + " 제외)")
    if proj_ratio is not None:
        label = "프리마켓" if sess == "pre" else ("하루" if sess == "regular" else "당일")
        why.append(f"예상 {label} 거래량 평균의 {proj_ratio * 100:.0f}%")
    vsr = r.get("vol_surge_ratio")
    if vsr is not None and vsr >= UNI_MIN_VSURGE_TAG:
        why.append(f"3일/3개월 거래량 {vsr:.1f}배")
    if large:
        why.append("대형·중형주 모드")
    if parts["sector"] >= 1.0:
        why.append(f"섹터 강세({r.get('sector_name') or ''} 시장 대비 {float(r.get('sector_rel') or 0):+.1f}%)")
    if cat_s > 0:
        why.append("촉매 있음")
    else:
        warn.append("촉매 미확인(뉴스 지연 가능)")
        if sess == "after":
            grade = _gg_cap_grade(grade, "B")
        elif parts["activity"] >= 0.7 and parts["strength"] >= 0.7:
            # 재료는 없지만 거래활동·강도가 모두 강하면 상한을 B로 완화한다 (둘 다 약하면 기존 상한 C 유지)
            warn.append("촉매 없으나 거래활동·강도 강함 → 상한 B")
            grade = _gg_cap_grade(grade, "B")
        else:
            grade = _gg_cap_grade(grade, "C")
    if stale:
        warn.append(f"촉매가 {cat_h:.0f}시간 전 뉴스(재료가 이미 반영됐을 수 있음)")
        grade = _gg_cap_grade(grade, "B")
    if sess == "pre" and last_min is not None and last_min < GAPGO_EARLY_MIN:
        warn.append("07:00 ET 이전: 거래가 얇아 잠정 점수")
        grade = _gg_cap_grade(grade, "B")
    if (not _pm_vol_unknown) and sess in ("pre", "regular") and last_min is not None and r.get("active60") is not None:
        den = max(1.0, min(60.0, float(last_min) - start_min + 1.0))
        if float(r["active60"]) / den < 0.20:
            warn.append("최근 1시간 체결이 듬성듬성(가격 신뢰↓)")
            grade = _gg_cap_grade(grade, "B")
    if _fl_unknown:
        warn.append(f"플로트 미확인 → 수급 점수 보수 처리({UNI_FLOAT_UNKNOWN_FACTOR:.2f})")
    if day2 and sess == "pre":
        warn.append("전일 급등(2일차 갭)")
    if px and px < NASDAQ_MIN_BID:
        warn.append("1달러 미만: 나스닥 최저가 요건·역분할 위험")
        grade = _gg_cap_grade(grade, "B")
    if off_days is not None and off_days <= GAPGO_OFFER_CAP_DAYS:
        warn.append(f"증자 관련 공시 {off_days}일 전(희석 위험)")
        grade = _gg_cap_grade(grade, "B")
    if r.get("reverse_split"):
        # 2026-12-06 백테스트 개정: 역분할 30일 이내 종목은 제외하지 않고 등급 상한 B를 적용한다.
        warn.append(f"역분할 뉴스({GAPGO_REVERSE_SPLIT_DAYS}일 이내) → 등급 상한 B")
        grade = _gg_cap_grade(grade, "B")
    # (고점 대비 -10% 꺾임 경고·점수 감점·등급 상한 B는 위 점수 계산 직후에 적용)
    top = (20 if large else 30) if sess == "pre" else (20 if large else 50)
    if move > top:
        warn.append(f"{'갭' if sess == 'pre' else '등락'} {top}% 초과(소진 위험)")
        grade = _gg_cap_grade(grade, "B")
    ah = r.get("ah_pct")
    if sess == "after" and ah is not None and ah <= -3.0:
        warn.append(f"시간외 {ah:+.1f}% (내일 약세 출발 가능)")
        grade = _gg_cap_grade(grade, "B")
    if large:
        q = r.get("mkt_chg")
        weak, wtxt = (q is not None and q <= -1.0), "나스닥(QQQ) -1%↓: 등급 한 단계 하향"
    else:
        i = r.get("iwm_chg")
        weak = (r.get("regime") == "약세") or (i is not None and i <= -1.0)
        wtxt = "소형주 약세장: 등급 한 단계 하향"
    if weak:
        warn.append(wtxt)
        grade = _gg_demote(grade)
    return {"excluded": "", "score": round(score, 1), "grade": grade, "session": sess, "mode": mode_name,
            "proj_ratio": proj_ratio, "parts": {k: round(v, 2) for k, v in parts.items()},
            "weights": ({k: round(w * 100.0 / _wsum, 1) for k, w in W_eff.items()} if _wsum > 0 else {}),
            "dropped": [k for k in W if k in _drop],
            "why": " · ".join(why), "warn": " · ".join(warn)}


def compute_day_stats(raw):
    """1분봉(prepost 포함, 인덱스는 미국 동부 시간)에서 가장 최근 '정규장 거래일'의 정규장(09:30~16:00 ET) 통계와
    같은 날 시간외(16:00 이후) 등락을 계산한다. 정규장 체결이 이틀 치 미만이면 None. 반환 키:
      date(거래일), price(마지막 정규장 체결가=종가), change_pct(전일 종가 대비 %), open, gap_open_pct, high, low,
      volume(정규장 누적), vwap, last_min(마지막 정규장 분봉의 ET 하루 중 분), vol_30, active60,
      close_pos((종가-저가)/(고가-저가), 0~1), ah_pct(정규장 종가 대비 시간외 %, 없으면 None), ah_volume, prev_close"""
    if raw is None or raw.empty:
        return None
    raw = raw.copy()
    raw.index = pd.to_datetime(raw.index)
    mins = np.asarray(raw.index.hour * 60 + raw.index.minute)
    dates = np.array(raw.index.date)
    reg = (mins >= 570) & (mins < 960)
    reg_dates = sorted(set(dates[reg]))
    if len(reg_dates) < 2:
        return None
    d, dprev = reg_dates[-1], reg_dates[-2]
    day_mask = (dates == d) & reg
    day = raw[day_mask]
    prev = raw[(dates == dprev) & reg]
    if day.empty or prev.empty:
        return None
    prev_close = float(prev["Close"].iloc[-1])
    if prev_close <= 0:
        return None
    day_mins = mins[day_mask]
    vol = day["Volume"].astype(float).to_numpy()
    vsum = float(vol.sum())
    tp = ((day["High"] + day["Low"] + day["Close"]) / 3.0).to_numpy()
    high, low = float(day["High"].max()), float(day["Low"].min())
    open_, close = float(day["Open"].iloc[0]), float(day["Close"].iloc[-1])
    last_min = int(day_mins.max())
    pre_day = raw[(dates == d) & (mins >= 240) & (mins < 570)]
    pre_high = float(pre_day["High"].max()) if not pre_day.empty else None
    post = raw[(dates == d) & (mins >= 960)]
    ah_pct, ah_vol = None, 0.0
    if not post.empty and float(post["Volume"].sum()) > 0 and close > 0:
        ah_pct = (float(post["Close"].iloc[-1]) / close - 1) * 100
        ah_vol = float(post["Volume"].sum())
    return {
        "date": d, "price": close, "change_pct": (close / prev_close - 1) * 100,
        "open": open_, "gap_open_pct": (open_ / prev_close - 1) * 100, "high": high, "low": low,
        "volume": int(vsum), "vwap": (float((tp * vol).sum() / vsum) if vsum > 0 else None),
        "last_min": last_min, "vol_30": float(vol[day_mins >= last_min - 29].sum()),
        "active60": int((vol[day_mins >= last_min - 59] > 0).sum()),
        "close_pos": ((close - low) / (high - low)) if high > low else 0.5,
        "ah_pct": ah_pct, "ah_volume": ah_vol, "prev_close": prev_close,
        "pre_high": pre_high, "scan_high": max(high, pre_high) if pre_high else high,
    }


@st.cache_data(ttl=60, show_spinner=False)
def fetch_index_session(session: str) -> dict:
    """QQQ·IWM의 세션별 등락률(%). 프리마켓: 전일 종가 대비 프리마켓, 정규장·마감 후: 최근 정규장 거래일의 전일 대비. 없으면 None."""
    if session == "pre":
        return fetch_index_premarket()
    out = {"QQQ": None, "IWM": None}
    for sym in list(out):
        try:
            s_ = compute_day_stats(yf.Ticker(sym).history(period="5d", interval="1m", prepost=True))
            if s_:
                out[sym] = s_["change_pct"]
        except Exception as _e:
            _log_err("fetch_index_session:" + sym, _e)
    return out


def _uni_day_stats_fetch(sym: str):
    try:
        return compute_day_stats(yf.Ticker(sym).history(period="5d", interval="1m", prepost=True))
    except Exception as _e:
        _log_err("_uni_day_stats_fetch:" + sym, _e)
        return None


def _pm_expected_date(now_et=None):
    """프리마켓 시간대(평일 04:00~09:30 ET)면 오늘 ET 날짜(ISO), 아니면 None.
    2026-12-24 Yahoo가 전일 프리마켓 봉을 그대로 반환해 후보군 전체가 stale인
    날이 있었다. 최빈일 기준 가드만으로는 전체 stale을 못 잡으므로, 프리마켓
    시간대에는 당일 날짜를 절대 기준으로 함께 쓴다. 프리마켓 시간대가 아닐 때
    (주말·장 마감 후 수동 조회)는 가장 최근 프리마켓을 보는 용도라 None을
    돌려 기존 최빈일 가드만 적용한다."""
    t = now_et if now_et is not None else _et_now()
    mins = t.hour * 60 + t.minute
    if t.weekday() < 5 and 240 <= mins < 570:
        return t.strftime("%Y-%m-%d")
    return None


def _filter_pm_stale(base: list, now_et=None) -> tuple:
    """프리마켓 봉 날짜(pm_date) stale 가드. 반환: (live, stale, ref, expected).
    기준일 ref = max(후보군 최빈 pm_date, 프리마켓 시간대면 오늘 ET 날짜).
    pm_date가 ref보다 오래된 행은 stale로 제외한다. pm_date 없는 행은
    빼지 않는다(fail-open). expected가 있는데 live가 비면 전체 stale이다."""
    from collections import Counter
    dates = [r.get("pm_date") for r in base if r.get("pm_date")]
    expected = _pm_expected_date(now_et)
    if not dates and not expected:
        return base, [], None, None
    ref = Counter(dates).most_common(1)[0][0] if dates else expected
    if expected and expected > ref:
        ref = expected
    live, stale = [], []
    for r in base:
        if r.get("pm_date") and r["pm_date"] < ref:
            stale.append(r)
        else:
            live.append(r)
    return live, stale, ref, expected


def _filter_stale_quotes(kept: list, enriched: dict) -> tuple:
    """당일 거래 없음(stale 호가) 가드 — 2026-12-10 OMH→OMSW 티커 변경 건.
    OMH는 2026-12-08부로 Ohmyswift·OMSW로 바뀌어 12/9 거래 자체가 없는데도
    낡은 호가 $2.8897(12/7 데이터)이 12/9 프리마켓 스캔 2회에 top-5로 뜨고
    성과 로그에 가짜 -46.7% 행을 남겼다. 앱의 상장폐지 제외 로직은 티커
    '변경'을 잡지 못한다.
    판정: 후보군의 최빈 최종 일봉일(마지막 완료 거래일, ref_date)보다
    최종 일봉(last_date)이 오래됐고, 당일 거래량(u_volume)도 0이면 제외.
    두 조건을 모두 요구한다 — 가격 낡음만으로는 제외하지 않으며,
    프리마켓에서는 야후 프리마켓 거래량이 항상 0이라 날짜 조건이 판정을
    주도하고, 정규장·마감 후에는 당일 장중 거래량이 0인 종목만 걸러진다.
    enrich 조회 실패 시에는 빼지 않는다(fail-open). 점수·가중치·컷오프는
    일절 바꾸지 않는 파이프라인 필터다. 반환: (살아남은 kept, [(행, 최종일봉일)]).
    """
    from collections import Counter
    dates = [en.get("last_date") for en in (enriched or {}).values()
             if en and not en.get("error") and en.get("last_date") is not None]
    if not dates:
        return kept, []
    ref_date = Counter(dates).most_common(1)[0][0]
    live, stale = [], []
    for r in kept:
        en = (enriched or {}).get(r["ticker"]) or {}
        last_date = en.get("last_date")
        if en.get("error") or last_date is None:
            live.append(r)
            continue
        if last_date < ref_date and (r.get("u_volume") or 0) == 0:
            stale.append((r, last_date))
        else:
            live.append(r)
    return live, stale


def run_unified_scan(session: str, move_lo: float, move_hi: float, price_lo: float, price_hi: float, min_volume: int,
                     max_cap_m: int, min_avg_vol: int, max_float: int, include_large: bool = False,
                     min_vsurge: float = UNI_MIN_VSURGE_TAG) -> dict:
    """통합 스캔. session: 'pre'(프리마켓 갭) / 'regular'(정규장 급등) / 'after'(마감 후: 당일 급등 + 거래량 급증 상위 = 내일 후보).
    후보 풀 합치기 → 평균거래량·플로트로 소형/대형 모드 결정 + 싼 제외 → 상장폐지/피인수 제외 → 일봉 지표(거래량 급증 배율·돌파임박)
    → 촉매·증자·역분할(등급 상한) → 점수. 반환: {rows(점수순), excluded, delist_excluded, regime, idx, n_base, session, data_min}"""
    regime = fetch_market_regime()
    idx = fetch_index_session(session)
    cap_arg = 0 if include_large else int(max_cap_m)
    pool = {}                       # 티커 → 행 (중복 제거)
    errors, funnel, notices = [], [], []   # 화면에 보여 줄 조회 오류 · 단계별 통과 수 · 부분 실패 안내

    def _add(r, src):
        t = r.get("ticker")
        if not t:
            return
        if t in pool:
            pool[t]["_src"].add(src)
        else:
            pool[t] = {**r, "_src": {src}}

    # ── ① 후보 수집 ─────────────────────────────────────
    if session == "pre":
        try:
            _gap_rows = fetch_premarket_gappers(move_lo, price_lo, price_hi, int(min_volume), cap_arg)
        except Exception as _e:
            _log_err("run_unified_scan:premarket", _e)
            errors.append("프리마켓 후보 조회 실패 — " + _safe_error_text(_e))
            _gap_rows = []
        for r in _gap_rows:
            if r.get("pm_gap", 0) <= move_hi:
                _add({**r, "u_move": r["pm_gap"], "u_volume": r["pm_volume"], "u_high": r.get("pm_high"),
                      "u_vwap": r.get("pm_vwap"), "u_last_min": r.get("pm_last_min"), "u_vol30": r.get("pm_vol_30"),
                      "u_active60": r.get("pm_active60"), "u_price": r["price"]}, "gap")
    else:
        try:
            gainers = fetch_top_gainers(move_lo, price_lo, price_hi, int(min_volume), limit=60) or []
        except Exception as _e:
            _log_err("run_unified_scan:gainers", _e)
            errors.append("급등주 스크리너 조회 실패 — " + _safe_error_text(_e))
            gainers = []
        funnel.append(("야후 급등주 스크리너", len(gainers)))
        for r in gainers:
            if r.get("pct_change", 0) > move_hi:
                continue
            if cap_arg and r.get("market_cap") and r["market_cap"] > cap_arg * 1_000_000:
                continue
            _add(r, "gainer")
        if session == "after":
            try:
                vs_base = fetch_volume_surge_candidates(price_lo, price_hi, int(min_volume)) or []
            except Exception as _e:
                _log_err("run_unified_scan:vsurge", _e)
                errors.append("거래량 급증 후보 조회 실패 — " + _safe_error_text(_e))
                vs_base = []
            funnel.append(("거래량 상위 후보(마감 후)", len(vs_base)))
            tick = tuple(x["ticker"] for x in vs_base if x.get("ticker"))
            # 경량 필터: 비율 계산에 일봉만 필요하므로 .info를 조회하지 않는 버전으로 먼저 걸러낸다.
            # (전체를 enrich하면 .info가 최대 250번 나가 스캔이 느려진다. 살아남은 종목은 뒤에서 정식 조회한다.)
            vsr0 = batch_vol_surge_ratios(tick) if tick else {}
            vs_hits = [x for x in vs_base if (vsr0.get(x["ticker"]) or 0) >= min_vsurge]
            vs_hits.sort(key=lambda x: vsr0.get(x["ticker"]) or 0, reverse=True)
            for x in vs_hits[:40]:
                if cap_arg and x.get("market_cap") and x["market_cap"] > cap_arg * 1_000_000:
                    continue
                _add(x, "vsurge")
    base = list(pool.values())
    _dsn = data_source_notice()
    if _dsn:
        notices.append(_dsn)
    funnel.append(("후보 풀(중복 제거 후)" if session != "pre" else "프리마켓 갭 후보(갭·거래량 통과)", len(base)))
    result = {"rows": [], "excluded": [], "delist_excluded": [], "regime": regime, "idx": idx,
              "n_base": len(base), "session": session, "data_min": None, "errors": errors, "funnel": funnel, "notices": notices,
              "scoring_version": SCORING_VERSION}
    if not base:
        return result

    # ── ①-2 프리마켓 봉 날짜 가드 (stale 호가, 2026-12-10 OMH 건) ──
    # 30분봉 최신일(pm_date)이 후보군 최빈일보다 오래된 종목은 당일 프리마켓
    # 거래가 없는 종목이다. 야후 일봉은 티커 변경 후 구 티커로 이어붙여
    # 보여주는 경우가 있어(OMH 12/9 일봉은 OMSW 데이터) 일봉 가드만으로는
    # 안 잡히고, 프리마켓 봉 날짜가 진짜 신호다. 최빈일은 스캔 당일(평일)
    # 또는 직전 거래일(휴장일)이라 별도 휴일 처리가 필요 없다.
    # pm_date가 없는 행은 빼지 않는다(fail-open).
    if session == "pre":
        # 2026-12-30 보완: 최빈일 가드에 더해, 프리마켓 시간대에는 오늘 ET
        # 날짜를 절대 기준으로 쓴다. 후보군 전체가 전일 봉이면(2026-12-24
        # Yahoo 전일 데이터 반환 건) 전부 stale로 제외하고 스캔을 중단한다.
        base, _stale_pm, _pm_ref, _pm_expected = _filter_pm_stale(base)
        for r in _stale_pm:
            result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24],
                                        "사유": f"프리마켓 봉 stale — 최종 프리마켓 {r.get('pm_date')}(기준 {_pm_ref})"})
        if _stale_pm:
            funnel.append(("프리마켓 봉 stale 제외", len(_stale_pm)))
        if not base:
            if _pm_expected:
                result["data_stale"] = True
                errors.append(f"프리마켓 데이터 stale — 당일({_pm_expected} ET) 봉이 없어 스캔 중단 "
                              f"(최신 봉 {_pm_ref} 기준, 후보 {len(_stale_pm)}건 전부 제외)")
            return result

    # ── ② 세션 1분봉 통계 (정규장·마감 후) ──────────────────
    if session != "pre":
        with ThreadPoolExecutor(max_workers=16) as ex:
            stats = list(ex.map(lambda r: _uni_day_stats_fetch(r["ticker"]), base))
        for r, ds in zip(base, stats):
            if ds:
                r.update({"u_move": ds["change_pct"], "u_volume": ds["volume"], "u_high": ds["high"],
                          "u_scan_high": ds.get("scan_high"), "u_vwap": ds["vwap"],
                          "u_last_min": ds["last_min"], "u_vol30": ds["vol_30"], "u_active60": ds["active60"],
                          "u_price": ds["price"], "u_close_pos": ds["close_pos"], "u_ah_pct": ds["ah_pct"],
                          "u_ref_date": str(ds["date"])})
            else:
                r.update({"u_move": r.get("pct_change", 0), "u_volume": r.get("volume", 0), "u_price": r.get("price", 0)})
        # ── ②-2 장중 봉 날짜 가드 (stale 호가, 정규장·마감 후) ──
        # 1분봉 최신 정규장일(u_ref_date)이 후보군 최빈일보다 오래된 종목은
        # 당일 장중 거래가 없는 종목이다. ds의 volume은 stale일 자체의
        # 거래량이라 0이 아닐 수 있어 날짜만으로 판정한다 — 날짜가 곧 세션
        # 정체성이다. 통계 조회 실패(ds 없음) 행은 빼지 않는다(fail-open).
        from collections import Counter as _Counter
        _ds_dates = [r.get("u_ref_date") for r in base if r.get("u_ref_date")]
        if _ds_dates:
            _ds_ref = _Counter(_ds_dates).most_common(1)[0][0]
            _live_base, _stale_ds = [], []
            for r in base:
                if r.get("u_ref_date") and r["u_ref_date"] < _ds_ref:
                    _stale_ds.append(r)
                else:
                    _live_base.append(r)
            for r in _stale_ds:
                result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24],
                                            "사유": f"장중 봉 stale — 최종 정규장 {r.get('u_ref_date')}(기준 {_ds_ref})"})
            if _stale_ds:
                funnel.append(("장중 봉 stale 제외", len(_stale_ds)))
            base = _live_base
            if not base:
                return result
    mins_seen = [r["u_last_min"] for r in base if r.get("u_last_min") is not None]
    result["data_min"] = max(mins_seen) if mins_seen else None

    # ── ③ 평균거래량·플로트 → 소형/대형 모드, 싼 제외 필터 ────
    def _info(r):
        info = fetch_ticker_info(r["ticker"]) or {}
        avg = info.get("averageVolume") or info.get("averageDailyVolume3Month") or info.get("averageVolume10days")
        r["sector_yf"] = info.get("sector") or ""
        return r, (float(avg) if avg else None), (float(info["floatShares"]) if info.get("floatShares") else None)

    kept = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for r, avg, fl in ex.map(_info, base):
            r["avg_volume"], r["float_shares"] = avg, fl
            mcap = float(r.get("market_cap") or 0)
            large = bool(include_large and (mcap >= GAPGO_LARGE_MCAP or (fl and fl > max_float)))
            r["mode"] = "large" if large else "small"
            why_ex = gapgo_cheap_exclusion(avg, fl, GAPGO_LARGE_MIN_AVG_VOL if large else min_avg_vol,
                                           float("inf") if large else max_float)
            if why_ex:
                result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24], "사유": why_ex})
            else:
                kept.append(r)

    # ── ④ 상장폐지·피인수 확정·OTC 제외 ────────────────────
    funnel.append(("평균거래량·플로트 통과", len(kept)))
    kept.sort(key=lambda r: abs(r.get("u_move") or 0), reverse=True)
    kept, delist_ex = filter_delisted(kept, limit=60)
    result["delist_excluded"] = delist_ex
    kept = kept[:60]
    funnel.append(("상장폐지·피인수 제외 후", len(kept)))
    if not kept:
        return result

    # ── ⑤ 일봉 지표(거래량 급증 배율)·돌파임박·촉매·증자·역분할 ──
    tickers = tuple(r["ticker"] for r in kept)
    enriched = enrich_screener_results(tickers) or {}
    daily = prebreakout_enrich(tickers) or {}

    # ── ⑤-0 당일 거래 없음(stale 호가) 가드 — 채점·기록 전에 제외 ──
    kept, _stale_q = _filter_stale_quotes(kept, enriched)
    for _sr, _sd in _stale_q:
        result["excluded"].append({"티커": _sr["ticker"], "종목명": (_sr.get("name") or "")[:24],
                                    "사유": f"당일 거래 없음(호가 stale) — 최종 일봉 {_sd}"})
    if _stale_q:
        funnel.append(("당일 거래 없음 제외(stale 호가)", len(_stale_q)))
    attach_catalysts(kept, limit=len(kept))

    # ── ⑤-2 섹터 모멘텀용: 섹터 ETF 당일 등락(1회만 조회, 실패 시 보너스 없음) ──
    # 프리마켓에는 당일 섹터 등락이 아직 없으므로 보너스를 적용하지 않는다.
    _sector_d1 = {}
    if session != "pre":
        try:
            for _sd in fetch_sector_data() or []:
                if _sd.get("sector") is not None and _sd.get("d1") is not None:
                    _sector_d1[_sd["sector"]] = float(_sd["d1"])
        except Exception as _e:
            _log_err("run_unified_scan:sector", _e)
            _sector_d1 = {}
    _mkt_chg = idx.get("QQQ")
    _ws = wire_status_text()
    if _ws:
        notices.append(_ws)
    with ThreadPoolExecutor(max_workers=12) as ex:
        splits = list(ex.map(lambda r: _recent_reverse_split(r["ticker"]), kept))

    rows = []
    for r, rs in zip(kept, splits):
        en = enriched.get(r["ticker"]) or {}
        d = daily.get(r["ticker"]) or {}
        m = d.get("metrics") or {}
        hi20 = (m["price"] * (1 + m["to_hi20"] / 100)) if m.get("price") and m.get("to_hi20") is not None else None
        vsr = en.get("vol_surge_ratio") if not en.get("error") else None
        # 섹터 모멘텀: 해당 섹터 당일 등락 − 시장(QQQ) 당일 등락 (프리마켓·데이터 없음이면 None → 보너스 0)
        _sec_kr = YF_SECTOR_KR.get(r.get("sector_yf") or "", "")
        _sec_d1 = _sector_d1.get(_sec_kr) if _sec_kr else None
        _sec_rel = (float(_sec_d1) - float(_mkt_chg)) if (_sec_d1 is not None and _mkt_chg is not None) else None
        inp = {"session": session, "mode": r["mode"], "move_pct": r.get("u_move"), "volume": r.get("u_volume"),
               "price": r.get("u_price"), "high": r.get("u_high"), "scan_high": r.get("u_scan_high"),
               "vwap": r.get("u_vwap"), "last_min": r.get("u_last_min"),
               "vol_30": r.get("u_vol30"), "active60": r.get("u_active60"), "close_pos": r.get("u_close_pos"),
               "ah_pct": r.get("u_ah_pct"), "avg_volume": r.get("avg_volume"), "float_shares": r.get("float_shares"),
               "vol_surge_ratio": vsr, "catalyst_score": r.get("catalyst_score"), "catalyst_hours": r.get("catalyst_hours"),
               "offering_days": r.get("offering_days"), "offering_news": r.get("catalyst_offering_news"),
               "reverse_split": rs, "daily_score": d.get("score"), "daily_cap_reason": d.get("cap_reason"), "hi20": hi20,
               "regime": regime.get("label"), "iwm_chg": idx.get("IWM"), "mkt_chg": idx.get("QQQ"),
               "sector_rel": _sec_rel, "sector_name": _sec_kr or None,
               "min_avg_vol": (GAPGO_LARGE_MIN_AVG_VOL if r["mode"] == "large" else min_avg_vol), "max_float": max_float}
        res = calc_unified_score(inp)
        if res["excluded"]:
            result["excluded"].append({"티커": r["ticker"], "종목명": (r.get("name") or "")[:24], "사유": res["excluded"]})
            continue
        px = r.get("u_price") or 0
        if px and px < NASDAQ_MIN_BID:      # 1달러 미만: 나스닥 결핍통지 추정치를 경고에 덧붙인다
            try:
                comp = calc_nasdaq_compliance(fetch_history(r["ticker"]), px)
                if comp.get("applicable"):
                    txt = (f"결핍통지 추정 후 {comp['days_left']}일 남음" if comp.get("phase") == "notice_issued_est"
                           else f"1달러 미만 {comp['streak_days']}일째(30일이면 결핍통지)")
                    res["warn"] = (res["warn"] + " · " if res["warn"] else "") + txt
            except Exception as _e:
                _log_err("run_unified_scan:compliance:" + r["ticker"], _e)
        # 서브500K 플로트 경고 표시(2026-12-30 보완): 제외가 아니라 판단 재료로만 표시한다
        # (플로트 50만 미만 제외 규칙은 2026-12-17 사용자 지시로 폐지, 픽 선정 로직 불변).
        _fl = r.get("float_shares")
        if _fl and 0 < float(_fl) < 500_000:
            _fw = f"플로트 {float(_fl):,.0f}주(50만 미만) — 과거 이 구간 평균 -5.5%"
            if _fw not in res["warn"]:
                res["warn"] = (res["warn"] + " · " if res["warn"] else "") + _fw
        tags = uni_tags(session, r.get("u_move"), vsr, d.get("score"), r.get("catalyst_score"),
                        en.get("last_pct") if session == "pre" else None)
        rows.append({**r, "u_score": res["score"], "u_grade": res["grade"], "u_parts": res["parts"], "u_why": res["why"],
                     "u_warn": res["warn"], "u_tags": " ".join(tags), "u_mode": res["mode"], "u_proj": res["proj_ratio"],
                     "u_weights": res.get("weights"), "u_dropped": res.get("dropped"),
                     "u_vsr": vsr, "u_daily": d.get("score"), "u_hi20": hi20, "u_regime": regime.get("label")})
    rows.sort(key=lambda x: x["u_score"], reverse=True)
    # ── StockTwits SNS 언급 파일럿(2026-12-17): 점수에 넣지 않고 표시+기록만. 상위 15개만 조회(API 한도 보호) ──
    try:
        with ThreadPoolExecutor(max_workers=5) as _ex:
            _futs = {_ex.submit(fetch_stocktwits_pilot, r["ticker"]): r for r in rows[:15]}
            for _f in as_completed(_futs):
                _st = _f.result()
                if _st:
                    _futs[_f].update(_st)
    except Exception as _e:
        _log_err("run_unified_scan:stocktwits", _e)
    funnel.append(("증자 제외 후 점수 계산", len(rows)))
    result["rows"] = rows
    # ── ⑥ 돌파임박 점수 교정 로그 (스캔 후보의 단계·점수·요소 기록 — 5일 적중률 보정용) ──
    try:
        _pb_rows = []
        for r in kept:
            d = daily.get(r["ticker"]) or {}
            if d.get("score") is None:
                continue
            en = enriched.get(r["ticker"]) or {}
            _pb_rows.append({**d, "ticker": r["ticker"],
                             "ref_date": str(en.get("last_date")) if en.get("last_date") else None})
        if _pb_rows:
            log_prebreakout_results(_pb_rows, session)
    except Exception as _e:
        _log_err("run_unified_scan:prebreak_log", _e)
    return result


# ── StockTwits SNS 언급 파일럿(2026-12-17 사용자 승인) ──
# X 공식 API는 유료라 무료 공개 API인 StockTwits로 대체. 점수에는 넣지 않고 표시+성과 로그 기록만 해
# 2주간 검증한다(소형주 SNS 언급 급증은 펌프 신호일 수 있어 바로 점수화하면 역효과 가능).
# 존폐 기준(2026-12-30 고정, 판정은 2026-12-31 아침 검토): 언급 15건 이상 구간 평균
# -2.50%(n=259), 언급 수와 성과 상관 -0.065로 점수 반영 근거가 약하다. 판정에서 근거가
# 약하면 표시만 유지하거나 제거해 화면·러너 부담을 줄이고, 점수에는 넣지 않는다.
# 판정 전(오늘) 임의로 기능을 제거하지 않으며, 판정 결과는 아침 검토 기록에 남긴다.
_ST_CACHE: dict = {}
_ST_LOCK = threading.Lock()
_ST_TTL = 600  # 10분 캐시(API 한도 보호)


def fetch_stocktwits_pilot(ticker: str):
    """StockTwits 종목 스트림에서 워처 수·최근 24h 언급 수(최근 30개 글 기준)·강세 비율을 가져온다. 실패 시 None.
    주의: 소셜 의견 탭용 fetch_stocktwits(메시지 목록 반환)와 이름이 겹치면 뒤 정의가 앞을 덮어써 탭이 깨진다."""
    now = time.time()
    with _ST_LOCK:
        hit = _ST_CACHE.get(ticker)
        if hit and now - hit[0] < _ST_TTL:
            return hit[1]
    try:
        resp = requests.get(f"https://api.stocktwits.com/api/2/streams/symbol/{ticker}.json",
                            headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        if resp.status_code != 200:
            return None
        d = resp.json()
        msgs = d.get("messages") or []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        n24 = bull = bear = 0
        for m in msgs:
            try:
                ts = datetime.strptime(m.get("created_at") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if ts < cutoff:
                continue
            n24 += 1
            s = ((m.get("entities") or {}).get("sentiment") or {}).get("basic")
            if s == "Bullish":
                bull += 1
            elif s == "Bearish":
                bear += 1
        out = {"st_watchers": (d.get("symbol") or {}).get("watchlist_count"),
               "st_msgs_24h": n24,
               "st_bull_pct": round(bull / (bull + bear) * 100) if (bull + bear) else None}
        with _ST_LOCK:
            _ST_CACHE[ticker] = (now, out)
        return out
    except Exception as _e:
        _log_err("fetch_stocktwits:" + ticker, _e)
        return None


def _uni_bucket(session: str, now_et=None):
    """스캔 세션·시각에 따른 기록 구간 이름. 해당 세션 시간이 아니면 None(기록 안 함)."""
    t = now_et if now_et is not None else _et_now()
    if session == "pre":
        return _gapgo_bucket(t)
    m = t.hour * 60 + t.minute
    if session == "regular":
        if t.weekday() >= 5 or not (570 <= m < 960):
            return None
        return "정규장 09:30~11:00" if m < 660 else ("정규장 11:00~14:00" if m < 840 else "정규장 14:00~16:00")
    return "마감 후·휴장" if (t.weekday() >= 5 or m >= 960 or m < 240) else None


def log_unified_results(rows: list, session: str, top_n: int = 30, now_et=None) -> int:
    """통합 스캐너 상위 후보를 기록. 세션 시간에 맞게 스캔했을 때만 기록하고, 같은 날·같은 종목·같은 구간은 중복 기록하지 않는다.
    결과 추적: 프리마켓 스캔은 그날(D)의 시가→고가·종가, 정규장·마감 후 스캔은 '다음 거래일'의 갭·시가→고가·종가를 본다."""
    try:
        t = now_et if now_et is not None else _et_now()
        bucket = _uni_bucket(session, t)
        if bucket is None:
            return 0
        now = t.tz_convert("UTC")
        today_key = now.strftime("%Y-%m-%d")
        with _GAPGO_LOCK:
            cur = _read_gapgo_log()
            done_keys = set(zip(cur["logged_at_utc"].astype(str).str[:10], cur["ticker"], cur["scan_bucket"].astype(str)))
            new = []
            for r in rows[:top_n]:
                if (today_key, r["ticker"], bucket) in done_keys:
                    continue
                p = r.get("u_parts") or {}
                proj = r.get("u_proj")
                # 2026-12-05 승인 로깅 개정(1단계): 고점 대비 꺾임%·VWAP 위치·플로트·시총을 스캔 시점에 함께 기록.
                # 과거 급등 이력은 아침 검토 스크립트(check_outcomes_*)가 6개월 일봉으로 계산해 성과 로그에 붙인다.
                _px, _vw, _hi = r.get("u_price"), r.get("u_vwap"), r.get("u_high")
                _vwap_pos = round((_px / _vw - 1) * 100, 2) if (_px and _vw) else None
                _off_high = round((_px / _hi - 1) * 100, 2) if (_px and _hi) else None
                new.append({
                    "run_id": now.strftime("%Y%m%d%H%M%S"), "logged_at_utc": now.isoformat(), "ticker": r["ticker"],
                    "mode": r.get("u_mode"), "session": session, "scan_bucket": bucket, "scan_et": t.strftime("%H:%M"),
                    "ref_date": r.get("u_ref_date"), "tags": r.get("u_tags"),
                    "pm_price": r.get("u_price"), "gap_pct": round(float(r.get("u_move") or 0), 2),
                    "pm_volume": r.get("u_volume"), "proj_ratio": (round(float(proj), 3) if proj is not None else None),
                    "score": r.get("u_score"), "grade": r.get("u_grade"), "why": r.get("u_why"), "warn": r.get("u_warn"),
                    "regime": r.get("u_regime"),
                    "f_catalyst": p.get("catalyst"), "f_activity": p.get("activity"), "f_strength": p.get("strength"),
                    "f_move": p.get("move"), "f_accum": p.get("accum"), "f_struct": p.get("struct"),
                    "f_sector": p.get("sector"), "out_status": "",
                    "float_shares": r.get("float_shares"), "market_cap": r.get("market_cap"),
                    "vwap_pos_pct": _vwap_pos, "off_high_pct": _off_high,
                    "st_watchers": r.get("st_watchers"), "st_msgs_24h": r.get("st_msgs_24h"),
                    "st_bull_pct": r.get("st_bull_pct"),
                })
            if new:
                _write_gapgo_log(pd.concat([cur, pd.DataFrame(new)], ignore_index=True)[GAPGO_LOG_COLUMNS])
            return len(new)
    except Exception as _e:
        _log_err("log_unified_results", _e)
        return 0


_UNI_PART_LABEL = {"catalyst": "촉매", "activity": "거래활동", "strength": "강도", "move": "움직임", "accum": "매집", "struct": "수급", "sector": "섹터"}


# 스캐너 행 아이콘 — Tabler Icons(MIT, https://tabler.io/icons) outline 경로. 24x24, stroke 2, currentColor
_UNI_ICON_PATHS = {
    "sunrise": "M3 17h1m16 0h1m-15.4 -6.4l.7 .7m12.1 -.7l-.7 .7m-9.7 5.7a4 4 0 0 1 8 0 M3 21l18 0 M12 9v-6l3 3m-6 0l3 -3",
    "rocket": "M4 13a8 8 0 0 1 7 7a6 6 0 0 0 3 -5a9 9 0 0 0 6 -8a3 3 0 0 0 -3 -3a9 9 0 0 0 -8 6a6 6 0 0 0 -5 3 M7 14a6 6 0 0 0 -3 6a6 6 0 0 0 6 -3 M15 9m-1 0a1 1 0 1 0 2 0a1 1 0 1 0 -2 0",
    "trending-up": "M3 17l6 -6l4 4l8 -8 M14 7l7 0l0 7",
    "squeeze": "M5 9l4 0l0 -4 M3 3l6 6 M5 15l4 0l0 4 M3 21l6 -6 M19 9l-4 0l0 -4 M15 9l6 -6 M19 15l-4 0l0 4 M15 15l6 6",
    "news": "M16 6h3a1 1 0 0 1 1 1v11a2 2 0 0 1 -4 0v-13a1 1 0 0 0 -1 -1h-10a1 1 0 0 0 -1 1v12a3 3 0 0 0 3 3h11 M8 8l4 0 M8 12l4 0 M8 16l4 0",
    "alert": "M12 9v4 M10.363 3.591l-8.106 13.534a1.914 1.914 0 0 0 1.636 2.871h16.214a1.914 1.914 0 0 0 1.636 -2.87l-8.106 -13.536a1.914 1.914 0 0 0 -3.274 0z M12 16h.01",
}
# uni_tags()가 만드는 이모지 태그 → 아이콘 (데이터/표의 '신호' 열은 기존 이모지 문자열 그대로 두고, 화면에 그릴 때만 바꾼다)
_UNI_TAG_ICON = {"갭": "sunrise", "급등": "rocket", "전일급등": "rocket", "거래량급증": "trending-up", "수축": "squeeze", "촉매": "news"}


def _uni_icon(name: str) -> str:
    d = _UNI_ICON_PATHS.get(name, "")
    paths = ""
    if d:
        parts = ["M" + x if i else x for i, x in enumerate(d.split(" M"))]
        paths = "".join(f'<path d="{x.strip()}"/>' for x in parts)
    return ('<svg class="ur-i" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths}</svg>')


def _uni_tag_chip(tag: str) -> str:
    """'급등' 같은 태그 하나를 [아이콘 + 글자] 칩으로."""
    ic = _UNI_TAG_ICON.get(tag, "")
    return f'<span class="ur-c">{_uni_icon(ic) if ic else ""}{_safe_html(tag)}</span>'


def _uni_row_html(r: dict, sess: str) -> str:
    """통합 스캐너 결과 한 종목을 촘촘한 리스트 행(HTML)으로 만든다.
    윗부분(티커·등급+점수 배지·가격·등락)은 눌러서 분석으로 이동하고, 그 아래는 핵심 3지표(예상량·VWAP·고점) → 신호·경고 칩 순서,
    맨 아래 '급증·플로트·수축 … 상세'는 눌러서 펼친다. 마크다운이 들여쓰기를 코드블록으로 오인하지 않도록 한 줄로 이어 붙인다."""
    esc = _safe_html
    g = r.get("u_grade", "—")
    gcls = {"A": "g-A", "B": "g-B", "C": "g-C"}.get(g, "g-N")
    sc = float(r.get("u_score") or 0)
    px, mv = r.get("u_price"), r.get("u_move")
    mvcls = "up" if (mv or 0) > 0 else ("dn" if (mv or 0) < 0 else "")
    large = (r.get("u_mode") == "large")
    _sgn = lambda v: "up" if v > 0 else ("dn" if v < 0 else "")
    # 핵심 3지표: 진입 판단에 바로 쓰는 값 (VWAP·고점은 부호에 따라 상승/하락 색)
    key = []
    if r.get("u_proj") is not None:
        key.append(f"예상량 <b>{r['u_proj'] * 100:.0f}%</b>")
    vw, hi = r.get("u_vwap"), r.get("u_high")
    if px and vw:
        v_ = (px / vw - 1) * 100
        key.append(f'VWAP <b class="{_sgn(v_)}">{v_:+.1f}%</b>')
    if px and hi:
        h_ = (px / hi - 1) * 100
        key.append(f'고점 <b class="{_sgn(h_)}">{h_:+.1f}%</b>')
    # 보조 지표: 상세 줄(접힌 상태의 요약)로 내린다
    sec = []
    if r.get("u_vsr") is not None:
        sec.append(f"급증 {r['u_vsr']:.1f}x")
    if r.get("float_shares"):
        sec.append(f"플로트 {r['float_shares'] / 1e6:.1f}M")
    elif not large:
        sec.append("플로트 미확인")
    if sess == "after" and r.get("u_ah_pct") is not None:
        sec.append(f"시간외 {r['u_ah_pct']:+.1f}%")
    if r.get("u_daily") is not None:
        sec.append(f"수축 {r['u_daily']:.0f}")
    if r.get("st_msgs_24h") is not None:
        _bp = f"·강세{r['st_bull_pct']:.0f}%" if r.get("st_bull_pct") is not None else ""
        sec.append(f"SNS {r['st_msgs_24h']}건/24h{_bp}")
    warns = [w for w in (r.get("u_warn") or "").split(" · ") if w]
    # 상세(펼침): 점수 구성 + 근거 + 촉매 + 경고 — 프리마켓 재정규화 시 유효 가중치(u_weights)·제외 항목(u_dropped)을 쓴다
    W_full = UNI_WEIGHTS[sess]["large" if large else "small"]
    W = r.get("u_weights") or W_full
    dropped = set(r.get("u_dropped") or [])
    parts = r.get("u_parts") or {}
    pgrid = "".join(
        (f"<span>{_UNI_PART_LABEL.get(k, k)} <b>제외</b></span>" if k in dropped
         else f"<span>{_UNI_PART_LABEL.get(k, k)} <b>{parts.get(k, 0) * W.get(k, 0):.0f}/{W.get(k, 0):.0f}</b></span>")
        for k in W_full)
    detail = f'<div class="ur-parts">{pgrid}</div>'
    if r.get("u_why"):
        detail += f'<div>{esc(r["u_why"])}</div>'
    cat = r.get("catalyst")
    if cat and cat != "—":
        detail += f'<div class="ur-ic">{_uni_icon("news")}{esc(cat)}</div>'
    if warns:
        detail += "".join(f'<div class="ur-wl ur-ic">{_uni_icon("alert")}{esc(w)}</div>' for w in warns)
    px_txt = f"${px:,.2f}" if px else "—"
    mv_txt = f"{mv:+.1f}%" if mv is not None else "—"
    # 신호 태그는 칩으로, 경고는 눈에 띄는 칩 하나로
    chips = "".join(_uni_tag_chip(t) for t in (r.get("u_tags") or "").split())
    if warns:
        chips += f'<span class="ur-c ur-cw">{_uni_icon("alert")}경고 {len(warns)}</span>'
    return (
        '<div class="ur"><div class="ur-top"><div class="ur-l">'
        f'<div class="ur-h"><span class="ur-tk">{esc(r["ticker"])}</span><span class="ur-sb {gcls}">{esc(g)} · {sc:.0f}</span>'
        f'{"<span class=ur-lg>대형</span>" if large else ""}</div>'
        f'<div class="ur-n">{esc((r.get("name") or "")[:28])}</div></div>'
        f'<div class="ur-r"><div class="ur-px">{px_txt}</div><div class="ur-mv {mvcls}">{mv_txt}</div></div></div>'
        + (f'<div class="ur-k">{" · ".join(key)}</div>' if key else "")
        + (f'<div class="ur-chips">{chips}</div>' if chips else "")
        + f'<details class="ur-d"><summary><span class="ur-s">{" · ".join(sec)}</span><em>상세 ▾</em></summary><div class="ur-dd">{detail}</div></details></div>'
    )


def _uni_table_pick():
    """표 보기에서 행을 고르면 정밀 분석 화면으로 이동 (on_select 콜백: 위젯이 만들어지기 전에 실행되므로 화면 상태를 바꿀 수 있다)."""
    try:
        rows_ = st.session_state["uni_df"].selection.rows
    except Exception:
        rows_ = []
    tk = st.session_state.get("_uni_table_tickers") or []
    if rows_ and rows_[0] < len(tk):
        _open_ticker(tk[rows_[0]])


def render_unified_scanner():
    """통합 스캐너 — 급등주 검색기 + 거래량 급증 + 급등 전 매집을 종목별 점수 하나로 합친 화면 (모바일: 촘촘한 리스트).
    시간대(프리마켓/정규장/마감 후)를 자동으로 감지하고, 직접 바꿀 수도 있다."""
    ui_section_header(mono_icon_badge("target", color="#9CA3AF"), "통합 스캐너", "icon-violet", "title-violet")
    with st.expander("이 화면은 무엇인가요?", expanded=False):
        st.caption("급등 신호(갭·등락률), 거래량 급증, 매집 흔적(일봉 수축·돌파 임박)을 종목별 점수 하나로 합쳤습니다. "
                   "프리마켓·정규장·마감 후(내일 준비)에 따라 점수 가중치가 달라지고, 증자·인수확정·상장폐지 종목은 먼저 제외하고, 역분할 종목은 등급 상한 B를 적용합니다. "
                   "점수는 후보 선별용이며, 진입은 프리마켓 고점·VWAP 같은 가격 반응을 확인한 뒤에 판단하세요. "
                   "행의 윗부분을 누르면 정밀 분석으로 이동하고, '점수 구성 · 경고'를 누르면 세부 내용이 펼쳐집니다.")
    _sel = st.segmented_control("시간대", ["자동", "프리마켓", "정규장", "마감 후"], default="자동", required=True,
                                key="uni_session_sel", label_visibility="collapsed",
                                help="자동: 지금 미국 동부 시각으로 판단. 프리마켓 04:00~09:30, 정규장 09:30~16:00, 그 외(마감 후·주말)는 내일 준비 모드입니다.")
    auto = detect_session()
    session = {"자동": auto, "프리마켓": "pre", "정규장": "regular", "마감 후": "after"}.get(_sel or "자동", auto)
    _t = _et_now()
    st.caption(f"미국 {_t.strftime('%a %H:%M')} ET · 감지: **{UNI_SESSION_LABEL[auto]}**"
               + (f" · 선택: **{UNI_SESSION_LABEL[session]}**" if session != auto else ""))
    if session != auto:
        st.info("지금 시각과 다른 시간대를 선택했습니다. 해당 시간대의 가장 최근 데이터 기준으로 계산되고, 예측 검증 기록은 남지 않을 수 있습니다.")

    pre = (session == "pre")
    with st.expander("필터 (기본값으로도 충분해요)", expanded=False):
        with st.container(key="uni_filters"):
            c1, c2 = st.columns(2)
            with c1:
                move_rng = st.slider("프리마켓 갭 범위 (%)" if pre else "당일 등락률 범위 (%)", 0.0, 100.0,
                                     (10.0, 30.0) if pre else (5.0, 100.0), 0.5, key=f"uni_move_{session}",
                                     help="필터 기본값은 프리마켓 갭 10~30%(2026-12-06 백테스트 개정: 상한 15%→30%), 정규장·마감 후 등락률 5~100%(상한 60%→100%)입니다. 점수 만점 구간은 프리마켓 5~15%, 정규장·마감 후 5~20%입니다. 마감 후에는 거래량 급증 종목이 등락률과 무관하게 추가됩니다.")
            with c2:
                price_rng = st.slider("주가 범위 ($)", 0.1, 100.0, (0.1, 20.0), 0.1, key="uni_price",
                                      help="1달러 미만 종목은 경고가 붙고 등급이 최대 B로 제한됩니다.")
            c3, c4 = st.columns(2)
            with c3:
                min_vol = st.number_input("최소 프리마켓 거래량(주)" if pre else "최소 당일 거래량(주)", min_value=10_000,
                                          value=300_000 if pre else 500_000, step=50_000, key=f"uni_minvol_{session}")
            with c4:
                min_avg = st.number_input("최소 평균거래량(주)", min_value=50_000, value=GAPGO_MIN_AVG_VOL, step=50_000, key="uni_avgvol",
                                          help="대형·중형 모드 종목은 이 값과 관계없이 100만 주 이상이 필요합니다.")
            c5, c6 = st.columns(2)
            with c5:
                max_fl = st.number_input("플로트 상한(백만 주)", min_value=1, value=GAPGO_MAX_FLOAT // 1_000_000, step=5, key="uni_float",
                                         help="플로트 = 실제로 거래될 수 있는 유통 주식 수. 이 값보다 많으면 후보에서 제외합니다.")
            with c6:
                max_cap = st.number_input("시총 상한($백만, 0=제한없음)", min_value=0, value=1000, step=100, key="uni_cap",
                                          help="'대형·중형주 포함'을 켜면 이 값은 무시됩니다.")
            incl_large = st.checkbox("대형·중형주도 포함 (시총 제한 해제 · 별도 점수)", value=False, key="uni_large",
                                     help="시총 20억$ 이상 또는 플로트 상한 초과 종목은 플로트 대신 QQQ 동조를 보고 거래량·움직임 기준을 낮춰 평가합니다. 스캔이 느려질 수 있습니다.")
            min_vs = st.number_input("거래량 급증 최소 배율 (3일÷3개월, 마감 후 풀 추가용)", min_value=1.0, max_value=50.0,
                                     value=UNI_MIN_VSURGE_TAG, step=0.5, key="uni_vsurge", disabled=(session != "after"))
            min_score = st.slider("최소 점수", 0, 90, 45, 5, key="uni_min_score", help="45 = C등급 이상. 높일수록 후보가 줄어듭니다.")

    if st.button("스캔 실행", key="run_unified", use_container_width=True, type="primary"):
        with st.spinner("후보 수집 → 제외 필터 → 일봉·촉매·증자 점수 계산 중... (1~3분 걸릴 수 있습니다)"):
            out = run_unified_scan(session, move_rng[0], move_rng[1], price_rng[0], price_rng[1], int(min_vol), int(max_cap),
                                   int(min_avg), int(max_fl) * 1_000_000, include_large=bool(incl_large), min_vsurge=float(min_vs))
            st.session_state["uni_out"] = out
            st.session_state["uni_scan_et"] = _et_now().strftime("%H:%M")
            st.session_state["uni_logged"] = log_unified_results([x for x in out["rows"] if x["u_score"] >= 45], session)
            st.session_state["uni_limit"] = 30

    out = st.session_state.get("uni_out")
    if out is None:
        st.info("조건을 설정하고 '스캔 실행'을 눌러 주세요.")
        render_gapgo_log_panel()
        return
    sess = out["session"]
    idx, reg = out.get("idx") or {}, out.get("regime") or {}
    _dm = out.get("data_min")
    _dt = f"{_dm // 60:02d}:{_dm % 60:02d}" if _dm is not None else "—"
    _fmt = lambda v: "—" if v is None else f"{v:+.1f}%"
    _env = f' · 환경 <b>{reg["label"]}</b>' if reg.get("label") in ("강세", "중립", "약세") else ""
    st.markdown(
        f'<div class="us-strip"><span><b>{UNI_SESSION_LABEL[sess]}</b> 스캔 {st.session_state.get("uni_scan_et", "—")} ET</span>'
        f'<span>마지막 체결 {_dt}</span><span>QQQ <b>{_fmt(idx.get("QQQ"))}</b></span><span>IWM <b>{_fmt(idx.get("IWM"))}</b></span>'
        f'<span>{_env.strip(" ·")}</span></div>', unsafe_allow_html=True)
    if reg.get("label") == "약세":
        st.caption("일봉 기준 소형주 약세라 소형 모드 등급을 한 단계 낮췄습니다.")

    rows = out["rows"]
    # ── 보기 조절: 등급 · 정렬 · 보기 방식 ──
    _grades = st.pills("등급", ["A", "B", "C", "—"], selection_mode="multi", default=["A", "B", "C"],
                       key="uni_grade_pick", label_visibility="collapsed")
    with st.container(key="uni_ctrl"):
        k1, k2 = st.columns([3, 2])
        with k1:
            sort_by = st.segmented_control("정렬", ["점수", "등락", "거래량", "급증"], default="점수", required=True,
                                           key="uni_sort", label_visibility="collapsed",
                                           help="점수순 / 등락률순 / 예상 거래량순 / 3일÷3개월 거래량 급증 배율순")
        with k2:
            view = st.segmented_control("보기", ["리스트", "표"], default="리스트", required=True,
                                        key="uni_view", label_visibility="collapsed")
    _keyf = {"점수": lambda r: r["u_score"], "등락": lambda r: r.get("u_move") or -999,
             "거래량": lambda r: r.get("u_proj") or 0, "급증": lambda r: r.get("u_vsr") or 0}[sort_by or "점수"]
    filtered = sorted([r for r in rows if r["u_score"] >= min_score and r["u_grade"] in (_grades or [])], key=_keyf, reverse=True)
    st.markdown(f"**{len(filtered)}개** · 후보 {out['n_base']}개 → 계산 {len(rows)}개"
                + (f" · 이번 스캔 {st.session_state.get('uni_logged', 0)}건 기록" if st.session_state.get("uni_logged") else ""))
    st.session_state["gg_excluded_delist"] = out["delist_excluded"]
    render_excluded_expander("gg_excluded_delist")
    if out["excluded"]:
        with st.expander(f"제외된 종목 {len(out['excluded'])}개 (거래량·플로트·증자)", expanded=False):
            st.dataframe(pd.DataFrame(out["excluded"]), use_container_width=True, hide_index=True)
            st.caption("뉴스·공시 키워드 기반이라 오탐이 있을 수 있습니다. 증자 공시는 야후가 제공하는 SEC 서식 목록 기준이며 8-K 5.03(정관 변경) 같은 항목은 감지하지 못합니다.")
    for _note in out.get("notices") or []:
        st.caption("안내 · " + _note)
    for _msg in out.get("errors") or []:
        st.error(_msg + " (잠시 후 다시 실행하세요. 같은 오류가 계속되면 Manage app → Logs를 확인하세요.)")
    _fun = out.get("funnel") or []
    if _fun and (not filtered or out.get("errors")):
        with st.expander("단계별 통과 수 (어디서 0이 되는지 확인)", expanded=not filtered):
            st.dataframe(pd.DataFrame(_fun, columns=["단계", "종목 수"]), use_container_width=True, hide_index=True)
            _hidden = len(rows) - len(filtered)
            if rows and _hidden > 0:
                _low = sum(1 for r in rows if r["u_score"] < min_score)
                st.caption(f"점수 계산까지 통과한 {len(rows)}개 중 {_hidden}개가 보기 필터에 가려졌습니다 "
                           f"(최소 점수 {min_score} 미만 {_low}개 · 선택하지 않은 등급 포함). "
                           "'최소 점수'를 낮추거나 등급에 '—'를 추가해 보세요.")
    if not filtered:
        if not out.get("errors"):
            st.warning("조건에 맞는 종목이 없습니다. 위 '단계별 통과 수'에서 0이 되는 단계를 확인하고, 해당 단계의 필터(거래량·평균거래량·플로트·시총)를 완화해 보세요.")
        render_gapgo_log_panel()
        return

    if view == "표":
        table = []
        for r in filtered:
            fl = r.get("float_shares")
            hi_, vw_, px_ = r.get("u_high"), r.get("u_vwap"), r.get("u_price")
            row = {
                "관심": "저장됨" if r["ticker"] in st.session_state.favorites else "",
                "신호": r.get("u_tags", ""), "티커": r["ticker"], "종목명": (r.get("name") or "")[:24],
                "모드": "대형·중형" if r.get("u_mode") == "large" else "소형", "등급": r["u_grade"], "점수": r["u_score"],
                "가격": px_, "갭/등락(%)": r.get("u_move"),
                "예상거래량(평균대비%)": (r["u_proj"] * 100) if r.get("u_proj") is not None else None,
                "VWAP대비(%)": ((px_ / vw_ - 1) * 100) if (px_ and vw_) else None,
                "고점대비(%)": ((px_ / hi_ - 1) * 100) if (px_ and hi_) else None,
                "3일/3개월 거래량(배)": r.get("u_vsr"), "수축점수": r.get("u_daily"),
                "플로트(M)": (fl / 1e6) if fl else None,
                "SNS언급(24h)": r.get("st_msgs_24h"), "SNS강세(%)": r.get("st_bull_pct"),
                "촉매": r.get("catalyst", "—"), "근거": r["u_why"], "경고": r["u_warn"],
            }
            if sess == "after":
                row["시간외(%)"] = r.get("u_ah_pct")
            table.append(row)
        cfg = {
            "점수": st.column_config.ProgressColumn(format="%.0f", min_value=0, max_value=100,
                                                  help="시간대별 가중치(촉매·거래활동·강도·움직임·매집흔적·수급구조). A≥75, B≥60, C≥45"),
            "가격": st.column_config.NumberColumn(format="$%.2f"),
            "갭/등락(%)": st.column_config.NumberColumn(format="%+.1f%%"),
            "예상거래량(평균대비%)": st.column_config.NumberColumn(format="%.0f%%", help="지금까지 거래량을 '그 시각까지 보통 쌓이는 비율'로 환산한 세션 마감 예상 거래량 ÷ 평균 일거래량"),
            "VWAP대비(%)": st.column_config.NumberColumn(format="%+.1f%%"),
            "고점대비(%)": st.column_config.NumberColumn(format="%+.1f%%", help="세션 고점에서 얼마나 내려왔나 (프리마켓=프리마켓 고점, 정규장·마감 후=당일 고점)"),
            "3일/3개월 거래량(배)": st.column_config.NumberColumn(format="%.1f"),
            "수축점수": st.column_config.NumberColumn(format="%.0f", help="일봉 돌파 임박 점수(변동성 축소·거래량 선행·20일선 직전)"),
            "플로트(M)": st.column_config.NumberColumn(format="%.1f"),
            "SNS언급(24h)": st.column_config.NumberColumn(format="%.0f", help="StockTwits 최근 24시간 언급 수(최근 30개 글 기준). 점수 미반영 파일럿"),
            "SNS강세(%)": st.column_config.NumberColumn(format="%.0f%%", help="StockTwits 강세 표시 비율. 점수 미반영 파일럿"),
            "시간외(%)": st.column_config.NumberColumn(format="%+.1f%%"),
        }
        st.session_state["_uni_table_tickers"] = [r["ticker"] for r in filtered]
        st.dataframe(pd.DataFrame(table), use_container_width=True, hide_index=True, on_select=_uni_table_pick,
                     selection_mode="single-row", key="uni_df", column_config=cfg)
        st.caption("행을 누르면 정밀 분석 화면으로 이동합니다.")
    else:
        limit = int(st.session_state.get("uni_limit", 30))
        for i, r in enumerate(filtered[:limit]):
            with st.container(key=f"urow-{i}"):
                st.markdown(_uni_row_html(r, sess), unsafe_allow_html=True)
                st.button("분석 →", key=f"ubtn-{i}", on_click=_open_ticker, args=(r["ticker"],))
        if len(filtered) > limit:
            st.button(f"더 보기 (+30) · {len(filtered) - limit}개 남음", key="uni_more", use_container_width=True,
                      on_click=lambda: st.session_state.update(uni_limit=limit + 30))
        st.caption("윗부분을 누르면 정밀 분석으로 이동 · '점수 구성 · 경고 ▾'를 누르면 펼쳐집니다. 가중치는 초안이므로 아래 '예측 검증'으로 적중률을 확인하며 보정하세요.")
    render_gapgo_log_panel()


def render_prebreakout_panel(hist: pd.DataFrame):
    """종목 상세 화면: 돌파 임박 점수 구성요소 카드 (단계·점수 + 4개 요소 스탯)."""
    res = calc_prebreakout_score(hist)
    if not res:
        return
    f = res["factors"]
    sdot = {"임박": "up", "준비": "up", "관찰": "neu"}.get(res["stage"], "neu")
    cap_txt = f" · 상한 {res['cap']}점({_safe_html(res['cap_reason'])})" if res.get("cap") else ""
    body = _v5d_row(sdot, f"<strong>{res['stage']} · {res['score']:.0f}점</strong>{cap_txt} "
                          f"— {_safe_html(res['why'])}")
    cells = (
        _v5d_stat("변동성 축소", f"{f['contraction']:.2f}")
        + _v5d_stat("거래량 선행", f"{f['accumulation']:.2f}")
        + _v5d_stat("20일선 직전", f"{f['ma20']:.2f}")
        + _v5d_stat("미과열", f"{f['notext']:.2f}")
    )
    body += f'<div class="v5d-grid" style="margin-top:10px;">{cells}</div>'
    body += '<div class="v5d-foot">각 요소 0~1 · 곱셈형이라 낮은 항목이 점수를 끌어내립니다.</div>'
    if res["warn"]:
        body += _v5d_row("down", f"<strong>경고</strong> {_safe_html(res['warn'])}")
    st.markdown(_v5d_card("급등 전 매집 · 돌파 임박", body), unsafe_allow_html=True)



# ════════════════════════════════════════════════════════════════
# 렌더링 함수 — 뉴스
# ════════════════════════════════════════════════════════════════
def _render_reverse_split_banner(splits: list):
    """감지된 리버스 스플릿(주식병합) 뉴스를 경고 배너로 표시합니다."""
    if not splits:
        return
    for s in splits:
        ratio_html = f" &nbsp;·&nbsp; 비율(추정): <strong>{_safe_html(s['ratio'])}</strong>" if s["ratio"] else ""
        if s["effective_date"]:
            date_html = f"시행(effective) 예정일: <strong>{_safe_html(s['effective_date'])}</strong>"
        else:
            date_html = "시행일이 뉴스 원문에 명시되지 않음 — 원문 링크에서 정확한 일정을 확인하세요"
        pub_html = f" (게재일: {_safe_html(s['date'])})" if s["date"] else ""
        _su = _safe_url(s["link"])
        link_html = f"<br><a class='news-link' href='{_su}' target='_blank'>관련 뉴스 원문 보기 →</a>" if _su else ""
        st.markdown(f"""
        <div class="split-banner">
            <div class="split-banner-title">주식병합(리버스 스플릿) 관련 뉴스 감지{pub_html}</div>
            <div class="split-banner-body">{date_html}{ratio_html}<br>{_safe_html(s['title'])}{link_html}</div>
        </div>
        """, unsafe_allow_html=True)

def render_news_section(ticker_input):
    """스톡타이탄 뉴스 & Rhea-AI 호재 검증 (탭2 또는 우측 컬럼)"""
    ui_section_header(mono_icon_badge("fire", color="#2E7CF6"), "스톡타이탄 실시간 호재 & Rhea-AI 분석", "icon-rose", "title-rose")

    news_data = get_stock_titan_data(ticker_input)[:3]

    if not news_data:
        st.markdown("""
        <div class="glass-card">
            <div class="status-row">
                <div class="status-item"><div class="status-dot dot-yellow"></div>
                <div class="status-text">스톡타이탄 크롤링 불가 — 야후 파이낸스 뉴스로 대체합니다.</div></div>
            </div>
        </div>
        """, unsafe_allow_html=True)

        raw_news_list = fetch_yahoo_news(ticker_input)[:3]
        parsed_list   = [parse_yahoo_news_item(r) for r in raw_news_list]
        titles_en     = [n["title"] for n in parsed_list]

        _translations = translate_texts_batch(titles_en, st.session_state.get("gemini_api_key", ""))
        translated    = [_translations.get(t, t) for t in titles_en]

        split_source = [
            {"date": "", "title": t_ko, "title_en": n["title"], "link": n["link"]}
            for n, t_ko in zip(parsed_list, translated)
        ]
        _render_reverse_split_banner(detect_reverse_split_news(split_source))

        for news_item, title_ko in zip(parsed_list, translated):
            st.markdown(f"""
            <div class="news-card">
                <div class="news-meta">{_safe_html(news_item['publisher'])}</div>
                <div class="news-title">{_safe_html(title_ko)}</div>
                <a class="news-link" href="{_safe_url(news_item['link'])}" target="_blank">기사 원문 보기 →</a>
            </div>
            """, unsafe_allow_html=True)
    else:
        _render_reverse_split_banner(detect_reverse_split_news(news_data))

        for n in news_data:
            if n['sentiment'] == "Positive":
                card_cls  = "news-card pos-card"
                sent_html = '<span class="sentiment-badge sent-pos">호재</span>'
            elif n['sentiment'] == "Negative":
                card_cls  = "news-card neg-card"
                sent_html = '<span class="sentiment-badge sent-neg">악재</span>'
            elif n['sentiment'] == "Neutral":
                card_cls  = "news-card neu-card"
                sent_html = '<span class="sentiment-badge sent-neu">중립</span>'
            else:
                card_cls  = "news-card"
                sent_html = '<span style="color:rgba(156,163,175,0.6);font-size:0.72rem;">분석 대기</span>'

            impact_html = ' <span class="impact-badge">HIGH IMPACT</span>' if n['impact'] == "High Impact" else ""

            st.markdown(f"""
            <div class="{card_cls}">
                <div class="news-meta">{_safe_html(n['date'])} &nbsp;{sent_html}{impact_html}</div>
                <div class="news-title">{_safe_html(n['title'])}</div>
                <div class="news-orig">{_safe_html(n['title_en'])}</div>
                <a class="news-link" href="{_safe_url(n['link'])}" target="_blank">스톡타이탄 원문 보기 →</a>
            </div>
            """, unsafe_allow_html=True)
            # ════════════════════════════════════════════════════════════════
# Part 11 / 메인 실행부 (토글 화면 · 티커 검색 · 탭 전환)
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# 본문 상단 — 화면 선택 · 종목 검색 · 즐겨찾기 칩
# 사이드바는 모바일에서 햄버거 메뉴 뒤로 숨으므로, 핵심 조작은 본문에 둔다.
# ════════════════════════════════════════════════════════════════
_SCREEN_MAIN = "종목 분석"
_SCREEN_SCAN = "통합 스캐너"
_SCREEN_HEAT = "섹터 히트맵"

def _goto_main():
    st.session_state["active_screen"] = _SCREEN_MAIN

def _open_ticker(t):
    """스캐너 결과 등에서 종목을 눌렀을 때: 종목을 지정하고 '종목 분석' 화면으로 이동 (on_click/on_select 콜백용)."""
    st.session_state["selected_ticker"] = t
    st.session_state["active_ticker"] = t
    st.session_state["has_searched"] = True
    st.session_state["active_screen"] = _SCREEN_MAIN

def _pick_fav():
    _p = st.session_state.get("fav_pills")
    if _p:
        st.session_state["selected_ticker"] = _p
        st.session_state["active_ticker"] = _p
        st.session_state["has_searched"] = True
        st.session_state["active_screen"] = _SCREEN_MAIN

if st.session_state.get("active_screen") not in (_SCREEN_MAIN, _SCREEN_SCAN, _SCREEN_HEAT):
    st.session_state["active_screen"] = _SCREEN_MAIN

with st.container(key="topnav"):
    st.segmented_control(
        "화면", [_SCREEN_MAIN, _SCREEN_SCAN, _SCREEN_HEAT],
        key="active_screen", required=True, label_visibility="collapsed",
    )

# ── Hero 검색 블록: 입력 · 분석 CTA · 즐겨찾기를 하나의 상단 Hero surface로 묶음 ──
# (위젯 키·콜백·세션 상태 로직은 그대로 유지, 배치만 변경)
# 종목 분석 탭에서만 검색 카드를 보여 준다 (통합 스캐너·섹터 히트맵 탭에서는 숨김)
_cur_screen = st.session_state.get("active_screen", _SCREEN_MAIN)
ticker_input = str(st.session_state.selected_ticker or "").upper()
search_button = False
fav_button_clicked = False
is_fav = False
if _cur_screen == _SCREEN_MAIN:
    with st.container(key="hero_search"):
        with st.form(key="ticker_search_form"):
            ticker_input = st.text_input(
                "티커명을 입력하세요 (예: NVDA, AAPL)",
                value=st.session_state.selected_ticker
            ).upper()

            col_btn, col_star = st.columns([3, 1])
            with col_btn:
                search_button = st.form_submit_button("실시간 정밀 검증 시작", use_container_width=True, on_click=_goto_main)
            with col_star:
                is_fav = ticker_input in st.session_state.favorites
                fav_button_clicked = st.form_submit_button(
                    "저장됨" if is_fav else "저장", use_container_width=True, help="즐겨찾기 추가/제거"
                )

        if st.session_state.favorites:
            st.pills(
                "즐겨찾기", st.session_state.favorites, selection_mode="single",
                key="fav_pills", on_change=_pick_fav, label_visibility="collapsed",
            )

if fav_button_clicked:
    if is_fav:
        st.session_state.favorites.remove(ticker_input)
    else:
        if ticker_input and ticker_input not in st.session_state.favorites:
            st.session_state.favorites.append(ticker_input)
    save_favorites(st.session_state.favorites)
    st.rerun()

# ════════════════════════════════════════════════════════════════
# 화면 전환 — 한 번에 한 화면만 렌더링 (통합 스캐너 · 섹터 히트맵 · 종목 분석)
# ════════════════════════════════════════════════════════════════
_cur_screen = st.session_state.get("active_screen", _SCREEN_MAIN)
if _cur_screen == _SCREEN_SCAN:
    render_unified_scanner()
    st.stop()
elif _cur_screen == _SCREEN_HEAT:
    render_sector_heatmap()
    st.stop()

# ════════════════════════════════════════════════════════════════
# 메인 대시보드 로직
# ════════════════════════════════════════════════════════════════
render_analysis_history(st.session_state.get("active_ticker") or ticker_input)
if search_button:
    # 버튼 클릭 순간에만 True이므로 session_state에 검색 상태를 저장해
    # 차트 기간 라디오 등 다른 위젯 상호작용 후에도 결과가 유지되게 한다.
    st.session_state["active_ticker"] = ticker_input
    st.session_state["has_searched"]  = True

if st.session_state.get("has_searched"):
    active_ticker = st.session_state.get("active_ticker", ticker_input)

    with st.spinner("야후 파이낸스 및 스톡타이탄에서 실시간 데이터를 분석 중입니다..."):
        # 서로 의존관계 없는 네트워크 호출을 동시에 실행
        with ThreadPoolExecutor(max_workers=5) as _prefetch_ex:
            _fut_hist     = _prefetch_ex.submit(fetch_history, active_ticker)
            _fut_spike    = _prefetch_ex.submit(fetch_spike_history, active_ticker)
            _fut_offering = _prefetch_ex.submit(fetch_offering_history, active_ticker)
            _fut_info     = _prefetch_ex.submit(fetch_ticker_info, active_ticker)
            _fut_fx       = _prefetch_ex.submit(fetch_usd_to_krw)

            hist          = _fut_hist.result()
            spike_df      = _fut_spike.result()
            offering_list = _fut_offering.result()
            _fut_info.result()   # 캐시 예열 목적
            usd_krw       = _fut_fx.result()

        if hist.empty:
            st.error("올바르지 않은 티커명이거나 데이터를 불러올 수 없습니다. 영문 티커를 확인해 주세요.")
        else:
            hist = hist.dropna()

            if len(hist) < 2:
                st.error("데이터가 너무 적습니다. 상장된 지 얼마 안 된 종목이거나 거래 정지 상태일 수 있습니다.")
                st.stop()

            hist      = calc_indicators(hist)
            today     = hist.iloc[-1]
            yesterday = hist.iloc[-2]

            # 거래량 — 전일 대비 + MA20 대비 (MA20은 전일 기준 평균으로, 당일 제외)
            vol_ratio      = (today['Volume'] / yesterday['Volume']) * 100 if yesterday['Volume'] else 0
            vol_ma20       = _vol_ma20_prev(hist)
            vol_ma20_ratio = (today['Volume'] / vol_ma20) * 100

            # 거래대금 (실시간 환율 적용)
            trading_value_usd     = today['Close'] * today['Volume']
            trading_value_krw_eok = (trading_value_usd * usd_krw) / 100_000_000

            # 52주 최고/최저
            high_52w = hist['High'].max()
            low_52w  = hist['Low'].min()

            # 나스닥 $1 컴플라이언스 추정
            nasdaq_compliance = calc_nasdaq_compliance(hist, today['Close'])

            pct_change_now = ((today['Close'] - yesterday['Close']) / yesterday['Close']) * 100
            current_rsi_val = today['RSI']
            current_rsi = round(float(current_rsi_val), 1) if pd.notna(current_rsi_val) else None
            # 상단 카드 점수 = 급등 전 매집·돌파 임박 예측 점수 (단타 셋업 등급은 아래에 한 줄로 병기, 상세는 '단타 보조 분석' 카드에도 표시)
            _pbres = calc_prebreakout_score(hist)
            ticker_score = _pbres.get("score") if _pbres else None
            if detect_delisting(active_ticker):      # 상장폐지·청산·피인수 확정 종목은 점수가 무의미하므로 카드에서 숨긴다
                ticker_score = None

            _warn_txt = (_pbres or {}).get("warn", "")
            _stage = (_pbres or {}).get("stage", "")
            _stage_ok = ticker_score is not None and _stage in ("임박", "준비", "관찰")
            _cap_reason = (_pbres or {}).get("cap_reason", "") or ""
            _cap_val = (_pbres or {}).get("cap")
            _cap_binds = bool(_cap_reason and _cap_val is not None
                              and (_pbres or {}).get("raw_score", 0) > _cap_val)
            # 배지 문구: 점수는 있는데 단계가 없을 뿐이므로 "점수 없음"이 아니라 "해당없음".
            # 상한 사유가 "이미 급등"이면 "급등 후"로 표시하고, 상한이 실제로 걸렸으면 사유를 함께 적는다.
            if _stage_ok:
                _stage_txt = _stage + " 단계"
            elif _cap_reason == "이미 급등":
                _stage_txt = "급등 후"
            else:
                _stage_txt = "해당없음"
            if _cap_binds:
                _stage_txt += f" · {_cap_reason} 상한"
            _score_txt = f"{ticker_score:.0f}" if ticker_score is not None else "—"
            _fill = max(0, min(100, ticker_score or 0))
            _ticks = "".join(
                f'<div class="v5-tick" style="left:{p}%"></div>'
                f'<div class="v5-tick-label" style="left:{p}%">{lbl} {p}</div>'
                for p, lbl in ((45, "관찰"), (60, "준비"), (75, "임박"))
            )
            # 경고는 상한 사유를 맨 앞에 둔다 ("20일선 하락 중"보다 "이미 급등"이 먼저 보여야 한다)
            _warns = [w for w in _warn_txt.split(" · ") if w] if _warn_txt else []
            if _cap_reason:
                _cap_warn = next((w for w in _warns if _cap_reason in w), None)
                if _cap_warn:
                    _warns.remove(_cap_warn)
                    _warns.insert(0, _cap_warn)
            _caution_html = (
                f'<p class="v5-caution">주의: {_safe_html(_warns[0])}</p>' if _warns else ""
            )
            # 단타 셋업 등급을 상단에 한 줄로 병기 (프리마켓이면 갭앤고 셋업 평가가 된다)
            _setup_line = ""
            try:
                _su = compute_setup_for_ticker(active_ticker)
            except Exception:
                _su = {}
            if _su and _su.get("score") is not None:
                _setup_line = (
                    f'<p class="v5-line">단타 셋업 <strong>{_safe_html(str(_su.get("grade", "—")))}등급 · {float(_su.get("score") or 0):.0f}점</strong>'
                    f' ({_safe_html(str(_su.get("setup", "")))})</p>'
                )
            # 프리마켓 갭·거래량 (프리마켓 거래가 있을 때만; 5분봉 캐시에서 가져온다.
            # 거래량 0이면 체결이 없는 잔재 가격이라 표시하지 않는다.)
            _pm_line = ""
            try:
                _pm = calc_premarket_summary(active_ticker, hist)
            except Exception:
                _pm = {}
            if _pm and float(_pm.get("volume") or 0) > 0:
                _pm_line = (
                    f'<p class="v5-line">프리마켓 갭 <strong>{float(_pm["gap"]):+.1f}%</strong>'
                    f' · 프리마켓 거래량 <strong>{int(_pm["volume"]):,}주</strong></p>'
                )
            # ── 트레이딩 카드 한 장: 검색 직후 첫 화면 (포켓몬 카드처럼 핵심이 한 장에) ──
            # 표시 가격은 시간외(프리/애프터/데이장) 최신 체결 반영 — 점수 입력 hist는 그대로
            _dq = fetch_display_quote(active_ticker)
            _disp_px = float(_dq.get("price") or today["Close"])
            _disp_pct = _dq.get("pct")
            if _disp_pct is None:
                _disp_pct = pct_change_now
            _disp_label = str(_dq.get("label") or "정규장")
            _price_cls = "v5d-up" if _disp_pct >= 0 else "v5d-down"
            _rarity = ("v5tc-gold" if _stage == "임박" and _stage_ok else
                       "v5tc-silver" if _stage == "준비" and _stage_ok else
                       "v5tc-bronze" if _stage == "관찰" and _stage_ok else "")
            try:
                _info = fetch_ticker_info(active_ticker) or {}
            except Exception:
                _info = {}
            _company = str(_info.get("longName") or _info.get("shortName") or "").strip()
            # 시총은 표시 가격 기준 재계산 (시간외 급등 시 정규장 종가 기준 시총과 어긋나는 것 방지)
            _shares_out = _info.get("sharesOutstanding") or 0
            _mc_raw = (_shares_out * _disp_px) if _shares_out > 0 else (_info.get("marketCap") or 0)
            _mc_txt = (f"${_mc_raw/1e12:.2f}T" if _mc_raw >= 1e12 else
                       f"${_mc_raw/1e9:.2f}B" if _mc_raw >= 1e9 else
                       f"${_mc_raw/1e6:.1f}M" if _mc_raw >= 1e6 else
                       f"${_mc_raw/1e4:.0f}만" if _mc_raw > 0 else "N/A")
            _fl_raw = _info.get("floatShares") or _shares_out or 0
            _fl_txt = (f"{_fl_raw/1e9:.2f}B주" if _fl_raw >= 1e9 else
                       f"{_fl_raw/1e6:.1f}M주" if _fl_raw >= 1e6 else
                       f"{_fl_raw/1e4:.1f}만주" if _fl_raw > 0 else "N/A")
            _rsi_txt = f"{current_rsi:.1f}" if current_rsi is not None else "—"
            # 재료(촉매) 한 줄 — 최근 7일 분류 요약, 실패하면 '확인 불가'로 카드만 유지
            try:
                _cat_txt = catalyst_summary_text(active_ticker)
            except Exception:
                _cat_txt = "—"
            _cat_line = (f"<strong>{_safe_html(_cat_txt)}</strong>" if _cat_txt != "—"
                         else "최근 7일 재료 없음")
            # 일러스트 창 스파크라인 (최근 60거래일 종가, 표시 전용)
            _spark = ""
            try:
                _closes = [float(v) for v in hist["Close"].tail(60).tolist() if pd.notna(v)]
                if len(_closes) >= 2:
                    _lo, _hi = min(_closes), max(_closes)
                    _rng = (_hi - _lo) or 1.0
                    _pts = " ".join(
                        f"{k/(len(_closes)-1)*100:.1f},{34-(v-_lo)/_rng*30:.1f}"
                        for k, v in enumerate(_closes))
                    _spark_color = "#E63946" if _disp_pct >= 0 else "#1D3557"
                    _spark = (f'<svg class="v5tc-spark" viewBox="0 0 100 36" preserveAspectRatio="none">'
                              f'<polyline points="{_pts}" fill="none" stroke="{_spark_color}" '
                              f'stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>')
            except Exception:
                _spark = ""
            _setup_badge = ""
            _moves = ""
            if _su and _su.get("score") is not None:
                _setup_badge = (f'<div class="v5tc-badge">단타 {_safe_html(str(_su.get("grade", "—")))}등급'
                                f' · {float(_su.get("score") or 0):.0f}점</div>')
                _moves += (f'<div class="v5tc-move"><div class="v5tc-move-tag">셋업</div>'
                           f'<div class="v5tc-move-body"><strong>{_safe_html(str(_su.get("grade", "—")))}등급'
                           f' · {float(_su.get("score") or 0):.0f}점</strong> '
                           f'{_safe_html(str(_su.get("setup", "")))}</div></div>')
            if _pm and float(_pm.get("volume") or 0) > 0:
                _moves += (f'<div class="v5tc-move"><div class="v5tc-move-tag">프리마켓</div>'
                           f'<div class="v5tc-move-body">갭 <strong>{float(_pm["gap"]):+.1f}%</strong>'
                           f' · 거래량 {int(_pm["volume"]):,}주</div></div>')
            _moves += (f'<div class="v5tc-move"><div class="v5tc-move-tag">재료</div>'
                       f'<div class="v5tc-move-body">{_cat_line}</div></div>')
            if _warns:
                _moves += (f'<div class="v5tc-move"><div class="v5tc-move-tag">주의</div>'
                           f'<div class="v5tc-move-body v5tc-warn">{_safe_html(_warns[0])}</div></div>')
            _tc_stats = (
                f'<div class="v5tc-stat"><div class="v5d-label">거래량 · MA20 대비</div>'
                f'<div class="v5tc-stat-val">{_fmt_vol_ratio(vol_ma20_ratio)}</div></div>'
                f'<div class="v5tc-stat"><div class="v5d-label">RSI (14)</div>'
                f'<div class="v5tc-stat-val">{_rsi_txt}</div></div>'
                f'<div class="v5tc-stat"><div class="v5d-label">시가총액</div>'
                f'<div class="v5tc-stat-val">{_mc_txt}</div></div>'
                f'<div class="v5tc-stat"><div class="v5d-label">유통주식수</div>'
                f'<div class="v5tc-stat-val">{_fl_txt}</div></div>'
                f'<div class="v5tc-stat"><div class="v5d-label">52주 최고가</div>'
                f'<div class="v5tc-stat-val">${high_52w:.2f}</div></div>'
                f'<div class="v5tc-stat"><div class="v5d-label">52주 최저가</div>'
                f'<div class="v5tc-stat-val">${low_52w:.2f}</div></div>'
            )
            # 세션·기준 안내: 시간외 가격이면 기준 종가와 체결 시각, 데이장 미반영이면 그 사실을 표시
            _disp_sub = ""
            if _disp_label != "정규장":
                _sub_bits = []
                if _dq.get("base"):
                    _sub_bits.append(f"정규장 종가 ${float(_dq['base']):.2f} 대비")
                if _dq.get("asof"):
                    _sub_bits.append(f"{_dq['asof']} 체결")
                if _dq.get("note"):
                    _sub_bits.append(str(_dq["note"]))
                if _sub_bits:
                    _disp_sub = _safe_html(" · ".join(_sub_bits)) + "<br>"
            # 52주 고가가 현재가의 10배를 넘으면 역분할 조정 가격이라 주석으로 구분
            _hi_note = " · 52주 고가는 분할 조정 가격" if _disp_px > 0 and high_52w > _disp_px * 10 else ""
            _hero_html = (
                '<div class="v5tc-wrap">'
                f'<div class="v5tc {_rarity}"><div class="v5tc-inner">'
                '<div class="v5tc-head"><div class="v5tc-name">'
                f'<div class="v5tc-ticker">{_safe_html(active_ticker)}</div>'
                + (f'<div class="v5tc-company">{_safe_html(_company)}</div>' if _company else "")
                + '</div><div class="v5tc-hp"><div class="v5tc-hp-label">돌파 임박</div>'
                f'<div class="v5tc-hp-num">{_score_txt}<span>점</span></div>'
                f'<div><span class="v5tc-stage">{_safe_html(_stage_txt)}</span></div></div></div>'
                '<div class="v5tc-art"><div class="v5tc-art-top">'
                f'<span class="v5tc-price">${_disp_px:.2f}</span>'
                f'<span class="v5tc-pct {_price_cls}">{_safe_html(_disp_label)} {_disp_pct:+.1f}%</span>'
                + _setup_badge + '</div>'
                f'<div class="v5tc-art-sub">{_disp_sub}'
                f'거래량 20일 평균 대비 {_fmt_vol_ratio(vol_ma20_ratio)}'
                f' · 당일 {int(today["Volume"]):,}주</div>'
                + _spark + '</div>'
                f'<div class="v5tc-moves">{_moves}</div>'
                f'<div class="v5tc-stats">{_tc_stats}</div>'
                f'<div class="v5-scale"><div class="v5-scale-fill" style="width:{_fill}%"></div>{_ticks}</div>'
                f'<div class="v5tc-foot"><span>점수는 후보를 고르기 위한 참고값입니다{_hi_note}</span>'
                f'<span>{_safe_html(active_ticker)} · {_safe_html(_stage_txt)}</span></div>'
                '</div></div></div>'
            )
            with st.container(key="ticker_detail"):
                st.markdown(_hero_html, unsafe_allow_html=True)
                # 상세 카드는 기본 접힘 — 카드 한 장이 첫 화면, 펼치면 기존 상세 전부
                _show_detail = st.toggle("상세 분석 펼치기", value=False, key="show_detail_analysis")
                if _show_detail:
                    top_cards_front, top_cards_end = build_top_summary_cards_html(
                        today, yesterday, hist, vol_ma20_ratio, score=ticker_score
                    )
                    render_technical_analysis(
                        active_ticker, hist, today, yesterday,
                        vol_ratio, vol_ma20_ratio,
                        trading_value_krw_eok, TRADING_THRESHOLD,
                        high_52w, low_52w,
                        spike_df, offering_list, nasdaq_compliance,
                        top_cards_front=top_cards_front, top_cards_end=top_cards_end,
                    )
                info_view = st.segmented_control(
                    "정보 보기",
                    ["뉴스 & 호재", "소셜 미디어", "차트 해석"],
                    default="뉴스 & 호재",
                    required=True,
                    key="info_view",
                    label_visibility="collapsed",
                )
                if info_view == "뉴스 & 호재":
                    render_news_section(active_ticker)
                elif info_view == "소셜 미디어":
                    render_social_section(active_ticker)
                else:
                    render_chart_interpretation(active_ticker, hist, float(today['Close']))
