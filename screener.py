"""
Enhanced Dynamic Screener (KIS API Native)
============================================
Multi-factor stock screening using KIS API data.
Finviz 의존성 제거 — 한투 API 거래량순위 + OHLCV 기반 스크리닝.

Scoring Factors:
1. Volume Surge (relative volume vs 20-day average)
2. Momentum (5-day, 20-day price change)
3. Gap Analysis (today's open vs yesterday's close)
4. Technical Setup (SMA, RSI, volume trend)
5. 52-Week High Proximity
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from enum import Enum
import kis_data as yf  # KIS API drop-in replacement
import kis_data
import pandas as pd
import numpy as np
from loguru import logger

from macro import MarketRegime
import config
import universe


class ScreenMode(Enum):
    """Screening mode"""
    SHORT_SQUEEZE = "short_squeeze"
    MOMENTUM = "momentum"
    BREAKOUT = "breakout"
    DEFENSIVE = "defensive"
    OVERSOLD = "oversold"


@dataclass
class StockScore:
    """Individual stock scoring result"""
    symbol: str
    total_score: int  # 0-100
    short_squeeze_score: int
    momentum_score: int
    institutional_score: int
    options_score: int
    technical_score: int
    near_52w_high: bool = False
    details: dict = None
    
    def __post_init__(self):
        if self.details is None:
            self.details = {}


@dataclass
class ScreenResult:
    """Screening result container"""
    tickers: List[str]
    scores: List[StockScore]
    mode: ScreenMode
    regime: MarketRegime
    timestamp: datetime


# ==============================================
# Universe — 거래량 상위 + 인기 종목 풀
# ==============================================

# Russell 1000 유니버스 전체(1,000+ 종목)를 실시간 후보군 스캐닝 대상으로 로드
BASE_UNIVERSE = universe.get_all_symbols()
_GLOBAL_SCREENER_OFFSET = 0

def get_defensive_universe() -> List[str]:
    """Dynamically queries top market-cap defensive stocks from stock_metadata SQLite database."""
    import os, sqlite3
    db_paths = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "us_stocks_data.db"),
        "/home/ubuntu/us-theme-tracker/us_stocks_data.db",
        r"C:\Users\wngud\.gemini\antigravity\scratch\us-theme-tracker\us_stocks_data.db"
    ]
    for dbp in db_paths:
        if os.path.exists(dbp):
            try:
                conn = sqlite3.connect(dbp)
                cur = conn.cursor()
                cur.execute("""
                    SELECT ticker FROM stock_metadata 
                    WHERE sector IN ('Healthcare', 'Consumer Defensive', 'Utilities', 'HEALTHCARE', 'CONSUMER STAPLES', 'UTILITIES')
                    ORDER BY market_cap DESC LIMIT 80
                """)
                res = [r[0] for r in cur.fetchall() if r[0]]
                conn.close()
                if res:
                    return res
            except Exception:
                pass
    return [s for s in BASE_UNIVERSE if any(k in s for k in ['LLY', 'UNH', 'JNJ', 'ABBV', 'MRK', 'WMT', 'COST', 'PG', 'KO', 'PEP', 'NEE', 'DUK', 'CL', 'BMY', 'T', 'VZ', 'GIS', 'MO'])]


class DynamicScreener:
    """KIS API 기반 동적 스크리너"""
    
    MIN_SCORE = 45  # 유니버스 확장(250+)에 맞춰 기준 강화 (이전: 40)
    MAX_RESULTS = 40  # 순수 스크리너 정예 후보군 40개 선정 (고유동성 풀 확대)
    
    def __init__(self):
        self._cache = {}
        self._cache_time = None
        self._multi_source_hits = {}  # symbol -> set of source names
        self._ohlcv_cache = {}        # symbol -> DataFrame (TTL from gather phase)
    
    def screen(self, regime: MarketRegime = MarketRegime.RISK_ON,
               use_short_squeeze: bool = True,
               use_momentum: bool = True,
               exclude_symbols: set = None) -> ScreenResult:
        """
        Run comprehensive screening using KIS API
        
        Args:
            regime: Current market regime
            use_short_squeeze: Include short squeeze filter
            use_momentum: Include momentum filter
            exclude_symbols: 현재 보유 + 최근 거래 종목 제외 (스윙 다양성)
            
        Returns:
            ScreenResult with scored and ranked stocks
        """
        # ============================================================
        # 0. 제외 목록 구성 — 현재 보유 종목만 제외 (단타 찌꺼기 쿨다운 삭제됨)
        # ============================================================
        self._ohlcv_cache.clear()
        _exclude = set(exclude_symbols or [])

        # Determine screening mode
        if regime == MarketRegime.RISK_OFF:
            # During RISK_OFF, prioritize inverse ETFs for hedging/shorting
            mode = ScreenMode.DEFENSIVE
            defensive_cands = self._screen_defensive()
            inverse_cands = self._screen_inverse()
            candidates = inverse_cands + defensive_cands
        elif regime == MarketRegime.NEUTRAL:
            # [QQQ 초과 알파 전략] 중립장에서도 지수를 능가하는 주도주(수렴돌파/모멘텀)를 우선 선별
            mode = ScreenMode.MOMENTUM
            candidates = self._screen_squeeze_leaders()
        elif use_momentum:
            mode = ScreenMode.MOMENTUM
            candidates = self._screen_squeeze_leaders()
        elif use_short_squeeze:
            mode = ScreenMode.SHORT_SQUEEZE
            candidates = self._screen_volume_surge()
        else:
            mode = ScreenMode.BREAKOUT
            candidates = self._screen_breakout()

        # ============================================================
        # [RS MOMENTUM ENGINE] 상대강도(Relative Strength) 모멘텀 랭킹
        # ============================================================
        # 30년간 학술적으로 검증된 가장 단순하고 강력한 종목 선정 기준:
        # SPY 대비 3개월 + 6개월 동안 가장 강하게 오른 종목 = 앞으로도 계속 오를 확률 최고
        # (Jegadeesh & Titman 1993 모멘텀 팩터 - 업계 표준)
        rs_top_candidates = []
        if regime != MarketRegime.RISK_OFF:  # 상승/중립장에서만 RS 모멘텀 적용
            try:
                rs_top_candidates = self._rank_by_relative_strength(exclude=_exclude)
                if rs_top_candidates:
                    logger.info("[RS_ENGINE] Relative Strength top {} stocks: {}", len(rs_top_candidates), rs_top_candidates[:10])
                    candidates = list(dict.fromkeys(rs_top_candidates + candidates))
            except Exception as rs_err:
                logger.warning("[RS_ENGINE] RS ranking failed: {}", rs_err)

        # Inject Local Smart Money candidates first (yield maximization)
        try:
            smart_money_cands = self._gather_smart_money_candidates()
            if smart_money_cands:
                logger.info("Local Smart Money Screener: Found {} candidates. Injecting.", len(smart_money_cands))
                candidates = list(dict.fromkeys(smart_money_cands + candidates))
        except Exception as sm_err:
            logger.error("Failed to inject local smart money candidates: {}", sm_err)


        # 🚀 Inject 3,500+ US Stock Bulk Universe Expander candidates (v8.0 Full Market)
        try:
            from universe_expander import UniverseExpander
            expander_cands = UniverseExpander().get_top_super_candidates(top_n=200)
            if expander_cands:
                logger.info("🚀 [v8.0 BULK_EXPANDER] Scanned 3,000+ US Market stocks. Injecting Top {} Super-Candidates.", len(expander_cands))
                candidates = list(dict.fromkeys(expander_cands + candidates))
        except Exception as _exp_err:
            logger.error("Failed to inject 3,000+ universe expander candidates: {}", _exp_err)

        # 🎯 Collect Theme Radar recommended candidates (Top picks)
        theme_cands = []
        try:
            from theme_radar_adapter import ThemeRadarAdapter
            adapter = ThemeRadarAdapter()
            recs = adapter.get_recommendations()
            if recs:
                theme_cands = list(recs.keys())
                logger.info("🎯 Theme Radar: Found {} recommended candidates.", len(theme_cands))
        except Exception as tr_err:
            logger.error("Failed to fetch theme radar candidates: {}", tr_err)

        # 💎 Collect BB Squeeze Pre-Breakout candidates (Stocks consolidating before explosion)
        squeeze_cands = []
        try:
            squeeze_cands = self._gather_squeeze_candidates()
            if squeeze_cands:
                logger.info("💎 [BB_SQUEEZE] Found {} pre-breakout compression candidates.", len(squeeze_cands))
        except Exception as sq_err:
            logger.debug("BB Squeeze gather error: {}", sq_err)

        # 🛡️ Collect Healthy Pullback & Oversold Support candidates
        oversold_cands = []
        try:
            oversold_cands = self._screen_oversold()
            if oversold_cands:
                logger.info("🛡️ [PULLBACK_GUARD] Found {} healthy pullback/support candidates.", len(oversold_cands))
        except Exception as ov_err:
            logger.debug("Oversold gather error: {}", ov_err)

        # Merge all 6 Balanced Discovery Channels into comprehensive candidate pool:
        # 1. BB Squeeze Pre-Breakouts (Low-risk early stage)
        # 2. Healthy Pullback / Support Bounces (Post-profit taking entry)
        # 3. Smart Money Footprint (Institutional Accumulation)
        # 4. RS Momentum Leaders (S&P 500 relative strength)
        # 5. Theme Radar (Hot industry tailwinds)
        # 6. 3,000+ US Universe Expander (Balanced sweet-spot scans)
        all_channel_cands = []
        if squeeze_cands:
            all_channel_cands.extend(squeeze_cands)
        if oversold_cands:
            all_channel_cands.extend(oversold_cands)
        if 'smart_money_cands' in locals() and smart_money_cands:
            all_channel_cands.extend(smart_money_cands)
        if 'rs_top_candidates' in locals() and rs_top_candidates:
            all_channel_cands.extend(rs_top_candidates)
        if theme_cands:
            all_channel_cands.extend(theme_cands)
        if 'expander_cands' in locals() and expander_cands:
            all_channel_cands.extend(expander_cands)
        if candidates:
            all_channel_cands.extend(candidates)
            
        candidates = list(dict.fromkeys(all_channel_cands))
        logger.info("📊 Total Consolidated Screener Pool: {} unique stocks ready for Factor Analysis", len(candidates))
        # [STRATEGY UPGRADE] 중장기 하락장 진입 시 일반 종목 매수 방지를 위해 후보 풀 전체를 인버스/방어주로 강제 치환
        # - 단기 노이즈(SMA20) 대신 중기 추세(SMA50)를 기준으로 하여 불필요한 공포 매수 및 밸류트랩(방어주) 강제 전환 방지
        try:
            import yfinance as yf
            _spy_df = yf.download("SPY", period="6mo")
            if _spy_df is not None and len(_spy_df) >= 50:
                self._ohlcv_cache["SPY"] = _spy_df
                _spy_close = _spy_df['Close']
                _spy_sma50 = float(np.mean(_spy_close.values[-50:]))
                _spy_current = float(_spy_close.values[-1])
                if _spy_current < _spy_sma50 and mode == ScreenMode.DEFENSIVE:
                    inverse_cands = self._screen_inverse()
                    defensive_cands = self._screen_defensive()
                    candidates = list(dict.fromkeys(candidates + defensive_cands + inverse_cands))
                    logger.info("⚠️ [DOWNTREND_GUARD] SPY (${:.2f}) < SMA50 (${:.2f}). Appended defensive candidates to pool.", _spy_current, _spy_sma50)
        except Exception as e:
            logger.debug("Failed to check SPY downtrend guard: {}", e)


        # 제외 목록 적용 — 보유/최근 거래 종목 제거
        candidates = [c for c in candidates if c not in _exclude]

        # [QUANT UPGRADE] 1. Cross-Sectional Factor Momentum Filter (Top 10% Leaders)
        try:
            from cross_sectional_momentum import CrossSectionalMomentum
            cs_filter = CrossSectionalMomentum(top_percentile=0.90)
            # Create DF map for candidates
            cand_dfs = {}
            for c in candidates[:80]:
                df_c = self._fetch_ohlcv(c, period_days=120)
                if df_c is not None and not df_c.empty:
                    cand_dfs[c] = df_c
            if cand_dfs:
                top_cs_leaders = cs_filter.filter_universe(cand_dfs)
                if top_cs_leaders:
                    candidates = list(dict.fromkeys(top_cs_leaders + candidates))
        except Exception as cs_err:
            logger.debug("CrossSectionalMomentum filter skipped: {}", cs_err)
        if not candidates:
            # 제외 후 후보 없으면 미국 시장 최우량 주도주 우선순위로 결정적 폴백 제공 (잡주 랜덤 셔플 절대 금지)
            priority_leaders = [
                "NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "TSLA", "AVGO", "QQQ", "SPY",
                "AMD", "COST", "NFLX", "PLTR", "CRM", "NOW", "PANW", "LIN", "LLY", "JPM"
            ]
            candidates = [s for s in priority_leaders if s not in _exclude]
            logger.info("Candidates fallback: Using top quality market leaders ({} stocks)", len(candidates))

        if not candidates:
            logger.warning("No candidates found in initial screen")
            return ScreenResult([], [], mode, regime, datetime.now())
        
        # Score each candidate using a two-pass architecture for extreme speed
        # Pass 1: Quick preliminary pass (OHLCV factors only, no slow Finnhub APIs)
        import concurrent.futures
        preliminary_scored = []
        def _safe_prelim_score(sym):
            try:
                return self._score_stock(sym, mode, preliminary=True)
            except Exception as e:
                logger.debug("Preliminary scoring failed for {}: {}", sym, e)
                return None

        # Preliminary pass workers: 8 (was 16). The Oracle VPS has 2 CPUs.
        # OHLCV downloads are I/O-bound but KIS API enforces rate limits;
        # 16 concurrent threads cause 429 bursts. 8 workers is the sweet spot.
        import sys
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=10)
        try:
            futures = {executor.submit(_safe_prelim_score, sym): sym for sym in candidates[:90]}
            for future in concurrent.futures.as_completed(futures, timeout=60):
                try:
                    result = future.result()
                    if result:
                        preliminary_scored.append(result)
                except Exception as e:
                    logger.debug("Preliminary scoring future failed: {}", e)
        except concurrent.futures.TimeoutError:
            logger.warning("Preliminary screener scoring completed up to 60s limit ({} scored)", len(preliminary_scored))
        finally:
            if sys.version_info >= (3, 9):
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=False)

        # Sort by preliminary score and take the top 25 elite finalists for full 5-pillar scoring
        preliminary_scored.sort(key=lambda x: x.total_score, reverse=True)
        top_candidates = [s.symbol for s in preliminary_scored[:25]]
        
        # Pass 2: Full event-driven scoring (Finnhub news, insider, earnings, 5-pillar deep metrics)
        scored = []
        def _safe_full_score(sym):
            try:
                return self._score_stock(sym, mode, preliminary=False)
            except Exception as e:
                logger.debug("Full scoring failed for {}: {}", sym, e)
                return None

        if top_candidates:
            executor2 = concurrent.futures.ThreadPoolExecutor(max_workers=8)
            try:
                futures2 = {executor2.submit(_safe_full_score, sym): sym for sym in top_candidates}
                for future in concurrent.futures.as_completed(futures2, timeout=65):
                    try:
                        result = future.result()
                        if result:
                            scored.append(result)
                    except Exception as e:
                        logger.debug("Full scoring future failed: {}", e)
            except concurrent.futures.TimeoutError:
                logger.warning("Full screener scoring completed up to 65s limit ({} scored)", len(scored))
            finally:
                if sys.version_info >= (3, 9):
                    executor2.shutdown(wait=False, cancel_futures=True)
                else:
                    executor2.shutdown(wait=False)

        # Flush Finnhub cache to disk after batch completion
        try:
            from finnhub_client import get_finnhub_client
            get_finnhub_client().flush_cache()
        except Exception as e:
            logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

        # [FAIL-SAFE] Fallback to preliminary_scored if full scoring had fewer results than MAX_RESULTS
        if len(scored) < self.MAX_RESULTS and preliminary_scored:
            scored_syms = {s.symbol for s in scored}
            for p in preliminary_scored:
                if p.symbol not in scored_syms:
                    scored.append(p)

        # Filter candidates above MIN_SCORE
        above_min = [s for s in scored if s.total_score >= self.MIN_SCORE]
        above_min.sort(key=lambda x: x.total_score, reverse=True)
        scored.sort(key=lambda x: x.total_score, reverse=True)
        target_list = above_min if len(above_min) >= self.MAX_RESULTS else scored

        # [QUANT UPGRADE] Theme Concentration Guard (Max 2 stocks per theme)
        theme_map = {}
        try:
            from theme_radar_adapter import ThemeRadarAdapter
            tra = ThemeRadarAdapter()
            recs = tra.get_recommendations()
            for t_sym, info in recs.items():
                theme_map[t_sym] = info.get("theme_name")
        except Exception:
            pass

        diversified_picks = []
        theme_counts = {}
        for item in target_list:
            sym = item.symbol
            t_name = theme_map.get(sym, "GENERAL")
            if t_name != "GENERAL":
                cnt = theme_counts.get(t_name, 0)
                if cnt >= 2:
                    continue  # Skip 3rd stock of same theme to protect portfolio diversification
                theme_counts[t_name] = cnt + 1
            diversified_picks.append(item)
            if len(diversified_picks) >= self.MAX_RESULTS:
                break

        top_picks = diversified_picks if diversified_picks else target_list[:self.MAX_RESULTS]
        
        tickers = [s.symbol for s in top_picks]
        logger.info("Screen returned {} stocks (mode: {}) with Theme Diversification Guard", len(tickers), mode.value)
        
        return ScreenResult(
            tickers=tickers,
            scores=top_picks,
            mode=mode,
            regime=regime,
            timestamp=datetime.now()
        )
    
    def _rank_by_relative_strength(self, top_n: int = 30, exclude: set = None) -> List[str]:
        """
        [핵심] 상대강도(RS) 모멘텀 랭킹 엔진
        
        Jegadeesh & Titman(1993) 모멘텀 팩터 구현:
        - 3개월 + 6개월 수익률 기준 SPY 대비 상대강도 계산
        - 상위 종목 = 계속 오를 확률 가장 높음
        - 50일선 위 + 거래량 확인 필터 추가
        
        Args:
            top_n: 반환할 상위 종목 수
            exclude: 제외할 종목 집합 (현재 보유 종목 등)
        
        Returns:
            RS 상위 종목 티커 리스트 (점수 높은 순)
        """
        import kis_data
        import concurrent.futures
        import threading
        import random
        
        exclude = exclude or set()
        
        # SPY 기준 데이터 로드
        spy_ret_1m = 0.0
        spy_ret_3m = 0.0
        spy_ret_6m = 0.0
        try:
            spy_df = kis_data.get_daily_ohlcv("SPY", days=135)
            if spy_df is not None and len(spy_df) >= 21:
                spy_ret_1m = (float(spy_df['Close'].iloc[-1]) / float(spy_df['Close'].iloc[-21]) - 1) * 100
                if len(spy_df) >= 65:
                    spy_ret_3m = (float(spy_df['Close'].iloc[-1]) / float(spy_df['Close'].iloc[-65]) - 1) * 100
                    spy_ret_6m = (float(spy_df['Close'].iloc[-1]) / float(spy_df['Close'].iloc[0]) - 1) * 100
        except Exception as e:
            logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)
        
        # 유니버스에서 방어주/인버스ETF 제외 (RS 모멘텀은 성장/시클리컬 섹터가 대상)
        defensive_set = {
            "KO", "PEP", "WMT", "PG", "JNJ", "MO", "PM", "SJM", "K", "GIS", "CL",
            "NEE", "DUK", "SO", "ED", "AEP", "XEL", "WEC", "ES", "EXC", "D",
            "T", "VZ", "CMCSA", "MRK", "PFE", "BMY", "ABBV",
            "SQQQ", "PSQ", "SPXU", "SH", "SDS", "SOXS", "TZA", "TECS", "FAZ"
        }
        all_symbols = [s for s in list(BASE_UNIVERSE) if s not in exclude and s not in defensive_set]
        
        # 주도주 및 테마 탑픽 우선순위 정렬 후 상위 80개 종목 고속 스캔
        try:
            from theme_radar_adapter import ThemeRadarAdapter
            theme_top = list(ThemeRadarAdapter().get_recommendations().keys())
        except Exception:
            theme_top = []
            
        core_growth = [
            "NVDA", "PLTR", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "TSLA",
            "AVGO", "SMH", "AMD", "ARM", "MU", "CRWD", "APP", "VRT",
            "LLY", "ORCL", "NFLX", "NOW", "PANW", "MSTR", "COIN", "ISRG", "AXON", "KNSA", "ARWR"
        ]
        # Sample 8 core leaders per cycle so they don't crowd out the broader 2800+ market
        core_sample = random.sample(core_growth, min(8, len(core_growth)))
        prioritized = [s for s in (theme_top + core_sample) if s in all_symbols]
        remaining = [s for s in all_symbols if s not in prioritized]
        random.shuffle(remaining)
        symbols_to_scan = (prioritized + remaining)[:100]
        
        rs_scores = []  # (symbol, rs_score)
        _lock = threading.Lock()
        
        def _compute_rs(sym: str):
            try:
                df = self._ohlcv_cache.get(sym)
                if df is None:
                    df = kis_data.get_daily_ohlcv(sym, days=135)
                    if df is not None:
                        with _lock:
                            self._ohlcv_cache[sym] = df
                if df is None or len(df) < 25:
                    return
                
                close = df['Close']
                curr = float(close.iloc[-1])
                
                # 50일 이동평균선 위에 있어야 함 (추세 확인)
                ma50 = close.rolling(50).mean()
                if len(ma50.dropna()) > 0 and curr < float(ma50.dropna().iloc[-1]):
                    return
                
                # ── [GUARD 1] RSI 과열 방지 ─────────────────────────────
                delta = close.diff()
                gain = delta.clip(lower=0).rolling(14).mean()
                loss = (-delta.clip(upper=0)).rolling(14).mean()
                rs_raw = gain / (loss + 1e-9)
                rsi = 100 - (100 / (1 + rs_raw))
                curr_rsi = float(rsi.iloc[-1]) if len(rsi) >= 14 else 50.0
                if curr_rsi > 72:
                    return
                
                # ── [GUARD 2] 52주 고점 대비 괴리율 필터 ────────────────
                high_52w = float(close.tail(252).max()) if len(close) >= 252 else float(close.max())
                dist_from_high = (high_52w - curr) / high_52w * 100  # % below 52w high
                near_52w_breakout = (dist_from_high <= 5.0)
                
                # 1개월(약 21거래일) 수익률
                ret_1m = 0.0
                if len(close) >= 21:
                    ret_1m = (curr / float(close.iloc[-21]) - 1) * 100

                # 3개월(약 65거래일) 수익률
                ret_3m = 0.0
                if len(close) >= 65:
                    ret_3m = (curr / float(close.iloc[-65]) - 1) * 100
                elif len(close) >= 20:
                    ret_3m = (curr / float(close.iloc[0]) - 1) * 100
                else:
                    return
                
                # 6개월(약 130거래일) 수익률
                ret_6m = 0.0
                if len(close) >= 130:
                    ret_6m = (curr / float(close.iloc[-130]) - 1) * 100
                else:
                    ret_6m = ret_3m
                
                # 거래량 확인 (20일 평균 대비 현재 거래량)
                vol_ratio = 1.0
                if 'Volume' in df.columns and len(df) >= 20:
                    avg_vol = float(df['Volume'].iloc[-20:].mean())
                    curr_vol = float(df['Volume'].iloc[-1])
                    vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0
                    if vol_ratio < 0.5:
                        return
                
                # [v4.5.0 SOTA QUANT RS RANKING WITH EXACT SPY BENCHMARK]
                rs_score = ((ret_1m - spy_ret_1m) * 0.40 + 
                            (ret_3m - spy_ret_3m) * 0.35 + 
                            (ret_6m - spy_ret_6m) * 0.25 + 
                            (vol_ratio - 1.0) * 2.0)
                
                # [Hurst Fractal Bonus]
                try:
                    from hurst_fractal_regime import HurstFractalRegimeFilter
                    h_val = HurstFractalRegimeFilter.calculate_hurst(df['Close'])
                    if h_val >= 0.58:
                        rs_score += 3.0
                    elif h_val < 0.45:
                        rs_score -= 3.0
                except Exception:
                    pass

                # [보너스] 52주 고점 대비 5% 이내 신고가 돌파 종목에 +5.0 RS 모멘텀 보너스
                if dist_from_high <= 5.0:
                    rs_score += 5.0
                elif 10 <= dist_from_high <= 25:
                    rs_score += 2.0
                
                # SPY보다 못한 종목 제외
                if rs_score < -2.0:
                    return
                
                with _lock:
                    rs_scores.append((sym, rs_score, ret_3m, ret_6m))
                    
            except Exception as e:
                logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

        import sys
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        try:
            futures = {executor.submit(_compute_rs, sym): sym for sym in symbols_to_scan}
            concurrent.futures.wait(futures, timeout=20)
        finally:
            if sys.version_info >= (3, 9):
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=False)
        
        # RS 점수 기준 내림차순 정렬
        rs_scores.sort(key=lambda x: x[1], reverse=True)
        
        if rs_scores:
            top = rs_scores[:5]
            logger.info("[RS_ENGINE] Top RS stocks: " + 
                       " | ".join(f"{s}(RS:{r:.1f}, 3M:{m:.1f}%, 6M:{n:.1f}%)" 
                                  for s, r, m, n in top))
        
        return [s for s, *_ in rs_scores[:top_n]]

    # ==============================================
    # Screening Methods (KIS API 기반)
    # ==============================================
    
    def _gather_smart_money_candidates(self) -> List[str]:
        """
        [QUANT EMBEDDED] 스마트 머니 수급 스크리너 엔진 로컬 포팅 버전.
        - Russell 1000에서 거래량 급증 + 캔들 윗꼬리 필터 + EMA정배열 + 스퀴즈 충족 종목 검출.
        """
        import kis_data
        import concurrent.futures
        import threading
        import pandas as pd
        import numpy as np
        import config

        # SPY relative strength index 10d pct change
        spy_pct_10d = 0.0
        try:
            spy_df = kis_data.get_daily_ohlcv("SPY", days=20)
            if spy_df is not None and len(spy_df) >= 11:
                spy_pct_10d = ((float(spy_df['Close'].iloc[-1]) - float(spy_df['Close'].iloc[-11])) / float(spy_df['Close'].iloc[-11])) * 100
        except Exception as e:
            logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

        # Rolling Round-Robin scanning of the entire universe across multiple cycles to avoid KIS/Finnhub API 429
        global _GLOBAL_SCREENER_OFFSET
        all_symbols = list(BASE_UNIVERSE)
        total_count = len(all_symbols)
        max_cands = min(80, getattr(config, 'SCREENER_MAX_CANDIDATES', 75))
        
        start_idx = _GLOBAL_SCREENER_OFFSET % total_count if total_count > 0 else 0
        end_idx = start_idx + max_cands
        
        if end_idx > total_count:
            symbols_to_scan = all_symbols[start_idx:] + all_symbols[:(end_idx % total_count)]
        else:
            symbols_to_scan = all_symbols[start_idx:end_idx]
            
        _GLOBAL_SCREENER_OFFSET = (start_idx + max_cands) % total_count if total_count > 0 else 0
        self._screener_offset = _GLOBAL_SCREENER_OFFSET
        logger.info("📐 Screener Rolling Scan: offset {} to {}, scanning {} symbols out of {} total universe", 
                    start_idx, end_idx % total_count if end_idx > total_count else end_idx, len(symbols_to_scan), total_count)

        passed_candidates = []
        _lock = threading.Lock()

        def _scan_symbol_smart(sym: str):
            try:
                # 240 days required to compute 200 SMA and weekly indicators
                df = self._ohlcv_cache.get(sym)
                if df is None:
                    df = kis_data.get_daily_ohlcv(sym, days=240)
                    if df is not None:
                        with _lock:
                            self._ohlcv_cache[sym] = df
                if df is None or len(df) < 50:
                    return

                # 1. Historical data preparation
                prior_history = df.iloc[:-1]
                today_row = df.iloc[-1]
                
                # Prior average volume (20 trading days)
                prior_vol_20d = prior_history["Volume"].tail(20)
                avg_vol_20d = prior_vol_20d.mean()
                if avg_vol_20d == 0:
                    return
                    
                today_vol = float(today_row["Volume"])
                volume_ratio = today_vol / avg_vol_20d
                
                # Minimum volume ratio filter (Default 2.0x)
                if volume_ratio < 2.0:
                    return
                    
                today_close = float(today_row["Close"])
                today_open = float(today_row["Open"])
                today_high = float(today_row["High"])
                today_low = float(today_row["Low"])
                
                # Price check (minimum 2.0$, max 500$)
                if not (2.0 <= today_close <= 500.0):
                    return

                # Price Change (must be +1.5% to +15.0% to capture explosive breakout leaders)
                yesterday_close = float(prior_history["Close"].iloc[-1])
                pct_change = ((today_close - yesterday_close) / yesterday_close) * 100
                
                # Churning/Distribution Filter:
                # Reject if volume is high (>=3x) but price progress is flat (<1.5%)
                if volume_ratio >= 3.0 and pct_change < 1.5:
                    return

                if not (1.5 <= pct_change <= 15.0):
                    return

                # Transaction value check (min $3M)
                trans_value = today_close * today_vol
                if trans_value < 3000000:
                    return

                # Closing range (Close-to-High Ratio: >= 0.60, top 40% of bar)
                high_low_range = today_high - today_low
                closing_range = (today_close - today_low) / high_low_range if high_low_range != 0 else 0.5
                if closing_range < 0.60:
                    return

                # Faded Gap-Up Filter:
                # If gap-up > 3.0% but closed lower than open
                gap_pct = ((today_open - yesterday_close) / yesterday_close) * 100
                if gap_pct > 3.0 and today_close < today_open:
                    return

                # Relative Strength vs SPY (10-day):
                stock_close_10d = float(df["Close"].iloc[-11]) if len(df) >= 11 else float(df["Close"].iloc[0])
                stock_pct_10d = ((today_close - stock_close_10d) / stock_close_10d) * 100
                rs_10d = stock_pct_10d - spy_pct_10d
                if rs_10d < -5.0:
                    return

                # 2. Moving Average Calculations (5-EMA, 20-EMA, 200-SMA)
                full_close = df["Close"]
                ema5 = full_close.ewm(span=5, adjust=False).mean()
                ema20 = full_close.ewm(span=20, adjust=False).mean()
                sma200 = full_close.rolling(window=200).mean()
                
                today_ema5 = float(ema5.iloc[-1])
                today_ema20 = float(ema20.iloc[-1])
                today_sma200 = float(sma200.iloc[-1]) if len(sma200) >= 200 else today_ema20 * 0.9  # fallback

                # [Quant-Regime Tuning] Perfect Trend alignment constraint relaxed for Early Breakout Alpha
                # Traditional: today_ema5 > today_ema20 > today_sma200
                # Eased: Require perfect alignment OR active bull breakout (ema5 > ema20 AND close > sma200)
                is_aligned = today_ema5 > today_ema20 > today_sma200
                is_early_breakout = (today_ema5 > today_ema20) and (today_close > today_sma200)
                if not (is_aligned or is_early_breakout):
                    return
                
                # Close price relative to 20-EMA
                if today_close <= today_ema20:
                    return
                    
                dist_from_ema20 = ((today_close - today_ema20) / today_ema20) * 100
                if dist_from_ema20 > 12.0:  # [FIX] 5% -> 12%: 모멘텀이 강한 성장주는 EMA20 위 8~12%도 정상
                    return
                
                # 3. Consolidation Squeeze Volatility
                # [CRITICAL FIX] 1.8% 제한 삭제 → 성장주(NVDA, META 등) ATR 2~4% 정상 진동폭 허용
                # 구) 1.8% 제한 = 담배, 코카콜라, 유틸리티 자연선택 -> 폼프/잡주 주식만 5% 이상으로 차단
                prior_close = prior_history["Close"].tail(20)
                daily_returns = prior_close.pct_change().dropna()
                prior_volatility = float(daily_returns.std() * 100)
                if prior_volatility > 5.0:  # 극단적 포지/턌니주식만 제외, 일반 성장주 수용
                    return
                
                # 4. Breakouts & Crosses
                prior_high_20d = float(prior_history["High"].tail(20).max())
                is_breakout_20d = today_close > prior_high_20d
                
                # 5/20 EMA Golden Cross (within last 3 days)
                is_golden_cross = False
                for i in range(-1, -4, -1):
                    if i >= -len(ema5):
                        past_ema5 = ema5.iloc[i]
                        past_ema20 = ema20.iloc[i]
                        prev_ema5 = ema5.iloc[i-1] if i-1 >= -len(ema5) else past_ema5
                        prev_ema20 = ema20.iloc[i-1] if i-1 >= -len(ema20) else past_ema20
                        if past_ema5 > past_ema20 and prev_ema5 <= prev_ema20:
                            is_golden_cross = True
                            break

                # 5. Early Influx Scoring (100 points maximum)
                # A. Volume Breakout (30 pts)
                vol_pts = 0
                if 2.0 <= volume_ratio < 3.0:
                    vol_pts = 15 + (volume_ratio - 2.0) * 15
                elif 3.0 <= volume_ratio <= 6.0:
                    vol_pts = 30
                elif volume_ratio > 6.0:
                    vol_pts = max(20, 30 - (volume_ratio - 6.0) * 2)
                    
                # B. Price Sweet Spot (20 pts)
                price_pts = 0
                if 1.5 <= pct_change <= 5.0:
                    price_pts = 20
                elif 5.0 < pct_change <= 8.0:
                    price_pts = 20 - (pct_change - 5.0) * 2
                else:
                    price_pts = 10
                    
                # C. Squeeze Volatility (25 pts)
                squeeze_pts = 0
                if prior_volatility < 1.5:
                    squeeze_pts = 25
                elif 1.5 <= prior_volatility < 2.5:
                    squeeze_pts = 25 - (prior_volatility - 1.5) * 25
                    
                # D. Technical Setup (25 pts)
                tech_pts = 0
                if dist_from_ema20 <= 3.0:
                    tech_pts += 15
                elif 3.0 < dist_from_ema20 <= 8.0:
                    tech_pts += max(5, 15 - int(dist_from_ema20 - 3.0) * 2)
                else:
                    tech_pts += 3
                    
                breakout_pts = 0
                if is_golden_cross:
                    breakout_pts = 10
                elif is_breakout_20d:
                    breakout_pts = 5
                    
                tech_pts += breakout_pts
                tech_pts = min(25, tech_pts)
                
                total_score = vol_pts + price_pts + squeeze_pts + tech_pts
                
                # Minimum 70 points to pass as high confidence Smart Money target
                if total_score >= 70:
                    with _lock:
                        passed_candidates.append((sym, total_score))
            except Exception as e:
                logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

        # Concurrent scan using 8 threads (VM safe with 20s timeout and cancel_futures)
        import sys
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        try:
            futures = {executor.submit(_scan_symbol_smart, sym): sym for sym in symbols_to_scan}
            concurrent.futures.wait(futures, timeout=20)
        finally:
            if sys.version_info >= (3, 9):
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=False)
            
        passed_candidates.sort(key=lambda x: x[1], reverse=True)
        results = [x[0] for x in passed_candidates]
        return results

    def _gather_squeeze_candidates(self) -> List[str]:
        """
        BB Squeeze + SPY 상대강도 기반 후보 종목 수집 (병렬 처리 v2).
        '이미 올라간 종목'이 아닌 '아직 안 올라간 종목' 중 컨디션 좋은 것을 선별.
        """
        import kis_data
        from indicators import calculate_bb_squeeze, calculate_relative_strength
        import config
        import concurrent.futures
        import threading

        squeeze_scores = []  # (symbol, score)
        _lock = threading.Lock()

        # SPY 일봉 데이터 (상대강도 계산용)
        spy_close = None
        try:
            spy_df = kis_data.get_daily_ohlcv("SPY", days=30)
            if spy_df is not None and len(spy_df) >= 6:
                spy_close = spy_df['Close']
        except Exception as e:
            logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

        # 후보 풀: 핵심 주도주 우선 검사 + BASE_UNIVERSE 전체 셔플 (최대 85개 고속 스캔)
        import random
        prioritized_leads = [
            "NVDA", "PLTR", "MSFT", "AAPL", "AMZN", "META", "TSLA", "AVGO",
            "AMD", "SMH", "ARM", "MU", "CRWD", "VRT", "APP", "LLY", "ORCL",
            "NOW", "PANW", "MSTR", "COIN"
        ]
        all_symbols = list(BASE_UNIVERSE)
        # Sample 6 core leads to give 75+ slots to diverse universe candidates
        leads_sample = random.sample(prioritized_leads, min(6, len(prioritized_leads)))
        leads_in_universe = [s for s in leads_sample if s in all_symbols]
        rem = [s for s in all_symbols if s not in leads_in_universe]
        random.shuffle(rem)
        max_sqz = min(85, getattr(config, 'SCREENER_MAX_CANDIDATES', 80))
        candidates = (leads_in_universe + rem)[:max_sqz]

        def _scan_symbol(sym: str):
            """단일 종목 BB Squeeze 스캔 (스레드 워커)"""
            try:
                df = kis_data.get_daily_ohlcv(sym, days=120)  # 120d: squeeze + score 모두 활용
                if df is None or len(df) < 25:
                    return

                # 캐시에 저장 (scoring 단계에서 재사용 → 중복 API 호출 제거)
                with _lock:
                    self._ohlcv_cache[sym] = df

                # ── Dead-Money Volatility Filter ──
                # 변동성이 고갈되어 밴드가 수축된 가짜 스퀴즈(Dead Money) 사전 배제
                c = float(df['Close'].iloc[-1])
                if c > 0:
                    tr = pd.concat([
                        df['High'] - df['Low'],
                        (df['High'] - df['Close'].shift(1)).abs(),
                        (df['Low'] - df['Close'].shift(1)).abs()
                    ], axis=1).max(axis=1)
                    natr = (float(tr.tail(14).mean()) / c) * 100.0
                    if natr < 1.75 or natr > 6.5:
                        return

                # BB Squeeze 계산
                sq = calculate_bb_squeeze(
                    df,
                    lookback=config.SQUEEZE_LOOKBACK,
                    threshold=config.SQUEEZE_THRESHOLD
                )

                # 스퀴즈 상태가 아니면 스킵
                if not sq['is_squeezing']:
                    return

                score = 0

                # 스퀴즈 해제 시작 → 강한 진입 신호
                if sq['is_releasing']:
                    score += 40
                else:
                    score += 20  # 응축 중 (대기)

                # 방향이 UP이면 보너스
                if sq['direction'] == 'UP':
                    score += 15

                # 밴드폭 분위가 낮을수록 더 강한 스퀴즈 → 보너스
                score += int((1 - sq['bandwidth_pct']) * 20)

                # SPY 상대강도 (최근 5일)
                if spy_close is not None:
                    rs = calculate_relative_strength(df['Close'], spy_close, period=5)
                    if rs > 2.0:
                        score += 15   # SPY 대비 강세
                    elif rs > 0:
                        score += 7
                    elif rs < -3.0:
                        score -= 10   # 약세

                # 일봉 상승추세 확인 (SMA20 > SMA50)
                sma20 = df['Close'].rolling(20).mean().iloc[-1]
                sma50 = df['Close'].rolling(50).mean().iloc[-1] if len(df) >= 50 else sma20
                if sma20 > sma50:
                    score += 10

                # 현재 RSI 적정 범위 (30~65: 과매도/과매수 아닌 것)
                delta = df['Close'].diff()
                gain = delta.where(delta > 0, 0).rolling(14).mean()
                loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
                rs_val = gain / loss.replace(0, 1)
                rsi = float((100 - (100 / (1 + rs_val))).iloc[-1])
                if 30 <= rsi <= 65:
                    score += 10
                elif rsi > 75 or rsi < 20:
                    score -= 15  # 극단적 RSI → 제외

                with _lock:
                    squeeze_scores.append((sym, score))

            except Exception as e:
                logger.debug("Squeeze scan failed for {}: {}", sym, e)

        # 병렬 실행 (8 workers, 30s 타임아웃)
        import sys
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        try:
            futures = {executor.submit(_scan_symbol, sym): sym for sym in candidates}
            concurrent.futures.wait(futures, timeout=30)
        finally:
            if sys.version_info >= (3, 9):
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                executor.shutdown(wait=False)

        # 점수 높은 순 정렬
        squeeze_scores.sort(key=lambda x: x[1], reverse=True)

        result = [s[0] for s in squeeze_scores]
        if squeeze_scores:
            top5 = squeeze_scores[:5]
            logger.info("Squeeze candidates top5 (parallel scan {}): {}",
                        len(candidates), [(s, sc) for s, sc in top5])

        return result

    def _gather_multi_source_candidates(self) -> List[str]:
        """5개 KIS API 멀티소스 후보 수집 + 멀티소스 카운트"""
        self._multi_source_hits = {}
        
        def _add_from_source(items: List[Dict], source_name: str):
            for item in items:
                sym = item.get("symbol", "")
                if sym:
                    if sym not in self._multi_source_hits:
                        self._multi_source_hits[sym] = set()
                    self._multi_source_hits[sym].add(source_name)
        
        # Source 1: 거래량순위
        try:
            vol_rank = kis_data.get_volume_rank("NAS", min_price=5.0, top_n=50) # increased
            _add_from_source(vol_rank, "volume_rank")
            for ex in ["NYS", "AMS"]:
                extra = kis_data.get_volume_rank(ex, min_price=5.0, top_n=20) # increased
                _add_from_source(extra, "volume_rank")
        except Exception as e:
            logger.debug("Volume rank API error: {}", e)
        
        # Source 2: 가격급등
        try:
            surge = kis_data.get_price_surge("NAS", sort="1", top_n=30) # increased
            _add_from_source(surge, "price_surge")
        except Exception as e:
            logger.debug("Price surge API error: {}", e)
        
        # Source 3: 거래량급증
        try:
            vol_surge = kis_data.get_volume_surge("NAS", top_n=30) # increased
            _add_from_source(vol_surge, "volume_surge")
        except Exception as e:
            logger.debug("Volume surge API error: {}", e)
        
        # Source 4: 체결강도
        try:
            buy_str = kis_data.get_buy_strength_rank("NAS", top_n=30) # increased
            _add_from_source(buy_str, "buy_strength")
        except Exception as e:
            logger.debug("Buy strength API error: {}", e)
        
        # Source 5: 신고가
        try:
            new_highs = kis_data.get_new_highs_lows("NAS", sort="1", top_n=30) # increased
            _add_from_source(new_highs, "new_high")
        except Exception as e:
            logger.debug("New highs API error: {}", e)
        
        # 멀티소스 히트 카운팅 정렬 (많이 겹칠수록 높은 우선순위)
        ranked = sorted(
            self._multi_source_hits.items(),
            key=lambda x: len(x[1]),
            reverse=True
        )
        
        result = [sym for sym, sources in ranked]
        
        multi_hit = [(sym, len(src)) for sym, src in ranked if len(src) >= 2]
        if multi_hit:
            logger.info("Multi-source hits: {}", multi_hit[:10])
        
        return result


    def _screen_volume_surge(self) -> List[str]:
        """거래량 급증 종목 스크리닝 (5개 KIS API 멀티소스)"""
        try:
            candidates = self._gather_multi_source_candidates()
            
            # 1단계 가벼운 가격 필터 (페니 주식 제외)
            filtered = []
            for sym in candidates[:200]: # 검사 풀 엄청나게 확대
                try:
                    p_data = kis_data.get_current_price(sym)
                    if p_data and p_data.get("last", 0) > 3.0:
                        filtered.append(sym)
                except Exception:
                    continue
            
            # 부족할 경우 BASE_UNIVERSE에서 보충
            if len(filtered) < 20:
                more_candidates = [c for c in BASE_UNIVERSE if c not in filtered]
                filtered.extend(more_candidates[:30])
            
            if not filtered:
                logger.info("All APIs returned empty, using base universe")
                filtered = list(BASE_UNIVERSE[:40])
            
            return filtered[:100] # 2단계(OHLCV) 후보 최대 100개 전달
            
        except Exception as e:
            logger.error("Volume surge screen failed: {}", e)
            return list(BASE_UNIVERSE[:30])
    
    def _screen_squeeze_leaders(self) -> List[str]:
        """
        BB Squeeze 기반 모멘텀 스크리닝.
        스퀴즈 상태 or 해제 직후 종목을 우선 선별. 고점 진입 방지.
        """
        try:
            candidates = self._gather_squeeze_candidates()

            # 부족하면 BASE_UNIVERSE를 랜덤 셔플하여 보충 (항상 같은 fallback 방지)
            if len(candidates) < 5:
                import random
                extra = [c for c in BASE_UNIVERSE if c not in candidates]
                random.shuffle(extra)  # 매번 다른 순서 → 다양성
                candidates.extend(extra[:25])
                logger.info("Squeeze candidates insufficient ({}), adding shuffled fallback",
                            len(candidates))

            return candidates[:50]  # 상위 50개를 2단계 스코어링에 전달

        except Exception as e:
            logger.error("Squeeze screen failed: {}", e)
            import random
            shuffled = list(BASE_UNIVERSE)
            random.shuffle(shuffled)
            return shuffled[:30]  # fallback도 랜덤 — 항상 같은 30개 방지
    
    def _screen_breakout(self) -> List[str]:
        """브레이크아웃 후보 -- 최근 고가 돌파 근접 (병렬 처리 v2)"""
        import concurrent.futures
        import threading
        try:
            candidates = list(self._gather_multi_source_candidates()[:150]) + list(BASE_UNIVERSE)
            # 중복 제거, 최대 200개
            candidates = list(dict.fromkeys(candidates))[:200]
            breakout_stocks = []
            _lock = threading.Lock()

            def _check_breakout(symbol: str):
                try:
                    df = kis_data.get_daily_ohlcv(symbol, days=100)
                    if df is None or len(df) < 20:
                        return
                    current = float(df["Close"].iloc[-1])
                    high_period = float(df["High"].max())
                    if high_period > 0 and (current / high_period) >= 0.92:
                        with _lock:
                            breakout_stocks.append((symbol, current / high_period))
                except Exception as e:
                    logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

            import sys
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
            try:
                futures = {executor.submit(_check_breakout, sym): sym for sym in candidates}
                concurrent.futures.wait(futures, timeout=120)
            finally:
                if sys.version_info >= (3, 9):
                    executor.shutdown(wait=False, cancel_futures=True)
                else:
                    executor.shutdown(wait=False)

            breakout_stocks.sort(key=lambda x: x[1], reverse=True)
            return [s[0] for s in breakout_stocks[:30]]

        except Exception as e:
            logger.error("Breakout screen failed: {}", e)
            return list(BASE_UNIVERSE[:30])


    def _screen_defensive(self) -> List[str]:
        """방어주 스크리닝 — RISK_OFF 시 안정적 종목 (헬스케어, 필수소비재, 유틸리티 우량주)"""
        try:
            candidates = get_defensive_universe()
            
            # Filter by positive change or small drawdown
            safe_stocks = []
            for symbol in candidates[:40]: # 풀 확장
                try:
                    price = kis_data.get_current_price(symbol)
                    if price and price.get("last", 0) > 5:
                        # Prefer defensive stocks showing positive relative strength (green)
                        safe_stocks.append((symbol, price.get("rate", 0)))
                except Exception:
                    continue
            
            # Sort by highest relative strength first
            safe_stocks.sort(key=lambda x: x[1], reverse=True)
            return [s[0] for s in safe_stocks[:30]] # 전달 최대 30개
            
        except Exception as e:
            logger.error("Defensive screen failed: {}", e)
            return list(BASE_UNIVERSE[:20])

    def _screen_inverse(self) -> List[str]:
        """인버스 ETF 스크리닝 — 하락장에서 자동으로 숏 포지션 탐색"""
        try:
            from config import INVERSE_ETFS
            candidates = list(INVERSE_ETFS)
            inverse_stocks = []
            
            for symbol in candidates:
                try:
                    price = kis_data.get_current_price(symbol)
                    if price and price.get("last", 0) > 5:
                        # 모멘텀이 좋은 인버스 ETF 선호
                        inverse_stocks.append((symbol, price.get("rate", 0)))
                except Exception:
                    continue
            
            inverse_stocks.sort(key=lambda x: x[1], reverse=True)
            return [s[0] for s in inverse_stocks[:10]]
            
        except Exception as e:
            logger.error("Inverse screen failed: {}", e)
            return list(INVERSE_ETFS)[:5] if 'INVERSE_ETFS' in locals() else []
    
    def _screen_oversold(self) -> List[str]:
        """과매도 우량주 스크리닝 — RSI가 낮고 볼린저 밴드 하단에 위치한 종목 (병렬화 v2)"""
        import concurrent.futures
        import threading
        try:
            candidates = list(set(BASE_UNIVERSE + get_defensive_universe()))
            oversold_stocks = []
            _lock = threading.Lock()
            
            def _check_oversold(symbol: str):
                try:
                    df = kis_data.get_daily_ohlcv(symbol, days=30)
                    if df is None or len(df) < 14:
                        return
                    
                    close = df['Close']
                    current_price = float(close.iloc[-1])
                    
                    # RSI 14 계산
                    delta = close.diff()
                    gain = delta.where(delta > 0, 0).rolling(14).mean()
                    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
                    rs = gain / loss.replace(0, 1)
                    rsi = 100 - (100 / (1 + rs)).iloc[-1]
                    
                    # 볼린저 밴드 하단
                    sma20 = close.rolling(20).mean().iloc[-1]
                    std20 = close.rolling(20).std().iloc[-1]
                    lower_bb = sma20 - (2 * std20)
                    
                    # RSI < 35 이거나 현재가가 BB 하단 근처인 종목
                    if rsi < 35 or current_price <= lower_bb * 1.02:
                        # 과매도 강도 점수 (낮을수록 좋음)
                        oversold_score = rsi + (current_price / lower_bb if lower_bb > 0 else 1) * 10
                        with _lock:
                            oversold_stocks.append((symbol, oversold_score))
                except Exception as e:
                    logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

            import sys
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
            try:
                futures = {executor.submit(_check_oversold, sym): sym for sym in candidates[:100]}
                concurrent.futures.wait(futures, timeout=120)
            finally:
                if sys.version_info >= (3, 9):
                    executor.shutdown(wait=False, cancel_futures=True)
                else:
                    executor.shutdown(wait=False)
            
            # 점수가 낮은 순(더 과매도된 순)으로 정렬
            oversold_stocks.sort(key=lambda x: x[1])
            return [s[0] for s in oversold_stocks[:30]]
            
        except Exception as e:
            logger.error("Oversold screen failed: {}", e)
            return list(BASE_UNIVERSE[:20])

    # ==============================================
    # Scoring Methods (KIS API data)
    # ==============================================
    
    def _score_stock(self, symbol: str, mode: ScreenMode, preliminary: bool = False) -> Optional[StockScore]:
        """Calculate comprehensive score for a stock using KIS API data"""
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass
        try:
            import numpy as np
            # ✅ 캐시 우선 사용 — gather 단계에서 이미 다운로드한 데이터 재활용
            import kis_data
            if symbol in self._ohlcv_cache:
                hist = self._ohlcv_cache[symbol]
            else:
                hist = kis_data.download(symbol, period="6mo" if preliminary else "1y", progress=False)
                if hist is not None and not hist.empty and len(hist) >= 20:
                    self._ohlcv_cache[symbol] = hist
            
            if hist is None or hist.empty or len(hist) < 20:
                return None
            
            # ============================================================
            # 🔵 LIQUIDITY FILTER — 유동성 낮은 종목 및 페니주 원천 차단
            # - 주가 $12.0 미만 소형/페니주 배제 (스프레드 비율 과다, 작전주 및 희석 리스크 방지)
            # - 20일 평균 거래대금(Dollar Volume) $15M 미만 배제 (슬리피지 최소화 및 월가 대형 기관 수급 보장)
            # ============================================================
            last_close = float(hist['Close'].iloc[-1])
            avg_volume_20d = float(hist['Volume'].tail(20).mean())
            avg_dollar_volume_20d = last_close * avg_volume_20d
            
            if last_close < 12.0:
                logger.debug("LIQUIDITY_FILTER: {} price ${:.2f} < 12.0 — skipped", symbol, last_close)
                return None
                
            # [CAPITAL EFFICIENCY & SCALE-OUT GUARD]
            # 소액 포트폴리오($2k~$5k)에서 1주 단위 분할 익절(Scale-Out)을 보장하기 위해 주당 $380 초과 초고가주 배제
            # (1주만 사게 되면 50% 분할 익절이 물리적으로 불가능하므로, 2주 이상 매수 가능한 주가 종목 우선 배정)
            is_mega_tech = symbol in {"AAPL", "MSFT", "AMZN", "GOOGL", "GOOG", "NVDA", "META", "TSLA", "AVGO"}
            if last_close > 380.0 and not is_mega_tech:
                logger.debug("PRICE_CAP_FILTER: {} price ${:.2f} > $380 (prevents single-share lockup) — skipped", symbol, last_close)
                return None

            if avg_dollar_volume_20d < 15_000_000:
                logger.debug("LIQUIDITY_FILTER: {} avg dollar vol ${:.0f} < 15M — skipped",
                             symbol, avg_dollar_volume_20d)
                return None
            
            # ============================================================
            # ⚡ VOLATILITY SWEET-SPOT FILTER — 데드머니(변동성 고갈) & 과열 잡주 사전 배제
            # - 스윙 매매의 기대 수익률을 확보하기 위해 NATR(14) 및 HV20이 고갈된 종목(SLAB, KO 등) 배제.
            # - 시총 대형주(Apple, MSFT 등)는 1.55% 이상으로 통과 보장.
            # ============================================================
            try:
                c_series = hist['Close']
                tr_series = pd.concat([
                    hist['High'] - hist['Low'],
                    (hist['High'] - c_series.shift(1)).abs(),
                    (hist['Low'] - c_series.shift(1)).abs()
                ], axis=1).max(axis=1)
                atr14_val = float(tr_series.tail(14).mean())
                natr_val = (atr14_val / last_close) * 100.0 if last_close > 0 else 0.0

                log_ret_series = np.log(c_series / c_series.shift(1)).dropna()
                hv20_val = float(log_ret_series.tail(20).std() * np.sqrt(252) * 100.0) if len(log_ret_series) >= 20 else 25.0

                is_mega_sym = symbol in {"AAPL", "MSFT", "AMZN", "GOOGL", "GOOG", "NVDA", "META", "TSLA", "BRK.B", "LLY", "AVGO", "JPM", "V", "SPY", "QQQ", "IWM"}
                is_inv_sym = symbol in getattr(config, 'INVERSE_ETFS', set())

                min_natr_req = getattr(config, 'VOL_SWEETSPOT_MEGA_MIN_NATR', 1.55) if is_mega_sym else getattr(config, 'VOL_SWEETSPOT_NON_MEGA_MIN_NATR', 1.75)
                min_hv_req = getattr(config, 'VOL_SWEETSPOT_MEGA_MIN_HV20', 16.5) if is_mega_sym else getattr(config, 'VOL_SWEETSPOT_NON_MEGA_MIN_HV20', 17.5)
                max_natr_req = getattr(config, 'VOL_SWEETSPOT_INVERSE_MAX_NATR', 12.0) if is_inv_sym else getattr(config, 'VOL_SWEETSPOT_MAX_NATR', 6.5)

                if natr_val < min_natr_req or hv20_val < min_hv_req:
                    logger.debug("DEAD_MONEY_FILTER: {} NATR {:.2f}% < {:.2f}% or HV20 {:.1f}% < {:.1f}% — skipped",
                                 symbol, natr_val, min_natr_req, hv20_val, min_hv_req)
                    return None

                if natr_val > max_natr_req:
                    logger.debug("EXCESSIVE_VOLATILITY_FILTER: {} NATR {:.2f}% > {:.2f}% — skipped",
                                 symbol, natr_val, max_natr_req)
                    return None
            except Exception as _vol_flt_err:
                logger.debug("Volatility filter error for {}: {}", symbol, _vol_flt_err)
            
            # ============================================================
            # 📅 EARNINGS SHOCK SHIELD — 실적 발표 D-3일 이내 종목 100% 원천 배제
            # ============================================================
            try:
                from earnings_calendar import get_earnings_calendar
                e_info = get_earnings_calendar().check(symbol)
                # D-3일 이내 AVOID 및 CAUTION 종목까지 완벽 차단하여 어닝 쇼크 갭다운 지뢰 원천 방어
                if e_info.recommendation in ("AVOID", "CAUTION") or (0 <= e_info.days_until <= 3):
                    logger.info("🚫 [EARNINGS_SHOCK_SHIELD] {} earnings in {} days ({}) — skipped to protect capital",
                                symbol, e_info.days_until, e_info.earnings_date)
                    return None
            except Exception as e:
                logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)
            
            # ============================================================
            # 🏆 INSTITUTIONAL TREND TEMPLATE & 상투잡기/낙폭과대 원천 차단
            # ============================================================
            is_inv_sym = symbol in getattr(config, 'INVERSE_ETFS', set())
            if not is_inv_sym and len(hist) >= 50:
                c_hist = hist['Close']
                sma50_val = float(c_hist.tail(50).mean())
                sma20_val = float(c_hist.tail(20).mean()) if len(hist) >= 20 else sma50_val
                sma200_val = float(c_hist.tail(200).mean()) if len(hist) >= 200 else None
                
                # 1. Price > SMA50 (50일 이평선 아래 역배열 종목 원천 차단 — BBSI/ICLR 같은 하락주 방지)
                if last_close < sma50_val * 0.995:
                    logger.debug("TREND_TEMPLATE_FILTER: {} price ${:.2f} < SMA50 ${:.2f} — skipped",
                                 symbol, last_close, sma50_val)
                    return None
                
                # 2. SMA50 > SMA200 (200일선 데이터 있을 경우 장기 상승 국면 필수)
                if sma200_val and sma50_val < sma200_val * 0.98:
                    logger.debug("TREND_TEMPLATE_FILTER: {} SMA50 ${:.2f} < SMA200 ${:.2f} — skipped",
                                 symbol, sma50_val, sma200_val)
                    return None
                
                # 3. 52주 고점/저점 경계선 (신저가 잡주 및 낙폭과대 칼날 차단)
                high_52w = float(hist['High'].tail(252).max()) if len(hist) >= 252 else float(hist['High'].max())
                low_52w = float(hist['Low'].tail(252).min()) if len(hist) >= 252 else float(hist['Low'].min())
                if low_52w > 0 and last_close < low_52w * 1.20:
                    logger.debug("TREND_TEMPLATE_FILTER: {} price ${:.2f} < 20% above 52W low — skipped", symbol, last_close)
                    return None
                if high_52w > 0 and (high_52w - last_close) / high_52w > 0.22:
                    logger.debug("TREND_TEMPLATE_FILTER: {} price is > 22% below 52W high (falling knife) — skipped", symbol)
                    return None

                # 4. 🛡️ [상투잡기 원천 차단] 20일선 대비 과열 이격 종목 배제 (strategy.py +5.0%와 일관성 유지)
                if sma20_val > 0 and (last_close - sma20_val) / sma20_val > 0.055:
                    logger.debug("OVEREXTENSION_TOP_GUARD: {} +{:.1%} above SMA20 (chasing climax) — skipped",
                                 symbol, (last_close - sma20_val) / sma20_val)
                    return None

            # Build info dict from OHLCV data (proxy for yf.Ticker.info)
            avg_volume = float(hist['Volume'].mean())
            current_volume = float(hist['Volume'].iloc[-1])
            price_data = None
            if not preliminary:
                try:
                    price_data = kis_data.get_current_price(symbol)
                except Exception:
                    pass
            
            info = {
                'regularMarketPrice': last_close,
                'averageVolume': avg_volume,
                'volume': current_volume,
                'shortPercentOfFloat': 0,  # Not available from KIS
                'marketCap': last_close * avg_volume * 20,  # Rough estimate
            }
            if price_data:
                info['regularMarketPrice'] = price_data.get('last', last_close)
            
            details = {}
            
            # 1. Volume & Institutional Accumulation Score (25 pts)
            # Replaces high short-interest trap with real institutional volume accumulation
            short_score = self._calc_volume_accumulation_score(hist)
            details['accumulation_score'] = short_score
            
            # 2. Momentum Score (25 pts)
            momentum_score = self._calc_momentum_score(info, hist)
            avg_vol = info.get('averageVolume', 1)
            avg_vol_10d = info.get('volume', 0)  # Use current volume as proxy
            details['rel_volume'] = avg_vol_10d / max(avg_vol, 1)
            
            # 3. Institutional Score (20 pts) — proxy via volume/price stability
            inst_score = self._calc_institutional_score(info, hist)
            details['inst_own'] = 0  # Not available from KIS
            
            # 4. Options Activity Score (15 pts) — proxy via volume spike
            options_score = self._calc_options_score(info, hist)
            details['implied_vol'] = 0  # Not available from KIS
            
            # 5. Technical Score (15 pts)
            tech_score = self._calc_technical_score(hist)
            
            # 52-week high check (approximate from available data)
            current = hist['Close'].iloc[-1]
            high_period = hist['High'].max() if len(hist) > 0 else current
            near_high = (current / high_period) >= 0.95 if high_period > 0 else False
            details['dist_from_period_high'] = (high_period - current) / high_period if high_period > 0 else 0
            
            # Bonus for mode-specific attributes
            mode_bonus = self._calc_mode_bonus(mode, short_score, momentum_score, near_high)
            
            # ★ Multi-source bonus: 여러 API 랭킹에 동시 등장
            source_count = len(self._multi_source_hits.get(symbol, set()))
            if source_count >= 4:
                multi_bonus = 15
            elif source_count >= 3:
                multi_bonus = 10
            elif source_count >= 2:
                multi_bonus = 5
            else:
                multi_bonus = 0
            
            # ============================================================
            # ============================================================
            # 📰 NEWS SENTIMENT BONUS/PENALTY (Dynamic Event-Driven Filter)
            # ============================================================
            news_bonus = 0
            news_blacklist = False
            if not preliminary:
                try:
                    from news_analyzer import get_news_analyzer
                    news_result = get_news_analyzer().analyze(symbol)
                    if news_result.sentiment_score > 80:
                        news_bonus = 25  # Blockbuster news momentum (e.g. key contract or breakthrough)
                        logger.info("🔥 [NEWS_MOMENTUM_BONUS] {} blockbuster news sentiment ({:.1f})! Applying +25 bonus.", 
                                    symbol, news_result.sentiment_score)
                    elif news_result.sentiment_score > 50:
                        news_bonus = 10
                    elif news_result.sentiment_score < -70:
                        news_blacklist = True  # Catastrophic news shock (e.g. SEC probe, FDA fail, or fraud)
                    elif news_result.sentiment_score < -40:
                        news_bonus = -15
                except Exception as e:
                    logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)
            
            # ============================================================
            # 👔 INSIDER BUYING BONUS (+15) / SELLING PENALTY (-10)
            # ============================================================
            insider_bonus = 0
            if not preliminary:
                try:
                    from insider_tracker import get_insider_tracker
                    ins_result = get_insider_tracker().analyze(symbol)
                    if ins_result.insider_sentiment == "BUYING" and ins_result.insider_net_value > 500_000:
                        insider_bonus = 15
                    elif ins_result.insider_sentiment == "SELLING" and ins_result.insider_net_value < -2_000_000:
                        insider_bonus = -10
                except Exception as e:
                    logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)
            
            # ============================================================
            # 📈 52주 신고가 돌파 BONUS (+20) — 가장 강한 모멘텀 알파
            # 학술 연구: 52주 신고가 돌파 후 3개월 평균 +12% 추가 상승
            # ============================================================
            high52w_bonus = 0
            try:
                _52w_high_val = float(hist['High'].max()) if len(hist) > 0 else current
                _dist = (current - _52w_high_val) / _52w_high_val if _52w_high_val > 0 else -1
                if _dist >= 0:  # 신고가 돌파
                    high52w_bonus = 20
                    logger.debug("52W_HIGH: {} 신고가 돌파 +{:.1%}", symbol, _dist)
                elif _dist >= -0.02:  # 2% 이내
                    high52w_bonus = 10
                elif _dist >= -0.05:  # 5% 이내
                    high52w_bonus = 5
            except Exception as e:
                logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

            # ============================================================
            # 🚀 PEAD BONUS (+15) / PEAD PANIC PENALTY (-25) — 실적 서프라이즈 vs 미스
            # earnings_analyzer.analyze() 실제 API 사용
            # ============================================================
            pead_bonus = 0
            pead_blacklist = False
            if not preliminary:
                try:
                    from earnings_analyzer import get_earnings_analyzer
                    _ea2 = get_earnings_analyzer()
                    _er = _ea2.analyze(symbol)
                    if _er is not None:
                        if isinstance(_er, dict):
                            _beat2 = (_er.get('beat_surprise', 0) or _er.get('eps_surprise_pct', 0) or
                                      _er.get('surprise_pct', 0))
                            _days2 = _er.get('days_since_earnings', 99)
                            _shock2 = _er.get('has_earnings_shock', False)
                            _shock_reason2 = _er.get('earnings_shock_reason', '')
                        else:
                            # It is an EarningsSignal dataclass object!
                            _beat2 = getattr(_er, 'last_eps_surprise', 0.0)
                            _days2 = getattr(_er, 'days_since_earnings', 99)
                            _shock2 = getattr(_er, 'has_earnings_shock', False)
                            _shock_reason2 = getattr(_er, 'earnings_shock_reason', '')
                            
                        if _shock2:
                            pead_blacklist = True
                            logger.warning("🚨 [AI_EARNINGS_SHOCK_BLACKLIST] {} completely blacklisted due to Gemini AI earnings/guidance/management shock! Reason: {}",
                                           symbol, _shock_reason2)
                        elif _beat2 > 5 and _days2 <= 30:
                            pead_bonus = 15
                            logger.debug("PEAD_BONUS screener: {} EPS beat {:.0f}%", symbol, _beat2)
                        elif _beat2 < -15 and _days2 <= 30:
                            pead_blacklist = True  # Severe PEAD earnings crash blacklist
                            logger.warning("🚨 [PEAD_SHOCK_BLACKLIST] {} catastrophic recent earnings miss of {:.1f}%! Blacklisting stock.",
                                           symbol, _beat2)
                        elif _beat2 < -5 and _days2 <= 30:
                            pead_bonus = -25  # Severe penalty for recent earnings misses
                            logger.warning("🚨 [PEAD_PANIC_PENALTY] {} recent earnings miss of {:.1f}%! Applying -25 penalty.", 
                                           symbol, _beat2)
                except Exception as e:
                    logger.error("PEAD analyzer failed for {}: {}", symbol, e)

            # ============================================================
            # 🔄 [QUANT SECTOR ROTATION & REGIME COUPLING ENGINE]
            # 시장 국면(Regime)과 실시간 11대 섹터 자금 흐름에 100% 동적 연동:
            # - 강세장(BULL): 모멘텀 상위(OVERWEIGHT/EARLY_ACCEL) 선도 성장 섹터에 알파 가산점 (+25)
            # - 약세장(BEAR/PANIC): 고베타 기술주 과열 억제, 피난처 방어주(XLP/XLV/XLU/XLE 등) 상위 섹터에 방어 프리미엄 (+25)
            # - 시장 소외/자금 유출 섹터(UNDERWEIGHT): 국면 불문 강력 감점 (-25)
            # ============================================================
            sector_bonus = 0
            try:
                from sector_rotator import get_sector_rotator as _gsr
                _sr2 = _gsr()
                _sym_etf2 = _sr2.get_sector_for_stock(symbol)
                if _sym_etf2:
                    _rankings = _sr2.analyze()
                    _rec_map = {r.etf: r.recommendation for r in _rankings}
                    _rec = _rec_map.get(_sym_etf2, 'NEUTRAL')
                    
                    # 현재 매크로 시장 국면(Regime) 조회
                    _curr_regime = getattr(self, '_last_regime', '')
                    if not _curr_regime:
                        try:
                            from hidden_markov_regime import get_current_regime
                            _curr_regime = get_current_regime()
                        except Exception:
                            _curr_regime = "BULL_NORMAL"
                    
                    _is_bull = any(b in _curr_regime for b in ["BULL", "ACCEL", "RISK_ON"])
                    _is_bear = any(b in _curr_regime for b in ["BEAR", "PANIC", "CRASH", "HIGH_VOLATILITY"])
                    
                    # 1) 실시간 모멘텀 상위 선도 섹터 (Top 3 or Early Acceleration)
                    if _rec in ('OVERWEIGHT', 'EARLY_ACCELERATION'):
                        if _is_bull:
                            # 강세장: 시장을 견인하는 선도 주도 섹터에 최대 알파 보너스
                            sector_bonus = 25
                            logger.info("🚀 [REGIME_BULL_LEADER] {} in leading sector {} (+25 bonus)", symbol, _sym_etf2)
                        elif _is_bear:
                            # 약세장: 방어주(XLP, XLV, XLU) 과도한 쏠림 방지 (가산점 +10으로 균형 조절)
                            _defensive_etfs = {"XLP", "XLV", "XLU", "XLE", "XLRE"}
                            if _sym_etf2 in _defensive_etfs:
                                sector_bonus = 10
                                logger.info("🛡️ [REGIME_BEAR_DEFENDER] {} in defensive haven {} (+10 bonus)", symbol, _sym_etf2)
                            else:
                                sector_bonus = 5
                        else:
                            sector_bonus = 15
                            
                    # 2) 실시간 자금 유출/모멘텀 하위 섹터 (Bottom 3)
                    elif _rec == 'UNDERWEIGHT':
                        sector_bonus = -25
                        logger.info("📉 [SECTOR_UNDERWEIGHT_PENALTY] {} in lagging sector {} (-25 penalty)", symbol, _sym_etf2)
                    else:
                        sector_bonus = 0
            except Exception as e:
                logger.warning("⚠️ [screener.py] Fallback triggered: {}", e)

            # Theme Radar Bonus (테마 레이더 1등주 우선순위 강제)
            theme_radar_bonus = 0
            try:
                from theme_radar_adapter import ThemeRadarAdapter
                adapter = ThemeRadarAdapter()
                recs = adapter.get_recommendations()
                if symbol in recs:
                    # 탑픽 추천 종목이면 가중치 부여 (Leader Pick = +25, Setup Pick = +15)
                    pick_str = str(recs[symbol].get("pick_type", "")).upper()
                    theme_radar_bonus = 25 if "LEADER" in pick_str else 15
                    logger.info("🎯 [THEME_RADAR_BONUS] {} is a Theme Radar {}! Bonus: +{}", 
                                symbol, recs[symbol]["pick_type"], theme_radar_bonus)
            except Exception as tr_err:
                logger.debug("Failed to calculate Theme Radar bonus for {}: {}", symbol, tr_err)

            # ── [CRITICAL FIX] Dynamic Relative Strength (RS) Engine vs SPY & QQQ ──
            # - 시장(SPY 및 QQQ)을 이기지 못하는 소외주/침체주(BEN, DX 등)는 원천 차단!
            # - Jegadeesh-Titman & William O'Neil 핵심 원칙: 시장 주도주(Market Leaders)만 매수
            rs_bonus = 0
            is_severe_laggard = False
            try:
                # Load SPY and QQQ data from cache
                spy_df = self._ohlcv_cache.get("SPY")
                if spy_df is None:
                    spy_df = kis_data.get_daily_ohlcv("SPY", days=135)
                    if spy_df is not None:
                        self._ohlcv_cache["SPY"] = spy_df

                qqq_df = self._ohlcv_cache.get("QQQ")
                if qqq_df is None:
                    qqq_df = kis_data.get_daily_ohlcv("QQQ", days=135)
                    if qqq_df is not None:
                        self._ohlcv_cache["QQQ"] = qqq_df

                if spy_df is not None and len(spy_df) >= 65 and len(hist) >= 65:
                    spy_close = spy_df['Close'].values
                    spy_ret_3m = (float(spy_close[-1]) / float(spy_close[-65]) - 1) * 100
                    spy_ret_6m = (float(spy_close[-1]) / float(spy_close[0]) - 1) * 100 if len(spy_close) >= 130 else spy_ret_3m

                    close = hist['Close'].values
                    curr = float(close[-1])
                    ret_3m = (curr / float(close[-65]) - 1) * 100
                    ret_6m = (curr / float(close[0]) - 1) * 100 if len(close) >= 130 else ret_3m

                    rs_spy = (ret_3m - spy_ret_3m) * 0.6 + (ret_6m - spy_ret_6m) * 0.4

                    rs_qqq = rs_spy
                    if qqq_df is not None and len(qqq_df) >= 65:
                        qqq_close = qqq_df['Close'].values
                        qqq_ret_3m = (float(qqq_close[-1]) / float(qqq_close[-65]) - 1) * 100
                        qqq_ret_6m = (float(qqq_close[-1]) / float(qqq_close[0]) - 1) * 100 if len(qqq_close) >= 130 else qqq_ret_3m
                        rs_qqq = (ret_3m - qqq_ret_3m) * 0.6 + (ret_6m - qqq_ret_6m) * 0.4

                    # SPY와 QQQ의 가중 평균 상대강도로 종합 판단 (단일 지수 왜곡 방지)
                    rs_val = (rs_spy + rs_qqq) / 2.0

                    if rs_val > 15:
                        rs_bonus = 25  # Alpha market leader (폭발적 주도주)
                        logger.info("🔥 [RS_ALPHA_LEADER] {} outperforms Market by +{:.1f}%! Applying +25 bonus.", symbol, rs_val)
                    elif rs_val > 5:
                        rs_bonus = 15  # Solid leader
                        logger.info("📈 [RS_BONUS] {} outperforms Market by +{:.1f}%! Applying +15 bonus.", symbol, rs_val)
                    elif rs_val >= -10:
                        rs_bonus = 0   # 시장과 유사한 정상 건강한 조정/횡보 (-10% ~ +5%)
                        logger.debug("RS_IN_LINE: {} in line with Market ({:.1f}%)", symbol, rs_val)
                    elif rs_val >= -20:
                        rs_bonus = -15  # 완만한 언더퍼폼
                        logger.info("⚠️ [RS_PENALTY] {} moderately lags Market by {:.1f}%.", symbol, rs_val)
                    else:
                        rs_bonus = -35  # 시장 대비 -20% 이상 심각한 역배열 붕괴 종목만 차단
                        is_severe_laggard = True
                        logger.info("🚨 [RS_LAGGARD_VETO] {} severely lags Market by {:.1f}%! Capping score & vetting out.", symbol, rs_val)
            except Exception as e:
                logger.debug("Failed to calculate RS benchmark for {}: {}", symbol, e)

            # ============================================================
            # 📐 5대 필라 정밀 결합 및 점수 연속 정규화 (Continuous Asymptotic Scaling)
            # ============================================================
            base_score = short_score + momentum_score + inst_score + options_score + tech_score
            bonus_sum = (mode_bonus + multi_bonus + news_bonus + insider_bonus +
                         high52w_bonus + pead_bonus + sector_bonus + theme_radar_bonus + rs_bonus)

            # Raw Combined Score (Base factors 65% weight, bonuses 35% weight)
            raw_total = float(base_score) * 0.65 + float(bonus_sum) * 0.35
            total = float(np.clip(raw_total, 0.0, 95.0))

            # 시장(SPY/QQQ) 대비 심각한 언더퍼폼 종목은 점수를 30점 이하로 강제 캡 (스크리너 통과 원천 차단)
            if is_severe_laggard:
                total = min(total, 30.0)
            
            # Apply absolute News-Shock Blacklist & PEAD Shock Blacklist
            if news_blacklist or pead_blacklist:
                total = 0.0
                logger.warning("🚨 [BLACKLIST_FILTER] {} completely blacklisted (news_blacklist: {}, pead_blacklist: {})!",
                               symbol, news_blacklist, pead_blacklist)
            
            return StockScore(
                symbol=symbol,
                total_score=int(round(total)),
                short_squeeze_score=short_score,
                momentum_score=momentum_score,
                institutional_score=inst_score,
                options_score=options_score,
                technical_score=tech_score,
                near_52w_high=near_high,
                details=details
            )
            
        except Exception as e:
            logger.debug("Score calculation failed for {}: {}", symbol, e)
            return None
    
    def _calc_volume_accumulation_score(self, hist: pd.DataFrame) -> int:
        """Volume & Institutional Accumulation Score (0-25 pts)
        Measures real institutional buying pressure:
        1. Up-Day vs Down-Day Volume Ratio (15 pts max)
        2. Wyckoff Low-Volume Pullback Dry-Up (10 pts max)
        Avoids high short-interest traps (dying/distressed companies)."""
        if len(hist) < 20:
            return 10
        try:
            import numpy as np
            recent = hist.tail(20)
            up_days = recent[recent['Close'] >= recent['Open']]
            down_days = recent[recent['Close'] < recent['Open']]
            
            up_vol = float(up_days['Volume'].sum()) if not up_days.empty else 0.0
            down_vol = float(down_days['Volume'].sum()) if not down_days.empty else 1.0
            
            vol_ratio = up_vol / max(1.0, down_vol)
            # Center at 1.0 (neutral = 8 pts, 1.6x = 15 pts, 0.6x = 2 pts)
            acc_pts = float(7.0 * np.tanh((vol_ratio - 1.0) / 0.40)) + 8.0
            
            # Pullback volume dry-up bonus: if stock pulled back on low volume, supply is exhausted
            close = hist['Close'].values
            volume = hist['Volume'].values
            dry_up_pts = 0.0
            if len(close) >= 5 and close[-1] <= close[-2]:
                avg_vol = float(np.mean(volume[-20:-1])) if len(volume) >= 20 else float(volume[-1])
                if volume[-1] < avg_vol * 0.70:
                    dry_up_pts = 8.0
                elif volume[-1] < avg_vol * 0.85:
                    dry_up_pts = 4.0
            else:
                # If advancing on above-average volume
                avg_vol = float(np.mean(volume[-20:-1])) if len(volume) >= 20 else float(volume[-1])
                if volume[-1] > avg_vol * 1.2:
                    dry_up_pts = 6.0
                    
            total = acc_pts + dry_up_pts
            return int(np.clip(total, 0, 25))
        except Exception:
            return 10
    
    def _calc_short_squeeze_score(self, info: dict, symbol: str = "") -> int:
        """Deprecated compatibility shim: forwards to volume accumulation score"""
        return 0
    
    def _calc_momentum_score(self, info: dict, hist: pd.DataFrame) -> int:
        """Continuous Swing Momentum Score (0-25)
        Rewards Relative Strength (RS), Trend Alignment, and continuous return velocity via tanh."""
        if len(hist) < 50:
            return 0
            
        import numpy as np
        close = hist['Close']
        current = float(close.iloc[-1])
        
        # 1. Continuous Structural Uptrend: Distance from SMA50 (15 pts max)
        sma20 = float(close.rolling(20).mean().iloc[-1])
        sma50 = float(close.rolling(50).mean().iloc[-1])
        trend_dist = (current - sma50) / sma50 if sma50 > 0 else 0.0
        trend_score = float(12.0 * np.tanh(trend_dist / 0.05))
        
        # SMA20 slope acceleration (3 pts)
        sma20_prev = float(close.rolling(20).mean().iloc[-5])
        slope_score = float(3.0 * np.tanh(((sma20 - sma20_prev) / sma20_prev) / 0.02)) if sma20_prev > 0 else 0.0
        
        # 2. Medium-term momentum (20-day vs 50-day return via tanh) (10 pts max)
        ret_20d = (current / float(close.iloc[-20])) - 1.0 if len(close) >= 20 else 0.0
        ret_50d = (current / float(close.iloc[-50])) - 1.0 if len(close) >= 50 else 0.0
        mom_score = float(10.0 * np.tanh((ret_20d * 0.6 + ret_50d * 0.4) / 0.08))
        
        total_mom = max(0.0, trend_score + slope_score + mom_score)
        return int(np.clip(total_mom, 0, 25))
    
    def _calc_institutional_score(self, info: dict, hist: pd.DataFrame) -> int:
        """Continuous Institutional Accumulation Ratio Score (0-20)
        Calculates continuous tanh curve based on UP-day vs DOWN-day volume concentration."""
        if len(hist) < 20:
            return 5
            
        import numpy as np
        recent = hist.tail(20)
        up_days = recent[recent['Close'] > recent['Open']]
        down_days = recent[recent['Close'] < recent['Open']]
        
        avg_up_vol = float(up_days['Volume'].mean()) if not up_days.empty else 0.0
        avg_down_vol = float(down_days['Volume'].mean()) if not down_days.empty else 1.0
        
        if avg_down_vol > 0:
            acc_ratio = avg_up_vol / avg_down_vol
            # Continuous tanh curve centered at 1.0 (neutral): 10 pts baseline + 10 * tanh((acc_ratio - 1.0)/0.40)
            score = 10.0 + float(10.0 * np.tanh((acc_ratio - 1.0) / 0.40))
            return int(np.clip(score, 0, 20))
            
        return 10
    
    def _calc_options_score(self, info: dict, hist: pd.DataFrame) -> int:
        """Continuous Volatility Contraction Pattern (VCP) Score (0-15)
        Calculates continuous tightening of Bollinger Band width before breakout."""
        if len(hist) < 20:
            return 0
            
        import numpy as np
        close = hist['Close']
        current = float(close.iloc[-1])
        
        # Only award VCP score if stock is in structural Stage 2 uptrend (> 50-day SMA)
        if len(hist) >= 50:
            sma50 = float(close.rolling(50).mean().iloc[-1])
            if current < sma50:
                return 0
                
        sma20 = float(close.rolling(20).mean().iloc[-1])
        std20 = float(close.rolling(20).std().iloc[-1])
        
        if sma20 > 0 and std20 > 0:
            bb_width = (4.0 * std20) / sma20
            # Continuous contraction formula: 15 * max(0, 1.0 - (bb_width / 0.16))
            score = float(15.0 * np.clip(1.0 - (bb_width / 0.16), 0.0, 1.0))
            return int(np.clip(score, 0, 15))
            
        return 0
    
    def _calc_technical_score(self, hist: pd.DataFrame) -> int:
        """Continuous Technical Setup Score (0-15)
        Combines continuous RSI momentum curve and volume expansion ratio."""
        if len(hist) < 20:
            return 0
        
        import numpy as np
        close = hist['Close']
        current = float(close.iloc[-1])
        
        # 1. Price above 20-day SMA (5 pts max via continuous tanh)
        sma_20 = float(close.rolling(20).mean().iloc[-1])
        dist_20 = (current - sma_20) / sma_20 if sma_20 > 0 else 0.0
        sma_score = float(5.0 * np.tanh(dist_20 / 0.03)) if dist_20 > 0 else 0.0
        
        # 2. Continuous RSI Momentum Curve (40-68 sweet spot) (5 pts max)
        delta = close.diff()
        gain = delta.where(delta > 0, 0).rolling(14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
        rs = gain / loss.replace(0, 1)
        rsi = float((100 - (100 / (1 + rs))).iloc[-1])
        
        if 40.0 <= rsi <= 68.0:
            rsi_score = float(5.0 * np.sin(((rsi - 40.0) / 28.0) * np.pi))
        elif rsi < 32.0:
            rsi_score = float(4.0 * (32.0 - rsi) / 12.0)
        else:
            rsi_score = 0.0
        
        # 3. Continuous Volume Expansion (5 pts max)
        vol_sma_5 = float(hist['Volume'].rolling(5).mean().iloc[-1])
        vol_sma_20 = float(hist['Volume'].rolling(20).mean().iloc[-1])
        vol_ratio = (vol_sma_5 / vol_sma_20) if vol_sma_20 > 0 else 1.0
        vol_score = float(5.0 * np.tanh((vol_ratio - 1.0) / 0.30)) if vol_ratio > 1.0 else 0.0
        
        total_tech = max(0.0, sma_score + rsi_score + vol_score)
        return int(np.clip(total_tech, 0, 15))
    
    def _calc_mode_bonus(self, mode: ScreenMode, short_score: int, 
                         momentum_score: int, near_high: bool) -> int:
        """Bonus points based on screening mode"""
        if mode == ScreenMode.SHORT_SQUEEZE and short_score >= 15:
            return 10
        elif mode == ScreenMode.MOMENTUM and momentum_score >= 15:
            return 10
        elif mode == ScreenMode.BREAKOUT and near_high:
            return 10
        return 0


# Global instance
_screener = None

def get_screener() -> DynamicScreener:
    global _screener
    if _screener is None:
        _screener = DynamicScreener()
    return _screener


if __name__ == "__main__":
    import sys
    logger.remove()
    logger.add(sys.stderr, level="INFO", colorize=True,
               format="<green>{time:HH:mm:ss}</green> | <level>{message}</level>")
    
    print("Testing KIS-Native Screener...")
    
    screener = DynamicScreener()
    result = screener.screen(MarketRegime.RISK_ON, use_short_squeeze=True)
    
    print(f"\nMode: {result.mode.value}")
    print(f"Regime: {result.regime.value}")
    print(f"Found: {len(result.tickers)} stocks")
    
    print("\n" + "="*60)
    for score in result.scores:
        print(f"{score.symbol}: {score.total_score}/100")
        print(f"  Short: {score.short_squeeze_score}, Mom: {score.momentum_score}")
        print(f"  Inst: {score.institutional_score}, Opt: {score.options_score}")
        print(f"  Tech: {score.technical_score}, Near High: {score.near_52w_high}")
        print()
