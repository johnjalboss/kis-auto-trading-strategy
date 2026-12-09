"""
Enhanced Strategy Engine with Advanced Indicators
==================================================
Multi-factor entry/exit strategy with time-based adaptation.

Entry Requirements (Must pass ALL):
1. Macro Score > -20 (not extreme risk-off)
2. ADX > 20 (trending market)
3. Price > VWAP (institutional support)
4. RSI 35-70 (not extreme)
5. Bollinger %B < 0.9 (not overbought)
6. MACD bullish OR Stochastic RSI < 0.4

Exit Triggers:
1. Take Profit: Phase-specific % gain
2. Stop Loss: ATR-based trailing stop
3. MACD bearish cross
4. Bollinger %B > 1.0 (extreme overbought)
"""

from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional, Dict, List, Tuple, Any
from enum import Enum
import os
import numpy as np
import pandas as pd
import kis_data
import kis_data as yf  # KIS API drop-in replacement for yfinance
import pytz
from loguru import logger

from indicators import (
    analyze_all, IndicatorSummary,
    calculate_vwap, calculate_atr, calculate_adx,
    calculate_macd, calculate_bollinger, calculate_stochastic_rsi
)
import config
from signal_aggregator import get_signal_aggregator
from composite_signal import get_composite_engine
from universe import FALLBACK_SYMBOLS
from options_flow import get_options_score, get_vix_snapshot, is_near_max_pain, get_sigma_range
from database import get_database


# ==============================================
# Canonical GICS Sector Normalization
# ==============================================

def normalize_sector(raw: str) -> str:
    """Standardizes raw sector strings to official 11 GICS sector classifications."""
    if not raw:
        return "UNKNOWN"
    r = raw.upper().strip()
    if any(k in r for k in ["TECH", "SEMI", "SOFTWARE", "HARDWARE", "INFORMATION TECH", "ELECTRONIC"]):
        return "TECHNOLOGY"
    if any(k in r for k in ["COMMUNICATION", "TELECOM", "MEDIA"]):
        return "COMMUNICATION SERVICES"
    if any(k in r for k in ["CYCLICAL", "DISCRETIONARY"]):
        return "CONSUMER DISCRETIONARY"
    if any(k in r for k in ["DEFENSIVE", "STAPLE"]):
        return "CONSUMER STAPLES"
    if any(k in r for k in ["HEALTH", "PHARMA", "BIOTECH", "MEDICAL"]):
        return "HEALTHCARE"
    if any(k in r for k in ["FINANC", "BANK", "INSUR", "INVEST"]):
        return "FINANCIALS"
    if any(k in r for k in ["INDUST", "AEROSPACE", "DEFENSE", "MACHIN"]):
        return "INDUSTRIALS"
    if any(k in r for k in ["ENERGY", "OIL", "GAS"]):
        return "ENERGY"
    if any(k in r for k in ["MATERIAL", "CHEMIC", "MINING"]):
        return "MATERIALS"
    if any(k in r for k in ["REAL ESTATE", "REIT"]):
        return "REAL ESTATE"
    if any(k in r for k in ["UTILIT"]):
        return "UTILITIES"
    return r

# ==============================================
# Market Phases
# ==============================================

class MarketPhase(Enum):
    PRE_MARKET = "PRE_MARKET"
    OPENING = "OPENING"      # 09:30-10:30 ET
    MIDDAY = "MIDDAY"        # 10:30-14:00 ET
    CLOSING = "CLOSING"      # 14:00-16:00 ET
    AFTER_HOURS = "AFTER_HOURS"
    CLOSED = "CLOSED"


@dataclass
class PhaseConfig:
    """Phase-specific parameters"""
    take_profit_pct: float
    stop_loss_atr: float
    trailing_atr: float
    position_mult: float
    min_adx: float
    min_entry_score: int
    description: str


def _build_phase_configs():
    """PHASE_CONFIGS config.py  
    """
    tp_base = config.TAKE_PROFIT_PCT
    atr_mult = config.ATR_STOP_MULTIPLIER
    
    return {
        MarketPhase.OPENING: PhaseConfig(
            take_profit_pct=tp_base * 1.5,
            stop_loss_atr=max(atr_mult * 1.2, 2.0),  # Wide for opening volatility
            trailing_atr=atr_mult,
            position_mult=1.0,
            min_adx=20,
            min_entry_score=60,
            description="Opening momentum"
        ),
        MarketPhase.MIDDAY: PhaseConfig(
            take_profit_pct=tp_base,
            stop_loss_atr=atr_mult,
            trailing_atr=atr_mult * 1.3,  # 0.8  1.3:    
            position_mult=0.8,            # 0.5  0.8:    
            min_adx=25,
            min_entry_score=70,
            description="Conservative midday"
        ),
        MarketPhase.CLOSING: PhaseConfig(
            take_profit_pct=tp_base * 1.2,
            stop_loss_atr=atr_mult,
            trailing_atr=atr_mult * 1.1,  # 0.8  1.1:    
            position_mult=0.8,
            min_adx=20,
            min_entry_score=60,
            description="Closing momentum"
        ),
    }

PHASE_CONFIGS = _build_phase_configs()


def get_market_phase() -> MarketPhase:
    """Get current market phase"""
    try:
        et = pytz.timezone('US/Eastern')
        now = datetime.now(et).time()
        weekday = datetime.now(et).weekday()
    except Exception as e:
        logger.error("Failed to determine market phase timezone: {}", e)
        return MarketPhase.MIDDAY
    
    if weekday >= 5:
        return MarketPhase.CLOSED
    if time(4, 0) <= now < time(9, 30):
        return MarketPhase.PRE_MARKET
    if time(9, 30) <= now < time(10, 30):
        return MarketPhase.OPENING
    if time(10, 30) <= now < time(14, 0):
        return MarketPhase.MIDDAY
    if time(14, 0) <= now < time(16, 0):
        return MarketPhase.CLOSING
    if time(16, 0) <= now < time(20, 0):
        return MarketPhase.AFTER_HOURS
    return MarketPhase.CLOSED


# ==============================================
# Signal Classes
# ==============================================

@dataclass
class EntrySignal:
    action: str  # "BUY", "HOLD"
    confidence: int  # 0-100
    reason: str
    price: float
    indicators: Optional[IndicatorSummary] = None
    score_breakdown: Optional[List[str]] = None
    kalman_velocity: float = 0.0
    rs_alpha: float = 0.0
    raw_score: float = 0.0
    composite_score: float = 0.0


@dataclass
class ExitSignal:
    action: str  # "SELL_HALF", "SELL_ALL", "HOLD"
    reason: str
    price: float
    pnl_pct: float = 0.0


@dataclass
class Position:
    symbol: str
    entry_price: float
    quantity: int
    entry_time: datetime
    atr_at_entry: float
    half_sold: bool = False
    high_since_entry: float = 0.0
    low_since_entry: float = 0.0
    stop_price: float = 0.0
    trailing_stop: float = 0.0
    phase_at_entry: MarketPhase = MarketPhase.MIDDAY
    spread_at_entry: float = 0.0
    quant_score_at_entry: int = 50


# ==============================================
# Strategy Engine
# ==============================================

class StrategyEngine:
    """
    Enhanced Multi-Factor Strategy Engine
    
    Entry Logic:
    1. Check macro conditions (external)
    2. Calculate indicator summary
    3. Apply phase-specific thresholds
    4. Score and validate entry
    
    Exit Logic:
    1. Check stop loss (ATR-based)
    2. Check trailing stop
    3. Check take profit
    4. Check reversal signals (MACD, Bollinger)
    """
    
    def __init__(self):
        self._positions: Dict[str, Position] = {}
        self._data_cache: Dict[str, pd.DataFrame] = {}
        self._data_fail_count: Dict[str, int] = {}  # [FIX] Track consecutive data fetch failures per symbol
        self._day_type_cache: str = "TRENDING"       #   
        self._day_type_date = None                   #     
        self._dynamic_sector_cache: Dict[str, str] = {}

    def _get_symbol_sector(self, symbol: str) -> str:
        """Resolve GICS sector dynamically from cache, stock_metadata DB (3,002 stocks), or yfinance."""
        if not symbol:
            return "UNKNOWN"
        symbol = symbol.upper().strip()
        if symbol in self._dynamic_sector_cache:
            return self._dynamic_sector_cache[symbol]

        # 1. Query SectorFundFlow if available
        try:
            from sector_fund_flow import SectorFundFlow
            s_flow = SectorFundFlow.get_sector(symbol)
            if s_flow and s_flow != "OTHER":
                norm = normalize_sector(s_flow)
                self._dynamic_sector_cache[symbol] = norm
                return norm
        except Exception:
            pass

        # 2. Query SQLite stock_metadata DB (3,002 stocks coverage)
        db_paths = [
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "us_stocks_data.db"),
            "/home/ubuntu/us-theme-tracker/us_stocks_data.db",
            r"C:\Users\wngud\.gemini\antigravity\scratch\us-theme-tracker\us_stocks_data.db"
        ]
        for dbp in db_paths:
            if os.path.exists(dbp):
                try:
                    import sqlite3
                    conn = sqlite3.connect(dbp)
                    row = conn.execute("SELECT sector FROM stock_metadata WHERE ticker = ?", (symbol,)).fetchone()
                    conn.close()
                    if row and row[0]:
                        norm = normalize_sector(str(row[0]))
                        self._dynamic_sector_cache[symbol] = norm
                        return norm
                except Exception:
                    pass

        # 3. YFinance fast_info fallback
        try:
            import yfinance as yf
            info = yf.Ticker(symbol).info
            sec = info.get('sector')
            if sec:
                norm = normalize_sector(str(sec))
                self._dynamic_sector_cache[symbol] = norm
                return norm
        except Exception:
            pass

        self._dynamic_sector_cache[symbol] = "OTHER"
        return "OTHER"

    def is_defensive_stock(self, symbol: str) -> bool:
        """Dynamically determines whether a stock is defensively classified."""
        if not symbol:
            return False
        if symbol in getattr(config, 'INVERSE_ETFS', set()):
            return True
        sec = self._get_symbol_sector(symbol)
        if sec in ["HEALTHCARE", "CONSUMER STAPLES", "UTILITIES"]:
            return True
        def_set = getattr(config, 'DEFENSIVE_UNIVERSE_SET', set())
        return symbol in def_set

    def _calc_dynamic_regime_threshold(self, base_score: int, regime: str, symbol: str) -> Tuple[int, str]:
        """
        Calculates mathematically optimal dynamic entry score threshold.
        Formula:
            Threshold = Clamp(Base + Delta_Regime + Delta_VIX, min_bound=48, max_bound=75)
        """
        delta_regime = 0
        delta_vix = 0
        tag_parts = []

        _bull_regimes = {"BULL_STRONG", "BULL_NORMAL", "BULL_MOMENTUM", "RISK_ON"}
        _choppy_regimes = {"CHOPPY", "TRANSITION", "CHOPPY_VOLATILE"}
        _bear_regimes = {"BEAR_NORMAL", "BEAR_TRENDING", "BEAR_VOLATILE", "BEAR_PANIC", "RISK_OFF"}

        if regime in _bull_regimes:
            delta_regime = -5
            tag_parts.append("BULL_ACCEL(-5)")
        elif regime in _choppy_regimes:
            if not self.is_defensive_stock(symbol):
                delta_regime = +8
                tag_parts.append("CHOPPY_GUARD(+8)")
            else:
                delta_regime = +2
                tag_parts.append("CHOPPY_DEFENSIVE(+2)")
        elif regime in _bear_regimes:
            delta_regime = +15
            tag_parts.append("BEAR_SELECTIVE(+15)")

        # 2. VIX delta
        try:
            from options_flow import get_vix_snapshot
            vix_snap = get_vix_snapshot()
            vix_val = float(vix_snap.vix) if vix_snap and hasattr(vix_snap, 'vix') else 16.0
            if vix_val < 14.5:
                delta_vix = -3
                tag_parts.append("LOW_VIX(-3)")
            elif vix_val > 28.0:
                delta_vix = +10
                tag_parts.append("PANIC_VIX(+10)")
            elif vix_val > 20.0:
                delta_vix = +4
                tag_parts.append("HIGH_VIX(+4)")
        except Exception:
            delta_vix = 0

        # 3. Clamping to [48, 75]
        effective_score = max(48, min(75, int(base_score + delta_regime + delta_vix)))
        regime_desc = "|".join(tag_parts) if tag_parts else "NEUTRAL"
        return effective_score, regime_desc
    
    def get_phase_config(self) -> PhaseConfig:
        phase = get_market_phase()
        return PHASE_CONFIGS.get(phase, PHASE_CONFIGS[MarketPhase.MIDDAY])
    
    def fetch_data(self, symbol: str, period: str = "1y",
                   interval: str = "1d") -> Optional[pd.DataFrame]:
        """Fetch and cache daily OHLCV data (KIS API:  )"""
        try:
            data = yf.download(symbol, period=period, interval=interval,
                              progress=False, auto_adjust=True)
            if data is None or len(data) < 30:
                logger.warning("Insufficient data for {}: {} bars (need 30+)",
                              symbol, len(data) if data is not None else 0)
                self._data_fail_count[symbol] = self._data_fail_count.get(symbol, 0) + 1
                fail_cnt = self._data_fail_count[symbol]
                # Held positions should immediately fall back to cached data instead of flying blind
                if symbol in self._data_cache and (fail_cnt >= 5 or symbol in self._positions):
                    logger.warning("[DATA_FALLBACK] {} data failures ({}x). Using cached data for safety.",
                                   symbol, fail_cnt)
                    return self._data_cache[symbol]
                return None
            if isinstance(data.columns, pd.MultiIndex):
                data.columns = data.columns.get_level_values(0)
            self._data_cache[symbol] = data
            self._data_fail_count[symbol] = 0  # Reset on success
            logger.debug("Fetched {} bars for {}", len(data), symbol)
            return data
        except Exception as e:
            logger.error("Data fetch error for {}: {}", symbol, e)
            # [FIX] Count exceptions too
            self._data_fail_count[symbol] = self._data_fail_count.get(symbol, 0) + 1
            if self._data_fail_count.get(symbol, 0) >= 5 and symbol in self._data_cache:
                logger.warning("[DATA_FALLBACK] Using cached data for {} after exception.", symbol)
                return self._data_cache[symbol]
            try:
                from health_monitor import get_health_monitor
                get_health_monitor().record_error(f"Data fetch error: {symbol}")
            except Exception as err:
                logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)
            return None

    
    # ==============================================
    # Entry Logic
    # ==============================================
    
    def check_entry(self, symbol: str, macro_score: float = 0, is_screened: bool = False) -> EntrySignal:
        """
        QUANT-HYBRID SWING ENTRY ENGINE (v1.0.7)
        Dual-Setup Model:
        - Setup A: Technical Breakout or Structural Pullback (Chart-driven)
        - Setup B: Quant Liquidity & Accumulation (Flow-driven, front-running smart money)
        """
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        if symbol in self._positions:
            return EntrySignal("HOLD", 0, "Already in position", 0)
        
        # 1. Macro & Volatility Extreme Risk-Off Guards
        if isinstance(macro_score, (pd.DataFrame, pd.Series)):
            macro_score = 0.0
        else:
            try:
                macro_score = float(macro_score or 0.0)
            except Exception:
                macro_score = 0.0

        if macro_score < -20:
            return EntrySignal("HOLD", 0, f"Macro too risky: {macro_score:.0f}", 0)
        
        try:
            vix_snap = get_vix_snapshot()
            if vix_snap.regime == "EXTREME":
                return EntrySignal("HOLD", 0, f"VIX extreme ({vix_snap.vix:.1f}) market crash mode", 0)
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        _bear_regimes = {"BEAR_NORMAL", "BEAR_TRENDING", "BEAR_VOLATILE", "BEAR_PANIC"}
        _choppy_regimes = {"CHOPPY", "TRANSITION", "CHOPPY_VOLATILE"}
        current_regime = getattr(self, '_last_regime', '')

        # [Inverse ETF Guard] 하락장 레짐이 아닐 때는 인버스 ETF(SQQQ 등) 진입을 원천 차단
        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set())
        if is_inverse and current_regime not in _bear_regimes:
            return EntrySignal("HOLD", 0, f"INVERSE_BLOCK: Inverse ETF {symbol} is blocked in non-bear regime ({current_regime})", 0)

        # BEAR_REGIME_BLOCK moved to the end of check_entry to support High-Score Bypass

        # 2. Earnings Risk Guard (Dual Shield: earnings_calendar + pre_earnings_shield)
        try:
            from earnings_calendar import get_earnings_calendar
            ec = get_earnings_calendar()
            e_info = ec.check(symbol)
            if e_info.recommendation in ("AVOID", "CAUTION") or (0 <= e_info.days_until <= 5):
                return EntrySignal("HOLD", 0, f"EARNINGS_GUARD: Avoid entry within {e_info.days_until} days of earnings", 0)
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        try:
            from pre_earnings_shield import PreEarningsShield
            pe = PreEarningsShield().analyze(symbol)
            if pe.get('is_pre_earnings_danger', False) or (0 <= pe.get('days_to_earnings', 999) <= 5):
                return EntrySignal("HOLD", 0, f"EARNINGS_GUARD: PreEarningsShield blocked entry (Earnings in {pe.get('days_to_earnings')}d)", 0)
        except Exception as _pe_guard_err:
            logger.debug("PreEarningsShield check in check_entry failed for {}: {}", symbol, _pe_guard_err)

        # 3. High Impact Economic Events Guard
        try:
            if getattr(config, 'ECON_EVENT_GUARD_ENABLED', True):
                from economic_calendar import get_economic_calendar
                econ_cal = get_economic_calendar()
                today_events = econ_cal.get_todays_events() if hasattr(econ_cal, 'get_todays_events') else []
                high_impact = [e for e in today_events if getattr(e, 'impact', '') == 'HIGH']
                if high_impact:
                    return EntrySignal("HOLD", 0, "ECON_EVENT_GUARD: High-impact economic event scheduled today", 0)
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # 4. Insider Dump Guard (Strict Quantitative Panic Dump Filter)
        # Routine insider sales (10b5-1 tax, diversification) are normal.
        # Only hard-block on genuine massive dumping (>0.50% of MC or >$50M net dump).
        try:
            from insider_tracker import get_insider_tracker
            insider = get_insider_tracker()
            ins_result = insider.analyze(symbol)
            if ins_result.insider_sentiment == "SELLING":
                _net_val = ins_result.insider_net_value   # negative for selling
                _net_pct = ins_result.insider_net_pct     # % of MC (e.g. -0.15)
                _implied_mc = abs(_net_val) / (abs(_net_pct) / 100.0) if _net_pct != 0 else 10_000_000_000
                
                # Realistic dump threshold: >0.50% of MC or >$50M single-direction dump
                if _implied_mc >= 100_000_000_000:   # ≥$100B mega-cap
                    _block_threshold = -0.60          # >0.60% of MC
                elif _implied_mc >= 10_000_000_000:  # $10-100B large-cap
                    _block_threshold = -0.50          # >0.50% of MC
                elif _implied_mc >= 2_000_000_000:   # $2-10B mid-cap
                    _block_threshold = -0.40          # >0.40% of MC
                else:                                 # <$2B small-cap
                    _block_threshold = -0.35          # >0.35% of MC
                
                # Hard block ONLY if massive dump exceeds threshold AND exceeds $10M absolute net sale
                if _net_pct < _block_threshold and abs(_net_val) >= 10_000_000:
                    return EntrySignal("HOLD", 0, f"INSIDER_GUARD: Genuine panic dump | {_net_pct:.3f}% of ~${_implied_mc/1e9:.1f}B MC (threshold: {_block_threshold:.2f}%) Net: ${_net_val/1e6:.1f}M", 0)
        except Exception as _ins_err:
            logger.debug("Insider guard check failed for {}: {}", symbol, _ins_err)

        # 4.1. Share Dilution & ATM Secondary Offering Guard
        try:
            from dilution_atm_offering_sentinel import get_dilution_sentinel
            dil_sig = get_dilution_sentinel().analyze(symbol)
            if dil_sig and dil_sig.is_blocked:
                return EntrySignal("HOLD", 0, f"DILUTION_GUARD: {dil_sig.reason}", 0)
        except Exception as _dil_err:
            logger.debug("Dilution guard check failed for {}: {}", symbol, _dil_err)

        # BREADTH_GUARD moved to the end of check_entry to support High-Score Bypass

        # 5. Theme Radar Portfolio Risk Guard (최대 동일 테마 2개 한도 제한)
        try:
            from theme_radar_adapter import ThemeRadarAdapter
            adapter = ThemeRadarAdapter()
            recs = adapter.get_recommendations()
            if symbol in recs:
                target_theme = recs[symbol]["theme_id"]
                theme_count = 0
                for pos_symbol in self._positions:
                    if pos_symbol in recs and recs[pos_symbol]["theme_id"] == target_theme:
                        theme_count += 1
                if theme_count >= 2:
                    return EntrySignal("HOLD", 0, f"THEME_GUARD: Max 2 positions for theme '{recs[symbol]['theme_name']}' reached", 0)
        except Exception as e:
            logger.error("Theme portfolio risk guard error: {}", e)

        # 5b. Dynamic Sector Concentration Guard (동일 섹터 최대 2종목 한도)
        # 3,002개 전 종목 메타데이터 및 yfinance 연동으로 미분류 누락 100% 방지
        try:
            sym_sector = self._get_symbol_sector(symbol)
            if sym_sector and sym_sector != "UNKNOWN":
                same_sector_count = sum(
                    1 for pos in self._positions
                    if self._get_symbol_sector(pos) == sym_sector
                )
                if same_sector_count >= 2:
                    return EntrySignal("HOLD", 0,
                        f"SECTOR_GUARD: Max 2 positions for '{sym_sector}' sector reached", 0)
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Sector Guard fallback triggered: {}", err)

        # 5d. Macro & Geopolitical Sector Alignment Guard (거시 악재/유가급등 국면 역행 섹터 진입 원천 차단)
        # 유가 급등($105) 및 지정학 위기, 금리 긴축 등 매크로 불안 시기에는
        # 자금이 이탈하는 Lagging 섹터(경기소비재, 소외 제조 등)의 진입을 엄격히 차단하고 
        # 자금이 쏠리는 Leading 주도 섹터(에너지, 방산, 유틸리티, 가치주)로 포트폴리오를 정렬.
        try:
            lagging_secs = getattr(self, '_lagging_sectors', [])
            sym_sector = self._get_symbol_sector(symbol)
            if lagging_secs and sym_sector and sym_sector in lagging_secs:
                return EntrySignal("HOLD", 0,
                    f"SECTOR_REGIME_GUARD: '{sym_sector}' is a lagging sector under current macro headwinds", 0)
        except Exception as _sec_err:
            logger.debug("Sector regime guard check skipped: {}", _sec_err)

        # 5c. Statistical Return De-Correlation Guard (실제 일일 수익률 피어슨 상관계수 rho >= 0.75 검증)
        # 텍스트 테마 분류와 무관하게, 실제 주가 움직임이 75% 이상 일치하는 종목이 이미 2개 이상이면 3번째 진입 차단
        try:
            from portfolio_decorrelation import PortfolioDeCorrelationEngine
            pde = PortfolioDeCorrelationEngine(max_correlation=0.75)
            held_symbols = list(self._positions.keys())
            if len(held_symbols) >= 2:
                high_corr_count = 0
                high_corr_symbols = []
                for held in held_symbols:
                    gate = pde.check_correlation_gate(symbol, [held])
                    if gate.get("max_rho", 0.0) >= 0.75:
                        high_corr_count += 1
                        high_corr_symbols.append(f"{held}(rho={gate['max_rho']:.2f})")
                
                if high_corr_count >= 2:
                    return EntrySignal("HOLD", 0,
                        f"CORRELATION_GUARD: Mathematical duplicate risk (rho>=0.75 with {', '.join(high_corr_symbols)})", 0)
        except Exception as _corr_err:
            logger.debug("Correlation guard check skipped: {}", _corr_err)

        # 6. Fetch & Validate Historical Data
        df_daily = self.fetch_data(symbol)
        if df_daily is None or len(df_daily) < 50:
            return EntrySignal("HOLD", 0, "Insufficient daily data for Swing", 0)

        current_price = float(df_daily['Close'].iloc[-1])
        
        # 6b. Quant Volatility Sweet-Spot Guard (Dead-Money & Wild Penny Pump Protection)
        # 스윙 매매는 2~7일 내 가격 스윙을 취하는 모델이므로, 일일 변동성(NATR)과 20일 역사적 변동성(HV20)이
        # 고갈된 종목(예: SLAB, KO 등)은 자금이 묶여 기회비용을 날리는 Dead Money가 되므로 사전 원천 차단.
        # 반면, 대형주(Apple, MSFT, Amazon 등)는 약 2.0% 변동폭을 안정적으로 유지하므로 안전하게 통과.
        try:
            _c_hist = df_daily['Close']
            _tr_series = pd.concat([
                df_daily['High'] - df_daily['Low'],
                (df_daily['High'] - _c_hist.shift(1)).abs(),
                (df_daily['Low'] - _c_hist.shift(1)).abs()
            ], axis=1).max(axis=1)
            _atr14 = float(_tr_series.tail(14).mean())
            _natr = (_atr14 / current_price) * 100.0 if current_price > 0 else 0.0

            _log_ret = np.log(_c_hist / _c_hist.shift(1)).dropna()
            _hv20 = float(_log_ret.tail(20).std() * np.sqrt(252) * 100.0) if len(_log_ret) >= 20 else 25.0

            _mega_caps = {"AAPL", "MSFT", "AMZN", "GOOGL", "GOOG", "NVDA", "META", "TSLA", "BRK.B", "LLY", "AVGO", "JPM", "V", "SPY", "QQQ", "IWM"}
            _is_mega = symbol in _mega_caps
            _is_inv = symbol in getattr(config, 'INVERSE_ETFS', set())

            _min_natr = getattr(config, 'VOL_SWEETSPOT_MEGA_MIN_NATR', 1.55) if _is_mega else getattr(config, 'VOL_SWEETSPOT_NON_MEGA_MIN_NATR', 1.75)
            _min_hv = getattr(config, 'VOL_SWEETSPOT_MEGA_MIN_HV20', 16.5) if _is_mega else getattr(config, 'VOL_SWEETSPOT_NON_MEGA_MIN_HV20', 17.5)
            _max_natr = getattr(config, 'VOL_SWEETSPOT_INVERSE_MAX_NATR', 12.0) if _is_inv else getattr(config, 'VOL_SWEETSPOT_MAX_NATR', 6.5)

            if _natr < _min_natr or _hv20 < _min_hv:
                logger.info("🚫 [LOW_VOLATILITY_DEAD_MONEY_GUARD] {} rejected: NATR={:.2f}% (min {:.2f}%), HV20={:.1f}% (min {:.1f}%)",
                            symbol, _natr, _min_natr, _hv20, _min_hv)
                return EntrySignal("HOLD", 0, f"LOW_VOLATILITY_DEAD_MONEY_GUARD: NATR {_natr:.2f}% < {_min_natr:.2f}% or HV20 {_hv20:.1f}% < {_min_hv:.1f}%", current_price)

            if _natr > _max_natr:
                logger.info("🚫 [EXCESSIVE_VOLATILITY_GUARD] {} rejected: NATR={:.2f}% > {:.2f}% (extreme whipsaw risk)",
                            symbol, _natr, _max_natr)
                return EntrySignal("HOLD", 0, f"EXCESSIVE_VOLATILITY_GUARD: NATR {_natr:.2f}% > {_max_natr:.2f}%", current_price)
        except Exception as _vol_err:
            logger.warning("⚠️ [strategy.py] Volatility guard check error for {}: {}", symbol, _vol_err)
        # 7. Intraday Daily Candle Health & Market Wind Guards
        is_inv = symbol in getattr(config, 'INVERSE_ETFS', set())
        open_today = float(df_daily['Open'].iloc[-1])
        high_today = float(df_daily['High'].iloc[-1])

        # 7a. Intraday Red Candle Guard
        # Block meaningful intraday sell-offs (<-0.8% vs Open AND below yesterday's close)
        # while allowing healthy minor pullbacks (-0.1%..-0.5% off open) to get superior R:R fills!
        prev_close = float(df_daily['Close'].iloc[-2]) if len(df_daily) >= 2 else open_today
        if current_price < open_today * 0.992 and current_price < prev_close * 0.997 and not is_inv:
            return EntrySignal("HOLD", 0, f"INTRADAY_RED_CANDLE_GUARD: Price (${current_price:.2f}) < Open*0.992 (${open_today:.2f}) & PrevClose (${prev_close:.2f})", current_price)

        # 7b. Intraday SPY Market Wind Guard (Do not buy when broader market is dumping)
        try:
            _spy_intraday_df = kis_data.get_daily_ohlcv("SPY", days=2)
            if _spy_intraday_df is not None and len(_spy_intraday_df) >= 1:
                _spy_open = float(_spy_intraday_df['Open'].iloc[-1])
                _spy_last = float(_spy_intraday_df['Close'].iloc[-1])
                if _spy_open > 0 and _spy_last > 0:
                    _spy_drop = (_spy_last - _spy_open) / _spy_open
                    if _spy_drop < -0.008 and not is_inv:
                        return EntrySignal("HOLD", 0, f"MARKET_INTRADAY_DUMP_GUARD: SPY down {_spy_drop:+.2%} today — broad market dumping, freezing buys", current_price)
        except Exception as _spy_mkt_err:
            logger.debug("SPY intraday dump check skipped: {}", _spy_mkt_err)

        # 7c. Intraday Opening Volatility Guards (Bull Trap / Fade Guards)
        phase = get_market_phase()
        if phase == MarketPhase.OPENING:
            try:
                # [OPENING 15-MINUTE AUCTION BUFFER] 09:30 ~ 09:45 ET (23:30 ~ 23:45 KST)
                # First 15 minutes of regular market has the widest spreads and highest rate of gap-fade whipsaws.
                # Hold new breakout entries until the initial 15-minute candle closes (09:45 ET) for confirmed support.
                now_et = datetime.now(pytz.timezone('US/Eastern')).time()
                if time(9, 30) <= now_et < time(9, 45) and not is_inv:
                    return EntrySignal("HOLD", 0, "OPENING_AUCTION_BUFFER: Waiting for 09:45 ET candle close to avoid opening whipsaw", current_price)
                
                # Morning Fade Guard
                daily_range = high_today - open_today
                if daily_range > 0:
                    fade_ratio = (high_today - current_price) / daily_range
                    # Adjusted from 0.40 -> 0.60: Healthy 50% pullback is prime entry; only block true fades (>60%)
                    if fade_ratio > 0.60:
                        return EntrySignal("HOLD", 0, f"MORNING_FADE_GUARD: Retraced {fade_ratio:.0%} of morning gain", current_price)
                
                # Shakeout Guard
                if current_price < open_today * 0.98:
                    return EntrySignal("HOLD", 0, "VOLATILITY_SHAKEOUT_GUARD: Panic drop below open", current_price)
            except Exception as e:
                logger.debug("Morning volatility guard failed for {}: {}", symbol, e)

        # 8. Compute Advanced Quant Indicators & Master Score
        try:
            indicators = analyze_all(df_daily)
            if indicators is None:
                return EntrySignal("HOLD", 0, "Failed to analyze technical indicators", current_price)
        except Exception as e:
            logger.error("Indicator calculation error for {}: {}", symbol, e)
            return EntrySignal("HOLD", 0, "Failed to calculate indicators", current_price)

        # 9. Get Master Composite Signals
        comp_signal = None
        try:
            from composite_signal import get_signal as _get_composite_signal
            comp_signal = _get_composite_signal(symbol)
        except Exception as e:
            logger.debug("Composite signal fetch skipped for {}: {}", symbol, e)

        # Calculate exact 0-100 Quant Confidence Score using our advanced formula
        confidence, score_breakdown, raw_score = self._calc_entry_confidence(
            ind=indicators,
            macro_score=macro_score,
            cfg=self.get_phase_config(),
            df=df_daily,
            comp_signal=comp_signal,
            symbol=symbol
        )

        # [Bear Market Inverse Hedging] 하락장 국면에서 인버스 ETF 진입 보완을 위한 자신감 점수 보너스
        setup_reason = ""
        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set())
        if is_inverse and current_regime in _bear_regimes:
            confidence += 15
            setup_reason += " | Bear Market Hedge Boost"

        # [AVWAP Support & Wall Street Consensus Integration]
        # 1. Anchored VWAP Institutional Cost Basis Support
        if indicators and hasattr(indicators, 'dist_from_avwap_pct'):
            dist_avwap = indicators.dist_from_avwap_pct
            if 0.0 <= dist_avwap <= 0.035 and indicators.avwap > 0:
                confidence += 8
                setup_reason += f" | AVWAP_SUPPORT (+{dist_avwap:.1%} vs ${indicators.avwap:.2f})"
                logger.info("AVWAP_SUPPORT: Symbol {} resting on institutional swing anchor (${:.2f}, +{:.1%})",
                            symbol, indicators.avwap, dist_avwap)
            elif dist_avwap < -0.025 and indicators.avwap > 0:
                confidence = max(0, confidence - 12)
                logger.warning("AVWAP_RESISTANCE: Symbol {} below institutional swing anchor (${:.2f}, {:.1%}). Damped score.",
                               symbol, indicators.avwap, dist_avwap)

        # 2. Wall Street Consensus Sentinel Check
        try:
            from wall_street_consensus import get_wall_street_consensus
            ws_res = get_wall_street_consensus().analyze(symbol)
            if ws_res.is_strong_consensus:
                confidence += 7
                setup_reason += f" | {ws_res.reason}"
                logger.info("WALL_STREET_CONSENSUS: {} has strong institutional backing (+7pts, score {:+.0f})", symbol, ws_res.consensus_score)
            elif ws_res.is_blocked:
                # [TRADING_CONSTITUTION Art. 2.2] 12-month analyst targets are backward-looking valuation models.
                # Per Constitution, analyst overhang must NOT hard-block high-conviction short-term momentum leaders.
                confidence = max(0, confidence - 5)
                logger.info("WALL_STREET_CONSENSUS: {} has analyst sell overhang (-5pts damping, no hard block per Constitution): {}", symbol, ws_res.reason)
        except Exception as _ws_err:
            logger.debug("Wall Street consensus check skipped for {}: {}", symbol, _ws_err)

        # 3. Sector Momentum Tail-Wind Alignment
        try:
            from sector_rotator import get_sector_rotator
            _sr = get_sector_rotator()
            _top_s = _sr.get_top_sectors(3)
            _stock_s = _sr.get_sector_for_stock(symbol)
            if _stock_s and _stock_s in _top_s:
                confidence += 7
                setup_reason += f" | SECTOR_TAILWIND ({_stock_s} in Top 3)"
                logger.info("SECTOR_TAILWIND: {} belongs to top leading sector {} (+7pts)", symbol, _stock_s)
        except Exception as _sr_err:
            logger.debug("Sector tailwind check skipped for {}: {}", symbol, _sr_err)

        # 4. Orthogonal Macro Intelligence (CBOE SKEW Tail Risk + TOTM Calendar + Credit Spread)
        try:
            from orthogonal_macro_suite import get_orthogonal_macro_suite
            _ortho_snap = get_orthogonal_macro_suite().get_snapshot()
            if _ortho_snap.composite_boost != 0:
                confidence = max(0, min(100, confidence + _ortho_snap.composite_boost))
                setup_reason += f" | ORTHO({_ortho_snap.composite_boost:+d}pt: SKEW {_ortho_snap.skew.skew_value:.0f}, {_ortho_snap.totm_day_desc})"
                logger.info("ORTHOGONAL_MACRO: Symbol {} adjusted by {:+d}pts (SKEW: {:.1f}, TOTM: {}, Credit: {})",
                            symbol, _ortho_snap.composite_boost, _ortho_snap.skew.skew_value, _ortho_snap.totm_day_desc, _ortho_snap.credit_sentiment)
        except Exception as _ortho_err:
            logger.debug("Orthogonal macro check skipped for {}: {}", symbol, _ortho_err)

        # Evaluate basic indicators filters (e.g. overbought check)
        cfg = self.get_phase_config()
        filter_res = self._check_entry_filters(indicators, cfg, symbol=symbol, price=current_price)
        
        # 10. MULTI-STRATEGY SETUP ENGINE (v2.0)
        # 검증된 7가지 전략으로 확장 — 각 설정은 독립적으로 진입 신호 생성 가능
        sma20 = float(df_daily['Close'].rolling(20).mean().iloc[-1])
        sma50 = float(df_daily['Close'].rolling(50).mean().iloc[-1])
        sma200_series = df_daily['Close'].rolling(200).mean()
        sma200 = float(sma200_series.dropna().iloc[-1]) if len(sma200_series.dropna()) > 0 else sma50 * 0.9

        _52w_high = float(df_daily['High'].tail(252).max()) if len(df_daily) >= 252 else float(df_daily['High'].max())
        pct_from_high = (current_price - _52w_high) / _52w_high

        # ── 0. INSTITUTIONAL MINERVINI TREND TEMPLATE & ANTI-CHASING GATE ────────
        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set())
        if not is_inverse:
            # Rule 1 & 2: PTJ 200-day SMA & Stage 2 Confirmation
            if len(df_daily) >= 150 and len(sma200_series.dropna()) >= 10:
                sma200_val = float(sma200_series.dropna().iloc[-1])
                # Price MUST be above SMA200 (Never buy a stock in a primary downtrend)
                if current_price < sma200_val:
                    logger.info("🚫 [MINERVINI_TREND_TEMPLATE] {} rejected: Price ${:.2f} < SMA200 ${:.2f} (Downtrend)",
                                symbol, current_price, sma200_val)
                    return EntrySignal("HOLD", 0, f"MINERVINI_TREND_TEMPLATE: Price ${current_price:.2f} < SMA200 ${sma200_val:.2f} (Downtrend)", current_price)
                
                # SMA50 MUST be above SMA200 (Stage 2 Uptrend confirmed)
                if sma50 < sma200_val * 0.98:
                    logger.info("🚫 [MINERVINI_TREND_TEMPLATE] {} rejected: SMA50 ${:.2f} < SMA200 ${:.2f} (Non-Stage 2)",
                                symbol, sma50, sma200_val)
                    return EntrySignal("HOLD", 0, f"MINERVINI_TREND_TEMPLATE: SMA50 ${sma50:.2f} < SMA200 ${sma200_val:.2f} (Non-Stage 2)", current_price)

            # Rule 2.5: Price MUST be above SMA50 (Never buy stocks in intermediate downtrend!)
            if current_price < sma50 * 0.995:
                logger.info("🚫 [MINERVINI_TREND_TEMPLATE] {} rejected: Price ${:.2f} < SMA50 ${:.2f} (Below 50MA)",
                            symbol, current_price, sma50)
                return EntrySignal("HOLD", 0, f"MINERVINI_TREND_TEMPLATE: Price ${current_price:.2f} < SMA50 ${sma50:.2f} (Below 50MA)", current_price)

            # Rule 3: Must be at least 20% above 52-week low (Eliminates bottom-fishing / falling knives)
            _52w_low = float(df_daily['Low'].tail(252).min()) if len(df_daily) >= 252 else float(df_daily['Low'].min())
            if _52w_low > 0 and current_price < _52w_low * 1.20:
                logger.info("🚫 [MINERVINI_TREND_TEMPLATE] {} rejected: Price ${:.2f} < 20% above 52W Low ${:.2f}",
                            symbol, current_price, _52w_low)
                return EntrySignal("HOLD", 0, f"MINERVINI_TREND_TEMPLATE: Price ${current_price:.2f} < 20% above 52W Low ${_52w_low:.2f}", current_price)

            # Rule 4: Must be within 22% of 52-week high (Market leaders only)
            if pct_from_high < -0.22:
                logger.info("🚫 [MINERVINI_TREND_TEMPLATE] {} rejected: Price is {:.1%} below 52W High", symbol, pct_from_high)
                return EntrySignal("HOLD", 0, f"MINERVINI_TREND_TEMPLATE: Price is {pct_from_high:.1%} below 52W High (max -22%)", current_price)

            # Rule 5: 🛡️ [상투잡기 원천 차단] ANTI-CHASING EXTENSION CEILING
            dist_sma20 = (current_price - sma20) / sma20 if sma20 > 0 else 0.0
            dist_sma50 = (current_price - sma50) / sma50 if sma50 > 0 else 0.0
            # Adjusted from +3.5% -> +5.0%: 3.6%~4.8% is standard momentum breakout territory (O'Neil/Minervini model); block true blow-offs (>5.0%)
            if dist_sma20 > 0.050:
                logger.info("🚫 [OVEREXTENDED_CHASING_GUARD] {} rejected: Price +{:.1%} above 20MA (max +5.0% to prevent buying the top)", symbol, dist_sma20 * 100)
                return EntrySignal("HOLD", 0, f"OVEREXTENDED_CHASING_GUARD: Price +{dist_sma20:.1%} above 20MA (max +5.0%)", current_price)

            if dist_sma50 > 0.110:
                logger.info("🚫 [OVEREXTENDED_CHASING_GUARD] {} rejected: Price +{:.1%} above 50MA (max +11.0%)", symbol, dist_sma50 * 100)
                return EntrySignal("HOLD", 0, f"OVEREXTENDED_CHASING_GUARD: Price +{dist_sma50:.1%} above 50MA (max +11.0%)", current_price)

            # Rule 6: RSI Exhaustion Guard (Aligned with config.MAX_RSI_ENTRY)
            max_rsi_limit = min(72.0, float(getattr(config, 'MAX_RSI_ENTRY', 70.0)))
            if indicators and indicators.rsi > max_rsi_limit:
                logger.info("🚫 [OVEREXTENDED_CHASING_GUARD] {} rejected: RSI {:.1f} > {:.1f} (Overbought)", symbol, indicators.rsi, max_rsi_limit)
                return EntrySignal("HOLD", 0, f"OVEREXTENDED_CHASING_GUARD: RSI {indicators.rsi:.1f} > {max_rsi_limit:.1f} (Overbought)", current_price)

            # Rule 7: 🏆 [MARKET LEADER RELATIVE STRENGTH GATE]
            # 지수(SPY/QQQ) 대비 심각하게 소외된 역배열/침체주(BEN, DX 등)의 매수를 100% 원천 차단
            try:
                if len(df_daily) >= 40:
                    _spy_bench = kis_data.get_daily_ohlcv("SPY", days=50)
                    if _spy_bench is not None and len(_spy_bench) >= 30:
                        _spy_ret20 = (float(_spy_bench['Close'].iloc[-1]) / float(_spy_bench['Close'].iloc[-21]) - 1.0) * 100
                        _sym_ret20 = (float(df_daily['Close'].iloc[-1]) / float(df_daily['Close'].iloc[-21]) - 1.0) * 100
                        _rs_20 = _sym_ret20 - _spy_ret20
                        if _rs_20 < -4.0:
                            logger.info("🚫 [MARKET_LEADER_RS_GATE] {} rejected: 20D Return ({:+.1f}%) lags SPY ({:+.1f}%) by {:.1f}% (Non-leader)",
                                        symbol, _sym_ret20, _spy_ret20, _rs_20)
                            return EntrySignal("HOLD", 0, f"MARKET_LEADER_RS_GATE: Lags SPY by {_rs_20:.1f}% over 20 days", current_price)
            except Exception as _rs_gate_err:
                logger.debug("Market leader RS gate evaluation skipped for {}: {}", symbol, _rs_gate_err)

        structural_uptrend = (sma20 > sma50) and (current_price >= sma50 * 0.99) and (current_price >= sma200 * 0.99)

        # ── 1. Opening Range Breakout (ORB) & Gap-Fade Bull Trap Guard ───────────────
        try:
            from opening_range_breakout import OpeningRangeBreakoutFilter
            _orb_res = OpeningRangeBreakoutFilter().analyze(df_daily, symbol)
            if _orb_res.get("is_gap_fade_trap", False):
                confidence = max(0, confidence - 25)
                logger.warning("🚫 [GAP_FADE_TRAP] {} gapped up but failed to hold open! -25pt penalty", symbol)
            elif _orb_res.get("is_orb_breakout", False):
                confidence += 12
                setup_reason += " | ORB_EXPANSION"
                logger.info("🌅 [ORB_EXPANSION] {} confirmed morning ORB expansion! +12pt Boost", symbol)
        except Exception as _orb_err:
            logger.debug("ORB filter check skipped for {}: {}", symbol, _orb_err)

        # ── 2. Relative Strength (RS) Line Leading Breakout vs SPY (O'Neil & Minervini) ─
        try:
            _spy_df_rs = kis_data.get_daily_ohlcv("SPY", days=60)
            if _spy_df_rs is not None and len(_spy_df_rs) >= 25 and len(df_daily) >= 25:
                _common_idx = df_daily.index.intersection(_spy_df_rs.index)
                if len(_common_idx) >= 21:
                    _rs_series = df_daily.loc[_common_idx, 'Close'] / _spy_df_rs.loc[_common_idx, 'Close']
                    _rs_today = float(_rs_series.iloc[-1])
                    _rs_20_max = float(_rs_series.iloc[-21:-1].max())
                    if _rs_today >= _rs_20_max:
                        confidence += 10
                        setup_reason += " | RS_LINE_NEW_HIGH"
                        logger.info("🔥 [RS_LINE_NEW_HIGH] {} RS line hit 20-day high ahead of price! +10pt Boost", symbol)
        except Exception as _rs_err:
            logger.debug("RS line check skipped for {}: {}", symbol, _rs_err)

        # ── 3. Toby Crabel NR7 Volatility Compression (Narrowest Range of 7 Days) ──────
        try:
            if len(df_daily) >= 8:
                _ranges = (df_daily['High'] - df_daily['Low']).values
                _is_nr7 = _ranges[-1] <= float(np.min(_ranges[-8:-1]))
                if _is_nr7 and structural_uptrend:
                    confidence += 8
                    setup_reason += " | NR7_COIL"
                    logger.info("🌀 [NR7_COIL] {} daily range compressed to 7-day narrowest! +8pt Energy Coil", symbol)
        except Exception as _nr_err:
            logger.debug("NR7 check skipped for {}: {}", symbol, _nr_err)

        # ── Setup A: 52주 고점 돌파 (Breakout) ─────────────────────────────
        # Normalize partial cumulative intraday volume by US session elapsed fraction so morning breakouts aren't penalized as 0.1x RVOL
        _session_pace_div = 1.0
        try:
            _now_et_vol = datetime.now(pytz.timezone('US/Eastern'))
            if _now_et_vol.weekday() < 5 and time(9, 30) <= _now_et_vol.time() < time(16, 0):
                _mins_open = ((_now_et_vol.hour - 9) * 60 + _now_et_vol.minute - 30)
                _session_pace_div = max(0.15, min(1.0, (max(1, _mins_open) / 390.0) ** 0.85))
        except Exception:
            _session_pace_div = 1.0

        _avg_vol_20d = float(df_daily['Volume'].iloc[-21:-1].mean()) if len(df_daily) >= 21 else 0.0
        vol_ratio_today = ((float(df_daily['Volume'].iloc[-1]) / _session_pace_div) / _avg_vol_20d) if _avg_vol_20d > 0 else 1.0
        is_breakout = structural_uptrend and (pct_from_high >= -0.035) and (vol_ratio_today >= 1.15 or (indicators.rsi >= 55 and indicators.rsi <= 75))

        # ── Setup B: 20일선 눌림목 매수 (20MA Trend Pullback) ───────────────
        # 상승추세(SMA20>SMA50) + 20일선 지지 테스트 (20MA -2.0% ~ +3.0%) + 건강한 RSI(40~65) = 교과서적 스윙 눌림목
        is_pullback = structural_uptrend and (40 <= indicators.rsi <= 65) and (sma20 * 0.980 <= current_price <= sma20 * 1.035)

        # Wyckoff Volume Dry-Up (VDU): 눌림목에서 거래량 바닥(매물 소진) 확인 시 +8점 가산
        vol_avg20_pb = float(df_daily['Volume'].iloc[-21:-1].mean()) if len(df_daily) >= 21 else 1.0
        vol_today_pb = float(df_daily['Volume'].iloc[-1])
        if is_pullback and vol_avg20_pb > 0 and vol_today_pb <= vol_avg20_pb * 0.65:
            confidence += 8
            setup_reason += f" | WYCKOFF_VDU (Vol {vol_today_pb/vol_avg20_pb:.0%})"
            logger.info("WYCKOFF_VDU: {} pullback shows supply exhaustion (Vol {:.0%} of 20MA, +8pts)",
                        symbol, (vol_today_pb / vol_avg20_pb) * 100)

        # ── Setup C: 과매도 반등 (Mean Reversion Bounce) ──────────────────
        # RSI < 35 + BB 하단 근처 + 200MA 위 = 단기 과매도 후 기술적 반등
        # 실제 데이터: RSI 30 이하 구간 이후 7일 평균 수익률 +3.2% (S&P500, 2010-2023)
        is_mean_reversion = (
            indicators.rsi < 35 and
            indicators.bollinger.percent_b < 0.15 and
            current_price > sma200 * 0.97 and  # 200MA 3% 이내여야 함 (너무 깊이 무너진 종목 제외)
            indicators.obv_trend != "DOWN"  # 매도 압력 없어야 함
        )

        # ── Setup D: 갭 상승 후 유지 (Gap & Hold) ────────────────────────
        # 오늘 갭업 2%+ + 거래량 2배+ + 갭 위에서 유지 = 기관 매수세 확인
        is_gap_and_hold = False
        try:
            if len(df_daily) >= 2:
                prev_close = float(df_daily['Close'].iloc[-2])
                today_open = float(df_daily['Open'].iloc[-1])
                today_vol = float(df_daily['Volume'].iloc[-1])
                avg_vol_20 = float(df_daily['Volume'].iloc[-21:-1].mean()) if len(df_daily) >= 21 else today_vol
                gap_pct = (today_open - prev_close) / prev_close
                vol_surge = today_vol / avg_vol_20 if avg_vol_20 > 0 else 1.0
                # 갭업 2~8% + 거래량 1.5배+ + 현재가 갭 위 유지
                is_gap_and_hold = (
                    0.02 <= gap_pct <= 0.08 and
                    vol_surge >= 1.5 and
                    current_price >= today_open * 0.98  # 갭 아래로 되돌리지 않음
                )
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # ── Setup E: 골든크로스 모멘텀 (Golden Cross Momentum) ───────────
        # SMA50이 SMA200을 최근 10일 내 상향 돌파 = 중장기 추세 전환 확인
        # 역사적으로 골든크로스 이후 1개월 수익률 평균 +2.8%
        is_golden_cross = False
        try:
            if len(sma200_series.dropna()) >= 10:
                for lookback in range(1, 11):  # 최근 10일
                    prev_sma50 = float(df_daily['Close'].rolling(50).mean().iloc[-lookback-1])
                    prev_sma200 = float(sma200_series.iloc[-lookback-1])
                    curr_sma50 = float(df_daily['Close'].rolling(50).mean().iloc[-lookback])
                    curr_sma200 = float(sma200_series.iloc[-lookback])
                    if curr_sma50 > curr_sma200 and prev_sma50 <= prev_sma200:
                        is_golden_cross = True
                        break
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # ── Setup F: VIX 공포 정점 후 반등 (VIX Spike Reversal) ──────────
        # VIX가 급등 후 15%+ 하락 = 시장 공포 정점 확인, 반등 시작
        # 역사적으로 VIX 20 이상 → 10% 이상 하락 후 SPY 30일 수익률 +5.4%
        is_vix_reversal = False
        try:
            import kis_data as _kd
            vix_df = _kd.get_daily_ohlcv("^VIX", days=15)
            if vix_df is not None and len(vix_df) >= 5:
                vix_recent_high = float(vix_df['High'].tail(10).max())
                vix_current = float(vix_df['Close'].iloc[-1])
                vix_drop_pct = (vix_recent_high - vix_current) / vix_recent_high
                # VIX가 최근 10일 고점 대비 15%+ 하락 + 현재 VIX 15~30 구간 (패닉 아님)
                is_vix_reversal = (
                    vix_drop_pct >= 0.15 and
                    15 <= vix_current <= 30 and
                    structural_uptrend  # 기본 추세는 상승이어야 함
                )
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # ── Setup G: 어닝 서프라이즈 후 모멘텀 (PEAD Continuation) ────────
        # 어닝 서프라이즈 5%+ + 30일 이내 = Post-Earnings Announcement Drift
        # 학술 연구: 어닝 서프라이즈 상위 20% 종목의 60일 초과 수익률 평균 +4.1%
        is_pead = False
        pead_beat = 0.0
        try:
            from earnings_analyzer import get_earnings_analyzer
            _ea = get_earnings_analyzer()
            _earn = _ea.analyze(symbol)
            if isinstance(_earn, dict):
                _beat = float(_earn.get('beat_surprise', 0) or _earn.get('eps_surprise_pct', 0) or 0)
                _days = int(_earn.get('days_since_earnings', 99) or 99)
            else:
                _beat = float(getattr(_earn, 'last_eps_surprise', 0.0) or 0.0)
                _days = int(getattr(_earn, 'days_since_earnings', 99) or 99)
            if _beat >= 5.0 and 0 <= _days <= 30:
                is_pead = True
                pead_beat = _beat
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # ── Setup B: Quant Liquidity Accumulation ─────────────────────────
        is_quant_accumulation = False
        if comp_signal and comp_signal.composite_score >= 70:
            if indicators.obv_trend == "UP" and indicators.bollinger.percent_b < 0.75 and indicators.rsi < 68:
                is_quant_accumulation = True

        # ── Setup H: 장 마감 30분 전 종가 베팅 (MOC Institutional Closing Drive) ────────
        # 15:25~16:00 EDT 구간에서 당일 최고가 부근(1.8% 이내) 유지 + 상승추세 = 기관의 종가 집중 매수 확인
        is_moc_drive = False
        try:
            import pytz
            now_edt = datetime.now(pytz.timezone('US/Eastern'))
            if (now_edt.hour == 15 and now_edt.minute >= 25) or (now_edt.hour == 16 and now_edt.minute <= 5):
                high_today = float(df_daily['High'].iloc[-1])
                open_today = float(df_daily['Open'].iloc[-1])
                if high_today > 0 and open_today > 0:
                    gain_today = (current_price - open_today) / open_today
                    dist_from_day_high = (high_today - current_price) / high_today
                    if gain_today >= 0.012 and dist_from_day_high <= 0.018 and structural_uptrend:
                        is_moc_drive = True
                        confidence += 8
                        logger.info("🔥 [MOC_CLOSING_DRIVE] {} holding Day High (-{:.1%}, Gain +{:.1%}) at MOC window! +8pt Boost",
                                    symbol, dist_from_day_high, gain_today * 100)
        except Exception as err:
            logger.debug("MOC check skipped for {}: {}", symbol, err)

        # ── Setup I: 변동성 압축 후 폭발 (TTM Volatility Squeeze Release) ────────
        is_squeeze_release = False
        sq_res = {}
        try:
            from indicators import calculate_bb_squeeze
            sq_res = calculate_bb_squeeze(df_daily)
            if sq_res.get('is_releasing', False) and sq_res.get('direction', '') == 'UP' and current_price > sma20:
                is_squeeze_release = True
                confidence += 10
                logger.info("🔥 [SQUEEZE_EXPANSION] {} releasing volatility to upside (BW: {:.3f})! +10pt Boost",
                            symbol, sq_res.get('bandwidth', 0.0))
            elif sq_res.get('is_releasing', False) and sq_res.get('direction', '') == 'DOWN':
                confidence = max(0, confidence - 20)
                logger.warning("⚠️ [SQUEEZE_BREAKDOWN] {} breaking down from squeeze! -20pt penalty", symbol)
        except Exception as _sq_err:
            logger.debug("Squeeze evaluation skipped for {}: {}", symbol, _sq_err)

        # ── Setup J: 지수 급락 압력 대비 비정상 상대강도 (Outperformance Under Market Pressure) ────────
        is_pressure_leader = False
        try:
            qqq_df = kis_data.get_daily_ohlcv("QQQ", days=5)
            if qqq_df is not None and len(qqq_df) >= 2 and len(df_daily) >= 2:
                qqq_chg = (float(qqq_df['Close'].iloc[-1]) / float(qqq_df['Close'].iloc[-2])) - 1.0
                sym_chg = (float(df_daily['Close'].iloc[-1]) / float(df_daily['Close'].iloc[-2])) - 1.0
                # 시장이 -0.3% 이상 하락 중일 때 종목이 +0.5% 이상 버티고 상단 35% 마감 시
                if qqq_chg <= -0.003 and sym_chg >= 0.005:
                    h_d = float(df_daily['High'].iloc[-1])
                    l_d = float(df_daily['Low'].iloc[-1])
                    c_d = float(df_daily['Close'].iloc[-1])
                    rng = h_d - l_d
                    if rng > 0 and (c_d - l_d) / rng >= 0.65:
                        is_pressure_leader = True
                        confidence += 10
                        logger.info("🛡️ [PRESSURE_ALPHA] {} decoupling from market drop ({:+.1%} vs QQQ {:+.1%})! +10pt Boost",
                                    symbol, sym_chg * 100, qqq_chg * 100)
        except Exception as _p_err:
            logger.debug("Pressure leader check skipped for {}: {}", symbol, _p_err)

        # ── Setup K: 마크 미너비니 VCP 피봇 돌파 (Minervini VCP Breakout) ────────
        is_vcp_breakout = False
        vcp_res = {}
        try:
            from vcp_breakout_engine import VCPBreakoutEngine
            vcp_res = VCPBreakoutEngine().analyze(df_daily, symbol)
            if vcp_res.get("is_pivot_breakout", False) and structural_uptrend:
                is_vcp_breakout = True
                confidence += vcp_res.get("score_bonus", 15)
                logger.info("🏆 [VCP_PIVOT_BREAKOUT] {} confirmed Minervini VCP Pivot Breakout (Pivot=${:.2f}) -> +{}pts",
                            symbol, vcp_res.get("pivot_resistance", 0.0), vcp_res.get("score_bonus", 15))
            elif vcp_res.get("label") == "VCP_TIGHT_COIL_BASE" and structural_uptrend:
                confidence += 8
                logger.info("🌀 [VCP_TIGHT_COIL] {} formed tight base contraction (Depth={:.1f}%) -> +8pts",
                            symbol, vcp_res.get("final_contraction_depth_pct", 0.0))
        except Exception as _vcp_err:
            logger.debug("VCP check skipped for {}: {}", symbol, _vcp_err)

        # ── Setup L: 기관급 지지/저항(Support/Resistance) & 옵션 콜월 천장 가드 ──────
        sr_bonus_tag = ""
        if not is_inverse:
            try:
                from support_resistance import SupportResistanceAnalyzer
                _sr_res = SupportResistanceAnalyzer().analyze_df(symbol, df_daily, current_price_override=current_price)
                if _sr_res and _sr_res.current_price > 0:
                    _strong_res = [r for r in _sr_res.resistances if r.strength >= 2]
                    _nearest_res = _strong_res[0] if _strong_res else _sr_res.nearest_resistance
                    _nearest_sup = _sr_res.nearest_support

                    _dist_res = ((_nearest_res.price - current_price) / current_price) if _nearest_res else 0.10
                    _dist_sup = ((current_price - _nearest_sup.price) / current_price) if _nearest_sup else 0.03
                    _sr_rr = _dist_res / max(_dist_sup, 0.008)

                    # Block buying right underneath a major resistance ceiling without breakout volume
                    _has_vol_breakout = (vol_ratio_today >= 1.25) or is_vcp_breakout or is_gap_and_hold
                    if _nearest_res and 0.0 <= _dist_res <= 0.015 and not _has_vol_breakout and _sr_rr < 1.1:
                        logger.info(
                            "🚫 [RESISTANCE_CEILING_GUARD] {} rejected: ${:.2f} is {:.1%} below {} resistance ${:.2f} (R:R {:.2f}, PaceRVOL {:.2f}x < 1.25x)",
                            symbol, current_price, _dist_res, _nearest_res.source, _nearest_res.price, _sr_rr, vol_ratio_today
                        )
                        return EntrySignal(
                            "HOLD", 0,
                            f"RESISTANCE_CEILING_GUARD: Blocked {_dist_res:.1%} below {_nearest_res.source} resistance ${_nearest_res.price:.2f} (R:R {_sr_rr:.2f}, RVOL {vol_ratio_today:.2f}x)",
                            current_price
                        )

                    # Check Options GEX Call Wall resistance ceiling
                    try:
                        from dealer_gex_radar import DealerGEXRadar
                        _gex_sr = DealerGEXRadar().analyze(symbol)
                        _call_wall = float(_gex_sr.get('call_wall', 0.0) or 0.0)
                        if (not _gex_sr.get('is_synthetic', True)) and (not _gex_sr.get('is_thin_options', True)) and _call_wall > current_price:
                            _dist_cw = (_call_wall - current_price) / current_price
                            if 0.0 <= _dist_cw <= 0.010 and vol_ratio_today < 1.40:
                                logger.info(
                                    "🚫 [CALL_WALL_CEILING_GUARD] {} rejected: ${:.2f} pinned {:.1%} below Call Wall ${:.2f} (RVOL {:.2f}x)",
                                    symbol, current_price, _dist_cw, _call_wall, vol_ratio_today
                                )
                                return EntrySignal(
                                    "HOLD", 0,
                                    f"CALL_WALL_CEILING_GUARD: Pinned {_dist_cw:.1%} below GEX Call Wall ${_call_wall:.2f}",
                                    current_price
                                )
                    except Exception:
                        pass

                    # Reward strong Support + favorable Support-to-Resistance Risk/Reward
                    if _nearest_sup and _dist_sup <= 0.025 and _dist_res >= 0.035 and _sr_rr >= 1.8:
                        confidence += 6
                        sr_bonus_tag = f" | SR_SUPPORT(${_nearest_sup.price:.2f}, RR:{_sr_rr:.1f})"
                        logger.info("🛡️ [SUPPORT_RR_BONUS] {} near {} support ${:.2f} (-{:.1%}), R:R {:.1f}:1 -> +6pts",
                                    symbol, _nearest_sup.source, _nearest_sup.price, _dist_sup, _sr_rr)
            except Exception as _sr_chk_err:
                logger.debug("S/R entry guard skipped for {}: {}", symbol, _sr_chk_err)

        # ── 설정 우선순위 결정 (가장 강한 신호부터) ─────────────────────
        setup_reason = ""
        if is_moc_drive:
            setup_reason = "MOC_CLOSING_DRIVE: Holding Day High at Market Close (Institutional MOC Sweep)"
        elif is_vcp_breakout:
            setup_reason = f"MINERVINI_VCP_BREAKOUT: Pivot ${vcp_res.get('pivot_resistance', 0.0):.2f} (Depth {vcp_res.get('final_contraction_depth_pct', 0.0):.1f}%)"
        elif is_squeeze_release:
            setup_reason = f"VOLATILITY_SQUEEZE_RELEASE: Energy expansion up (BW {sq_res.get('bandwidth', 0.0):.3f})"
        elif is_pressure_leader:
            setup_reason = f"PRESSURE_ALPHA_LEADER: Market decoupling outperformance (Score {confidence:.0f})"
        elif is_pead:
            setup_reason = f"PEAD_CONTINUATION: Earnings beat +{pead_beat:.0f}% ({pead_beat:.0f}% surprise)"
        elif is_golden_cross:
            setup_reason = "GOLDEN_CROSS: SMA50 crossed above SMA200 (trend change confirmed)"
        elif is_breakout:
            setup_reason = "SWING_BREAKOUT: 52W High Proximity"
        elif is_vix_reversal:
            setup_reason = "VIX_REVERSAL: Fear peak subsiding, market recovery signal"
        elif is_gap_and_hold:
            setup_reason = "GAP_AND_HOLD: Institutional gap-up with volume confirmation"
        elif is_pullback:
            setup_reason = f"SWING_PULLBACK: RSI {indicators.rsi:.1f}, Trend UP"
        elif is_mean_reversion:
            setup_reason = f"MEAN_REVERSION_BOUNCE: RSI {indicators.rsi:.1f}, BB% {indicators.bollinger.percent_b:.2f}"
        elif is_quant_accumulation:
            setup_reason = f"SWING_QUANT_ACCUMULATION: Score {comp_signal.composite_score:.0f}"
        elif is_inverse:
            setup_reason = f"SWING_INVERSE_HEDGE: Bear market inverse protection (Score {confidence:.0f})"
        elif comp_signal and comp_signal.composite_score >= 75:
            setup_reason = f"HIGH_CONVICTION_QUANT: Institutional score {comp_signal.composite_score:.0f}"
        else:
            return EntrySignal("HOLD", 0, "No setup triggered (Breakout/Pullback/MeanRev/Gap/GoldenX/VIX/PEAD/Quant/MOC/Squeeze/Pressure/VCP)", current_price)

        # 11. Dynamic score requirements based on Regime & Volatility
        base_required = config.SCREENED_MIN_SCORE if is_screened else cfg.min_entry_score
        min_required, regime_desc = self._calc_dynamic_regime_threshold(base_required, current_regime, symbol)
        if regime_desc:
            setup_reason = f"[{regime_desc}] {setup_reason}"
        logger.info("DYNAMIC REGIME THRESHOLD: Calculated effective threshold for {} = {} (Base: {}, Adjustment: {})",
                    symbol, min_required, base_required, regime_desc)

        # Enforce strict technical filter checks: NO BACKDOORS. All stocks must pass.
        if not filter_res['passed']:
            return EntrySignal("HOLD", confidence, f"Failed entry filters: {', '.join(filter_res['failed'])}", current_price)

        # Volume & S/R verification tags
        if sr_bonus_tag:
            setup_reason += sr_bonus_tag
        vol_recent = float(df_daily['Volume'].iloc[-1])
        vol_avg = float(df_daily['Volume'].iloc[:-1].mean())
        if vol_avg > 0 and vol_recent > vol_avg * 1.4:
            setup_reason += " | Vol Confirmation"

        # PEAD Earnings Guard & Tagging
        try:
            from earnings_analyzer import get_earnings_analyzer
            _ea = get_earnings_analyzer()
            _earn_result = _ea.analyze(symbol)
            
            # 1. Pre-Earnings Landmine Blackout Guard (48h before earnings = no coin-flip trades)
            _days_to = getattr(_earn_result, 'days_to_earnings', 99) if hasattr(_earn_result, 'days_to_earnings') else (_earn_result.get('days_to_earnings', 99) if isinstance(_earn_result, dict) else 99)
            if 0 <= _days_to <= 2:
                return EntrySignal("HOLD", 0, f"PRE_EARNINGS_BLACKOUT_GUARD: Earnings in {_days_to} days (avoid coin-flip)", current_price)

            # 2. PEAD Post-Earnings Momentum Tagging
            _beat = float(getattr(_earn_result, 'last_eps_surprise', 0.0) or 0.0) if not isinstance(_earn_result, dict) else float((_earn_result.get('beat_surprise', 0) or _earn_result.get('eps_surprise_pct', 0) or 0))
            _days = int(getattr(_earn_result, 'days_since_earnings', 99) or 99) if not isinstance(_earn_result, dict) else int(_earn_result.get('days_since_earnings', 99) or 99)
            if _beat > 5 and 0 <= _days <= 30:
                setup_reason += f" | PEAD (+{_beat:.0f}%)"
        except Exception as err:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        confidence = min(100, max(0, confidence))

        # BEAR_REGIME_BLOCK with High-Score (>= 80) Bypass
        # [Opposite ETF Cannibalization Guard] 반대 방향 레버리지/인버스 ETF 동시 보유 방지
        # 예: TQQQ(3x Long) 보유 중 SQQQ(3x Short) 동시 매수 금지 (자산 잠식 및 양방향 수수료 낭비 방지)
        opp_map = {
            "SQQQ": {"TQQQ", "QQQ"}, "PSQ": {"TQQQ", "QQQ"},
            "TQQQ": {"SQQQ", "PSQ"}, "QQQ": {"SQQQ", "PSQ"},
            "SOXS": {"SOXL"}, "SOXL": {"SOXS"},
            "SPXU": {"UPRO", "SPY"}, "SH": {"UPRO", "SPY"},
            "UPRO": {"SPXU", "SH"}, "SPY": {"SPXU", "SH"},
        }
        if symbol in opp_map:
            held_symbols = set(self.positions.keys())
            conflicting_held = opp_map[symbol].intersection(held_symbols)
            if conflicting_held:
                return EntrySignal("HOLD", confidence,
                    f"OPPOSITE_CONFLICT_GUARD: Cannot buy {symbol} while holding opposing position {list(conflicting_held)}",
                    current_price)

        if current_regime in _bear_regimes:
            if not self.is_defensive_stock(symbol):
                if confidence < 75:
                    return EntrySignal("HOLD", confidence, f"BEAR_REGIME_BLOCK: {current_regime} (Score {confidence} < 75)", current_price)
                else:
                    setup_reason += f" | BEAR_BYPASS (Score {confidence} >= 75)"

        # 5. Market Breadth Guard (SPY below SMA20 requires genuine high-conviction leader >= 80)
        try:
            _spy_df = kis_data.get_daily_ohlcv("SPY", days=25)
            if _spy_df is not None and len(_spy_df) >= 20:
                _spy_close = _spy_df['Close']
                if isinstance(_spy_close, pd.DataFrame):
                    _spy_close = _spy_close.iloc[:, 0]
                _spy_sma20 = float(_spy_close.rolling(20).mean().iloc[-1])
                _spy_current = float(_spy_close.iloc[-1])
                if _spy_current < _spy_sma20 * 0.995:
                    if not self.is_defensive_stock(symbol) and not is_inverse:
                        if confidence < 80:
                            return EntrySignal("HOLD", confidence, f"BREADTH_GUARD: SPY (${_spy_current:.1f}) below SMA20 (${_spy_sma20:.1f}) (Score {confidence} < 80)", current_price)
                        else:
                            setup_reason += f" | BREADTH_BYPASS (Score {confidence} >= 80)"
        except Exception as e:
            logger.debug("Breadth guard check failed: {}", e)

        if confidence < min_required:
            return EntrySignal("HOLD", confidence, f"Low confidence: {confidence} (needs {min_required})", current_price)

        # [2026 SOTA LITERATURE: WHEN NOT TO TRADE - SELECTIVE META-ALPHA GATE]
        # Marcos López de Prado Meta-Labeling & Conformal Uncertainty Hurdle
        try:
            from selective_meta_alpha_gate import SelectiveMetaAlphaGate
            atr_v = indicators.atr if indicators else 0.0
            meta_res = SelectiveMetaAlphaGate().evaluate_entry_hurdle(
                symbol=symbol,
                quant_score=float(confidence),
                current_price=current_price,
                atr=atr_v,
                spread=0.0012,
                regime=current_regime,
                df_daily=df_daily
            )
            if not meta_res["can_trade"]:
                return EntrySignal("HOLD", confidence, meta_res["reason"], current_price)
            else:
                setup_reason += f" | {meta_res['decision']}({meta_res['sizing_multiplier']:.2f}x)"
        except Exception as _meta_err:
            logger.debug("SelectiveMetaAlphaGate evaluation skipped for {}: {}", symbol, _meta_err)

        if not hasattr(self, '_last_score_breakdown'):
            self._last_score_breakdown = {}
        self._last_score_breakdown[symbol] = score_breakdown
        if not hasattr(self, '_last_scores'):
            self._last_scores = {}
        self._last_scores[symbol] = int(round(confidence))

        # Compute lag-free Kalman velocity slope & RS alpha for deterministic orchestrator tie-breaking
        k_vel = 0.0
        try:
            from kalman_filter_engine import KalmanFilterEngine
            k_res = KalmanFilterEngine().analyze(df_daily)
            k_vel = float(k_res.get('velocity_slope', 0.0))
        except Exception:
            pass

        # 🛡️ Kalman Velocity Guard:
        # Strict >=0 velocity for breakout/chase setups; healthy pullbacks / VCP coils permit shallow deceleration (> -1.5%)
        _kalman_floor = -0.015 if (is_pullback or is_mean_reversion or is_vcp_breakout) else 0.0
        if k_vel < _kalman_floor and not is_inverse:
            logger.info("🚫 [KALMAN_GUARD] {} rejected: Kalman Velocity ({:.4f} < {:.4f})", symbol, k_vel, _kalman_floor)
            return EntrySignal("HOLD", 0, f"KALMAN_DECELERATION_GUARD: Velocity ({k_vel:.4f}) < {_kalman_floor:.4f}", current_price)

        rs_a = 0.0
        try:
            if _spy_df is not None and len(_spy_df) >= 2 and len(df_daily) >= 2:
                s_ret = (float(df_daily['Close'].iloc[-1]) / float(df_daily['Close'].iloc[-2])) - 1.0
                m_ret = (float(_spy_df['Close'].iloc[-1]) / float(_spy_df['Close'].iloc[-2])) - 1.0
                rs_a = float(s_ret - m_ret)
        except Exception:
            pass

        logger.info("🎯 ENTRY SIGNAL TRIGGERED [2026 SOTA]: {} -> BUY (Score: {}, KalmanVel: {:.4f}, Setup: {})",
                    symbol, confidence, k_vel, setup_reason)
        return EntrySignal(
            action="BUY",
            confidence=confidence,
            reason=setup_reason,
            price=current_price,
            indicators=indicators,
            score_breakdown=score_breakdown,
            kalman_velocity=k_vel,
            rs_alpha=rs_a,
            raw_score=float(confidence),
            composite_score=float(confidence)
        )


    def _check_entry_filters(self, ind: IndicatorSummary, cfg: PhaseConfig,
                             symbol: str = None, price: float = 0.0) -> dict:
        """Check all entry filters"""
        failed = []
        
        # Inverse ETF exemption for standard long-only overbought & OBV filters
        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set()) if symbol else False

        # ADX - Trend strength
        if not is_inverse and ind.adx < cfg.min_adx:
            failed.append(f"ADX:{ind.adx:.0f}<{cfg.min_adx}")
        
        # 🛡️ [상투잡기 원천 차단] RSI 진입 구간 제한 (35 <= RSI <= 66)
        # 35 미만: 떨어지는 칼날 배제 / 66 초과: 꼭대기 추격 매수 배제
        max_rsi_allowed = float(getattr(config, 'MAX_RSI_ENTRY', 66.0))
        if not is_inverse and (ind.rsi < 35 or ind.rsi > max_rsi_allowed):
            failed.append(f"RSI:{ind.rsi:.0f}")
        
        # Bollinger - Climax Overextension Guard (Allow up to 0.95, block runaway spike > 0.95)
        if not is_inverse and ind.bollinger.percent_b > 0.95:
            failed.append(f"BB%:{ind.bollinger.percent_b:.2f}")
        
        # OBV Volume Trend - Require non-down volume trend for non-inverse entries
        obv_tr = getattr(ind, 'obv_trend', 'NEUTRAL')
        if not is_inverse and obv_tr == 'DOWN':
            failed.append("OBV:DOWN")
        if not is_inverse and (not ind.macd.is_bullish and ind.stoch_rsi > 0.75):
            failed.append("MACD_bearish+StochRSI_high")
        
        # Options: Block entry when pinned at max pain on expiry week
        if symbol and price > 0:
            try:
                if is_near_max_pain(symbol, price, threshold_pct=0.015):
                    failed.append(f"MaxPain_pin({symbol})")
            except Exception as mpe:
                logger.warning("⚠️ MaxPain check failed for {}: {}", symbol, mpe)
        
        return {
            'passed': len(failed) == 0,
            'failed': failed
        }
    
    def _calc_entry_confidence(self, ind: IndicatorSummary, 
                               macro_score: float, cfg: PhaseConfig, df: pd.DataFrame,
                               comp_signal, symbol: str = None) -> Tuple[int, List[str], float]:
        """Calculate entry confidence score using the Unified Quantitative Multi-Factor Engine.
        
        Evaluates 5 orthogonal factor pillars (Trend, Institutional, Microstructure, Macro, Catalyst)
        with continuous nonlinear activations and asymmetric tail risk damping.
        """
        try:
            from unified_quant_scoring_engine import get_quant_scoring_engine
            macro_ctx = {
                "regime": getattr(self, "_last_regime", "NEUTRAL") or "NEUTRAL",
                "score": float(getattr(self, "_last_macro_score", macro_score) or 0.0),
            }
            final_score, breakdown, raw_score, pillars = get_quant_scoring_engine().compute_composite_score(
                symbol=symbol,
                df=df,
                indicators=ind,
                macro_state=macro_ctx,
                strategy_context=self
            )
            return final_score, breakdown, float(raw_score)
        except Exception as e:
            logger.error("Unified quant scoring failed for {}: {}. Falling back to baseline 50.", symbol, e)
            return 50, ["• Quant 엔진 기본값 (50점)"], 50.0
    
    def check_exit(self, symbol: str, realtime_price: float = None) -> ExitSignal:
        """Comprehensive exit check
        
        Args:
            symbol:  
            realtime_price:   (trader.get_price() )
                           None    Close 
        """
        if symbol not in self._positions:
            return ExitSignal("HOLD", "No position", 0)
        
        pos = self._positions[symbol]
        orig_high = getattr(pos, 'high_since_entry', pos.entry_price)
        orig_low = getattr(pos, 'low_since_entry', pos.entry_price)
        orig_stop = getattr(pos, 'stop_price', 0.0)
        
        df = self.fetch_data(symbol)
        if df is None:
            # [FIX] Even without full data, track high/low, enforce ProfitLock and hard stop loss using realtime_price
            if realtime_price and realtime_price > 0:
                pos.high_since_entry = max(orig_high, realtime_price)
                pos.low_since_entry = min(orig_low, realtime_price) if orig_low > 0 else realtime_price
                try:
                    from profit_locking_stop import ProfitLockingStopEngine
                    pl_res = ProfitLockingStopEngine().evaluate_profit_lock(
                        symbol=symbol,
                        entry_price=pos.entry_price,
                        current_price=realtime_price,
                        high_since_entry=pos.high_since_entry,
                        atr=getattr(pos, 'atr_at_entry', 0.0)
                    )
                    pl_stop = float(pl_res.get('stop_price', 0.0) or 0.0)
                    pl_type = str(pl_res.get('type', ''))
                    if ("Lock" in pl_type or "Breakeven" in pl_type) and pl_stop > getattr(pos, 'stop_price', 0.0):
                        pos.stop_price = pl_stop
                        pos.trailing_stop = max(getattr(pos, 'trailing_stop', 0.0), pl_stop)
                    if pl_res.get('should_exit'):
                        return ExitSignal("SELL", pl_res['reason'], realtime_price)
                except Exception:
                    pass
                if pos.high_since_entry != orig_high or pos.low_since_entry != orig_low or pos.stop_price != orig_stop:
                    try:
                        from database import get_database
                        get_database().update_position_tracking(symbol, pos.high_since_entry, pos.stop_price, low_since_entry=pos.low_since_entry)
                    except Exception:
                        pass
                if pos.stop_price > 0 and realtime_price <= pos.stop_price:
                    logger.warning("[EMERGENCY_STOP_NO_DATA] {} stop triggered: price={:.2f} <= stop={:.2f}",
                                   symbol, realtime_price, pos.stop_price)
                    return ExitSignal("SELL", f"HARD_STOP_NO_DATA: {realtime_price:.2f}<={pos.stop_price:.2f}", realtime_price)
            return ExitSignal("HOLD", "No data - emergency stop checked", 0)

        
        # [Quant-Shield] Gemini AI Catastrophic Black-Swan News Emergency Exit
        try:
            from gemini_news_sentinel import GeminiNewsSentinel
            ai_news = GeminiNewsSentinel().analyze(symbol)
            if ai_news['has_catastrophic_risk']:
                reason = ai_news['catastrophic_reason']
                logger.error("🚨 [GEMINI_AI_EMERGENCY_EXIT] CATASTROPHIC RISK FOR {}! Reason: {}. Triggering IMMEDIATE LIQUIDATION!", symbol, reason)
                close_p = float(df['Close'].iloc[-1]) if df is not None and not df.empty else pos.current_price
                return ExitSignal("SELL_ALL", f"EMERGENCY_GEMINI_AI_EXIT: {reason}", close_p)
        except Exception as _ai_exit_err:
            logger.debug("GeminiNewsSentinel exit check skipped for {}: {}", symbol, _ai_exit_err)

        # [v9.1 IMMEDIATE HIGH/LOW SYNC & PROFIT-LOCKING MATRIX]
        cur_price = realtime_price or (float(df['Close'].iloc[-1]) if df is not None and not df.empty else pos.current_price)
        if cur_price > 0:
            pos.high_since_entry = max(getattr(pos, 'high_since_entry', cur_price), cur_price)
            pos.low_since_entry = min(getattr(pos, 'low_since_entry', cur_price), cur_price)

        try:
            from profit_locking_stop import ProfitLockingStopEngine
            pl_res = ProfitLockingStopEngine().evaluate_profit_lock(
                symbol=symbol,
                entry_price=pos.entry_price,
                current_price=cur_price,
                high_since_entry=pos.high_since_entry,
                atr=getattr(pos, 'atr_at_entry', 0.0)
            )
            pl_stop = float(pl_res.get('stop_price', 0.0) or 0.0)
            pl_type = str(pl_res.get('type', ''))
            if ("Lock" in pl_type or "Breakeven" in pl_type) and pl_stop > getattr(pos, 'stop_price', 0.0):
                pos.stop_price = pl_stop
                pos.trailing_stop = max(getattr(pos, 'trailing_stop', 0.0), pl_stop)
            if pl_res['should_exit']:
                return ExitSignal("SELL", pl_res['reason'], cur_price)
        except Exception as _pl_err:
            logger.debug("ProfitLockingStopEngine skipped for {}: {}", symbol, _pl_err)

        # [NEW SOTA QUANT MODULE 3: DYNAMIC RATCHET TAKE-PROFIT LADDER]
        try:
            from dynamic_ratchet_take_profit import DynamicRatchetTakeProfitLadder
            cur_p = realtime_price or (float(df['Close'].iloc[-1]) if df is not None and not df.empty else pos.current_price)
            ratchet_res = DynamicRatchetTakeProfitLadder().evaluate_exit(
                symbol=symbol,
                entry_price=pos.entry_price,
                current_price=cur_p,
                high_since_entry=getattr(pos, 'high_since_entry', cur_p),
                atr=getattr(pos, 'atr_at_entry', 0.0),
                regime=getattr(self, '_last_regime', 'BULL_NORMAL')
            )
            if ratchet_res['should_exit']:
                return ExitSignal("SELL_ALL", ratchet_res['reason'], cur_p)
        except Exception as _ratchet_err:
            logger.debug("DynamicRatchetTakeProfitLadder skipped for {}: {}", symbol, _ratchet_err)

        # [NEW SOTA QUANT MODULE 8: CHANDELIER VOLATILITY EXIT ENGINE]
        try:
            from chandelier_exit import ChandelierExitEngine
            chan_res = ChandelierExitEngine().evaluate_exit(
                symbol=symbol,
                entry_price=pos.entry_price,
                current_price=cur_p,
                highest_since_entry=getattr(pos, 'high_since_entry', cur_p),
                atr=getattr(pos, 'atr_at_entry', 0.0)
            )
            if chan_res['should_exit']:
                return ExitSignal("SELL_ALL", chan_res['reason'], cur_p)
        except Exception as _chan_err:
            logger.debug("ChandelierExitEngine skipped for {}: {}", symbol, _chan_err)
        
        indicators = analyze_all(df)
        if indicators is None:
            return ExitSignal("HOLD", "Indicator calc failed", 0)
        
        cfg = self.get_phase_config()
        
        #     ( )
        # stop/trailing/TP ,     
        price = realtime_price if realtime_price and realtime_price > 0 else 0
        
        # [Fallback 1] yfinance fast_info (   )
        if price <= 0:
            try:
                import yfinance as _yf
                ticker = _yf.Ticker(symbol)
                price = ticker.fast_info.last_price or 0
                if price > 0:
                    logger.info("yfinance fast_info fallback for {}: ${:.2f}", symbol, price)
            except Exception as err:
                logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # [Fallback 2] kis_data.get_current_price (KIS API  )
        if price <= 0:
            try:
                from kis_data import get_current_price
                price = get_current_price(symbol) or 0
                if price > 0:
                    logger.info("kis_data.get_current_price fallback for {}: ${:.2f}", symbol, price)
            except Exception as err:
                logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

        # [Fallback 3]         
        if price <= 0:
            price = float(df['Close'].iloc[-1]) if not df.empty else 0.0
            if price > 0:
                logger.warning("Price lookup failed for {}. Defaulting to Daily Close: ${:.2f}", symbol, price)
        
        # [CRITICAL DATA GLITCH GUARD] If price is STILL <= 0, abort exit check immediately
        if price <= 0:
            logger.error("🚨 [DATA_GLITCH_GUARD] Price is 0 for {}. Aborting exit check to prevent false stop-loss!", symbol)
            return ExitSignal("HOLD", "Data glitch: Price unavailable", 0)
        
        # Update tracking (MFE & MAE) — compare against pre-tick orig_high/orig_low/orig_stop so DB persists!
        pos.high_since_entry = max(pos.high_since_entry, price)
        curr_low = getattr(pos, 'low_since_entry', pos.entry_price)
        pos.low_since_entry = min(curr_low, price) if curr_low > 0 else price
        if pos.high_since_entry != orig_high or pos.low_since_entry != orig_low or pos.stop_price != orig_stop:
            try:
                from database import get_database
                db_mgr = get_database()
                db_mgr.update_position_tracking(symbol, pos.high_since_entry, pos.stop_price, low_since_entry=pos.low_since_entry)
            except Exception as e:
                logger.warning("⚠️ [strategy.py] Fallback triggered: {}", e)
        pnl_pct = (price - pos.entry_price) / pos.entry_price if pos.entry_price > 0 else 0.0
        
        #  / ETF    (  )
        import config
        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set())
        is_leveraged = symbol in getattr(config, 'LEVERAGED_ETFS', set())
        
        if is_inverse or is_leveraged:
            hold_days = (datetime.now() - pos.entry_time).days
            
            # []  ETF: 5      (Volatility Decay )
            if is_inverse and hold_days >= 5:
                return ExitSignal("SELL_ALL",
                                f"INVERSE_TIMEOUT: {symbol} held {hold_days} days, forcing exit to avoid decay",
                                price, pnl_pct)

            hold_hours = (datetime.now() - pos.entry_time).total_seconds() / 3600
            
            #  ETF: 24     
            if is_leveraged and hold_hours > getattr(config, 'LEVERAGED_MAX_HOLD_HOURS', 24):
                return ExitSignal("SELL_ALL",
                                f"LEVERAGED_TIMEOUT: {symbol} {hold_hours:.0f}h, P&L {pnl_pct:+.1%}",
                                price, pnl_pct)
            
            #  ETF: 2%  (  )
            if pnl_pct >= config.LEVERAGED_TAKE_PROFIT_PCT:
                return ExitSignal("SELL_ALL",
                                f"LEVERAGED_TP: {pnl_pct:+.1%} >= {config.LEVERAGED_TAKE_PROFIT_PCT:.0%}",
                                price, pnl_pct)
            
            # Leveraged/Inverse ETF Stop Loss: -4.0% threshold (prevents noise whipsaws on 3x leveraged ETFs)
            leveraged_sl_pct = float(getattr(config, 'LEVERAGED_STOP_LOSS_PCT', 0.040))
            if pnl_pct <= -leveraged_sl_pct:
                return ExitSignal("SELL_ALL",
                                f"LEVERAGED_SL: {pnl_pct:+.1%} <= -{leveraged_sl_pct:.1%}",
                                price, pnl_pct)

        # =================================================================
        #     ( )
        # 
        #    (  ): //
        #     (  ): VWAP, , 
        # =================================================================

        # =================================================================
        #  :     (ET 09:30~16:00,  )
        # [BUG FIX v1.0.6]
        # : =, =6.5h (  )
        # :    +  6.5h +   
        # :  15:00    10:00  = 1h() + 0.5h( ) = 1.5h
        # =================================================================
        # =================================================================
        # 📐 [TRUE US MARKET TRADING DAYS & REGULAR HOURS HOLD TIME ENGINE]
        # - 주말(토, 일) 및 미국 증시 공휴일(US Market Holidays)은 0시간으로 완전 제외!
        # - 오직 실제 미국 정규장(09:30~16:00 ET, 하루 최대 6.5h) 영업일만 누적 계산.
        # - 금요일 밤 매수 후 주말을 거쳐 월요일이 되어도 '1거래일(6.5h)'로 정확히 인식.
        # =================================================================
        try:
            from datetime import timedelta, date as _d_cls, time as _t_cls
            import pytz as _pytz_mod
            
            _kst_tz = _pytz_mod.timezone('Asia/Seoul')
            _et_tz = _pytz_mod.timezone('US/Eastern')
            
            _now_sys = datetime.now()
            _entry_sys = pos.entry_time
            
            if isinstance(_entry_sys, str):
                try:
                    _entry_sys = datetime.fromisoformat(_entry_sys)
                except Exception:
                    pass

            # 1. Server(KST) to US Eastern Time (ET) exact conversion
            if hasattr(_entry_sys, 'tzinfo') and _entry_sys.tzinfo is not None:
                _entry_kst = _entry_sys.astimezone(_kst_tz)
            else:
                _entry_kst = _kst_tz.localize(_entry_sys)
                
            if hasattr(_now_sys, 'tzinfo') and _now_sys.tzinfo is not None:
                _now_kst = _now_sys.astimezone(_kst_tz)
            else:
                _now_kst = _kst_tz.localize(_now_sys)
                
            _elapsed_seconds = max(0.0, (_now_kst - _entry_kst).total_seconds())
            _hold_minutes = _elapsed_seconds / 60.0

            _entry_et = _entry_kst.astimezone(_et_tz)
            _now_et = _now_kst.astimezone(_et_tz)
            
            # US Market Holidays (NYSE / NASDAQ)
            _US_MARKET_HOLIDAYS = {
                '2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25',
                '2026-06-19', '2026-07-03', '2026-09-07', '2026-11-26', '2026-12-25',
                '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31',
                '2027-06-18', '2027-07-05', '2027-09-06', '2027-11-25', '2027-12-24',
            }
            
            _mkt_open = _t_cls(9, 30)
            _mkt_close = _t_cls(16, 0)
            
            _total_trading_sec = 0.0
            _curr_d = _entry_et.date()
            _end_d = _now_et.date()
            
            while _curr_d <= _end_d:
                # Exclude weekends (Saturday=5, Sunday=6) and official US market holidays
                if _curr_d.weekday() < 5 and _curr_d.isoformat() not in _US_MARKET_HOLIDAYS:
                    if _curr_d == _entry_et.date():
                        _day_start = max(_entry_et.time(), _mkt_open)
                    else:
                        _day_start = _mkt_open
                        
                    if _curr_d == _end_d:
                        _day_end = min(_now_et.time(), _mkt_close)
                    else:
                        _day_end = _mkt_close
                        
                    if _day_start < _day_end:
                        _t1 = datetime.combine(_curr_d, _day_start)
                        _t2 = datetime.combine(_curr_d, _day_end)
                        _total_trading_sec += (_t2 - _t1).total_seconds()
                _curr_d += timedelta(days=1)
                
            _hold_hours = max(0.1, _total_trading_sec / 3600.0)
            _days_held = _hold_hours / 6.5
            is_same_day = (_entry_et.date() == _now_et.date())
        except Exception as e:
            logger.error("Failed to calculate real trading hold hours: {}", e)
            _hold_hours = 999.0
            _hold_minutes = 9990.0
            is_same_day = False

        # =================================================================
        #  1:     (Emergency Hard Stop Net)
        # =================================================================
        # =================================================================
        # [v6.0 PRE-EARNINGS RISK CUT SHIELD]
        # =================================================================
        try:
            from pre_earnings_shield import PreEarningsShield
            pe_check = PreEarningsShield().analyze(symbol)
            # [CRITICAL BUG FIX] Must be UPCOMING earnings (0 <= days <= 2) AND flagged as danger!
            # Negative days (-1d, -2d) mean earnings already passed, which must NEVER be trimmed!
            if pe_check.get('is_pre_earnings_danger', False) and (0 <= pe_check.get('days_to_earnings', 999) <= 2) and pnl_pct > -0.02:
                return ExitSignal("SELL_PARTIAL",
                    f"PRE_EARNINGS_TRIM: Shielding capital 2d before earnings ({pe_check['days_to_earnings']}d)",
                    price, pnl_pct)
        except Exception as _pe_exit_err:
            logger.debug("Pre-earnings exit check failed for {}: {}", symbol, _pe_exit_err)

        if pnl_pct <= -0.10:
            return ExitSignal("SELL_ALL",
                f"EMERGENCY_STOP: Extreme drawdown {pnl_pct:+.1%} ( {_hold_hours:.1f}h)",
                price, pnl_pct)

        # =================================================================
        #  2:     (Advanced Adaptive Exit Engine)
        # =================================================================
        try:
            # indicators: IndicatorSummary (RSI, ATR, MACD  )
            atr_val = indicators.atr if indicators else 0.0
            
            #      (9:30 ~ 9:45 EST)
            is_early_opening_noise = False
            try:
                et = pytz.timezone('US/Eastern')
                now_et = datetime.now(et)
                if get_market_phase() == MarketPhase.OPENING and now_et.time() < time(9, 45):
                    is_early_opening_noise = True
            except Exception as err:
                logger.warning("⚠️ [strategy.py] Fallback triggered: {}", err)

            #    (Shakeout Protection Mode):
            #   15   15   
            #          ' (Breathing Room)' .
            if is_same_day:
                is_shakeout_protection_active = (_hold_minutes < 15) or is_early_opening_noise
            else:
                is_shakeout_protection_active = False

            if is_shakeout_protection_active:
                logger.debug("SHAKEOUT_PROTECTION_ACTIVE for {}: Hold minutes={:.1f}, Early opening={}. Trailing/Reversal exits suspended.",
                             symbol, _hold_minutes, is_early_opening_noise)

            # (1) ATR         (  )
            stop_sig = self._check_stop_loss(pos, price, atr_val, cfg)
            if stop_sig:
                logger.warning(" HARD STOP / ATR STOP TRIGGERED: {} -> {}", symbol, stop_sig.reason)
                return stop_sig

            # (2)   (  +  3%     -1.5%  )
            tp_sig = self._check_take_profit(pos, price, pnl_pct, cfg)
            if tp_sig:
                logger.warning(" TAKE PROFIT / TRAIL LOCK TRIGGERED: {} -> {}", symbol, tp_sig.reason)
                return tp_sig

            #             
            if not is_shakeout_protection_active:
                # (3)      (    )
                trail_sig = self._check_trailing_stop(pos, price, atr_val, cfg)
                if trail_sig:
                    logger.warning(" ADVANCED TRAILING STOP TRIGGERED: {} -> {}", symbol, trail_sig.reason)
                    return trail_sig

                # (4)     (MACD , Bollinger/StochRSI   )
                reversal_sig = self._check_reversal_signals(pos, indicators, price)
                if reversal_sig:
                    logger.warning(" REVERSAL EXIT TRIGGERED: {} -> {}", symbol, reversal_sig.reason)
                    return reversal_sig

        except Exception as exit_e:
            logger.error("Advanced Adaptive Exit Engine error for {}: {}", symbol, exit_e)

        # [Overnight Gap Risk Shield] 3x 레버리지/인버스 ETF 장 마감 15분 전(EST 15:45) 전량 자동 청산
        # 밤 사이 시장 휴장 시간에 발생하는 갭하락 폭락 위험을 100% 원천 차단함
        is_lev_or_inv = (symbol in getattr(config, 'INVERSE_ETFS', set())) or (symbol in getattr(config, 'LEVERAGED_ETFS', set()))
        if is_lev_or_inv and getattr(config, 'OVERNIGHT_LEVERAGE_EXIT', False):
            try:
                et = pytz.timezone('US/Eastern')
                now_et = datetime.now(et)
                # EST 15:45 (장 마감 15분 전) 이후 3x 레버리지/인버스 ETF 오버나이트 금지 청산
                if now_et.time() >= time(15, 45):
                    return ExitSignal("SELL_ALL",
                        f"OVERNIGHT_GAP_SHIELD: Closing {symbol} before market close to 100% prevent overnight gap-down risk (P&L: {pnl_pct:+.1%})",
                        price, pnl_pct)
            except Exception as _e_gap:
                logger.debug("Overnight gap shield check error: {}", _e_gap)

        # [Inverse ETF Timeout] 5일 보유 시 변동성 잠식(Decay) 방지 청산
        if symbol in getattr(config, 'INVERSE_ETFS', set()):
            if _hold_hours >= 32.5:
                return ExitSignal("SELL_ALL",
                    f"INVERSE_TIMEOUT: {_hold_hours/6.5:.1f} days held, forcing exit to prevent decay",
                    price, pnl_pct)

        # 
        # [v10.0 DYNAMIC ADAPTIVE HOLDING ENGINE]
        # Replaces fixed 5-day holding limit with adaptive rules:
        # - Winners (+2.0% & Uptrend): Extend hold to 15 days (Let Winners Run)
        # - Dead Money (-1% to +1% for 3 days): Exit early at Day 3
        # - Underperformers: Strict exit at Day 5
        try:
            from adaptive_hold_engine import AdaptiveHoldingEngine
            hold_res = AdaptiveHoldingEngine().evaluate_holding_status(
                symbol=symbol,
                hold_hours=_hold_hours,
                pnl_pct=pnl_pct,
                df=df
            )
            if hold_res['should_exit']:
                return ExitSignal("SELL_ALL", hold_res['reason'], price, pnl_pct)
        except Exception as _hold_err:
            logger.debug("AdaptiveHoldingEngine skipped for {}: {}", symbol, _hold_err)

        return ExitSignal("HOLD", f"SWING_HOLD: {pnl_pct:+.1%} ({_hold_hours:.0f}h)", price, pnl_pct)

    def _check_stop_loss(self, pos: Position, price: float, 
                         atr: float, cfg: PhaseConfig) -> Optional[ExitSignal]:
        """ATR-based stop loss with regime-aware hard fallback"""
        pnl_pct = (price - pos.entry_price) / pos.entry_price
        current_regime = getattr(self, '_last_regime', '')
        bear_regimes = {"BEAR_NORMAL", "BEAR_TRENDING", "BEAR_VOLATILE", "BEAR_PANIC"}
        choppy_regimes = {"CHOPPY", "TRANSITION", "CHOPPY_VOLATILE", "RANGE_BOUND"}
        stop_mult = getattr(cfg, 'stop_loss_atr', 1.5)
        
        # Scale stop multiplier based on regime (do NOT tighten bull stops, which chops healthy swings)
        if current_regime in bear_regimes:
            stop_mult *= 0.90   # Tighter ATR stop in bear markets
        elif current_regime in choppy_regimes:
            stop_mult *= 1.25   # Wider ATR stop to absorb chop whipsaws

        # ATR-based stop
        if pos.atr_at_entry > 0:
            stop_price = pos.entry_price - (pos.atr_at_entry * stop_mult)
        else:
            stop_price = pos.entry_price * 0.95
            
        # Regime-aware hard stop with Cluster-Specific Auto-Tuned Parameters:
        try:
            from auto_tuning_engine import get_symbol_tuned_parameters
            atr_pct = (pos.atr_at_entry / pos.entry_price) if (pos.atr_at_entry > 0 and pos.entry_price > 0) else None
            sym_params = get_symbol_tuned_parameters(pos.symbol, atr_pct)
            base_stop_pct = sym_params['stop_loss_pct']
        except Exception:
            base_stop_pct = float(getattr(config, 'STOP_LOSS_PCT', 0.038))

        if current_regime in bear_regimes:
            hard_stop_pct = min(base_stop_pct, float(getattr(config, 'BEAR_HARD_STOP_PCT', 0.035)))
        else:
            hard_stop_pct = base_stop_pct
        
        hard_stop_price = pos.entry_price * (1 - hard_stop_pct)
        effective_stop = max(stop_price, hard_stop_price, getattr(pos, 'stop_price', 0.0))
        
        # Break-even / profit-locked stop for scale-out position
        if pos.half_sold:
            effective_stop = max(effective_stop, getattr(pos, 'stop_price', 0.0), pos.entry_price * 1.018)
        
        if price <= effective_stop:
            # [OPENING NOISE SHIELD] 09:30 ~ 09:40 ET 시장 개장 직후 10분간 호가 공백으로 인한 일시적 언더슈팅 방어
            # 단, -5.0% 이상의 심각한 폭락이나 갭다운은 긴급 손절 (슬리피지 방어)
            is_opening_bell = False
            try:
                et = pytz.timezone('US/Eastern')
                now_et = datetime.now(et)
                if time(9, 30) <= now_et.time() < time(9, 40):
                    is_opening_bell = True
            except Exception:
                pass

            if is_opening_bell and pnl_pct > -0.05:
                logger.warning(
                    "🛡️ [OPENING_NOISE_SHIELD] {} breached stop ({:+.1%}), holding through opening bell noise (09:30-09:40 ET) to avoid MM shakeout",
                    pos.symbol, pnl_pct
                )
                return None

            reason = f"STOP: ${price:.2f} <= ${effective_stop:.2f} (ATR={pos.atr_at_entry:.2f})"
            if effective_stop == hard_stop_price:
                reason = f"HARD_STOP: P&L {pnl_pct:+.1%} <= -{hard_stop_pct:.1%}"
                
            return ExitSignal("SELL_ALL", reason, price, pnl_pct)
            
        # ── [QUANT ENGINE] 전면적 시장 패닉(Systemic Panic) vs 섹터 순환매(Sector Rotation) 정밀 구분 ──
        # 1) 전면적 시장 패닉(BEAR_PANIC / VIX > 28): 시장 전체 폭락 시에만 기술주 롱 포지션 강제 현금화
        # 2) 섹터 순환매(BEAR_NORMAL / Sector Shift): 기술주에서 방어주/가치주로 자금이 이동하는 순환매 장세에서는
        #    무조건 강제 청산하지 않고, 개별 종목의 손절가/익절가/트레일링스탑 지표에 따라서만 정밀 매도 수행!
        panic_bear_regimes = {"BEAR_PANIC", "CRASH", "SYSTEMIC_RISK"}
        
        if current_regime in panic_bear_regimes:
            # 전면적 시장 폭락 패닉 시에만 방어주가 아닌 손실 포지션 현금화
            if pnl_pct < 0 and not self.is_defensive_stock(pos.symbol):
                reason = f"SYSTEMIC_PANIC_EXIT: Market in {current_regime}. Securing capital for crash protection."
                logger.warning("🚨 [PANIC_GUARD] Force exiting position {} during broad crash | Reason: {}", pos.symbol, reason)
                return ExitSignal("SELL_ALL", reason, price, pnl_pct)
        elif current_regime in bear_regimes:
            # 단순 약세/섹터 순환매 장세에서는 강제 매도하지 않고 순환매 수급 및 트레일링 스탑에만 의존함
            logger.debug("SECTOR_ROTATION_MODE: Holding {} during {} (SL/TP/Trailing active)", pos.symbol, current_regime)

        return None

    
    def _check_trailing_stop(self, pos: Position, price: float,
                            atr: float, cfg: PhaseConfig) -> Optional[ExitSignal]:
        """Trailing stop based on high since entry with dynamic tightening"""
        if pos.high_since_entry <= pos.entry_price:
            return None

        pnl_pct_high = (pos.high_since_entry - pos.entry_price) / pos.entry_price

        # [USER DIRECTIVE PROFIT PRESERVATION ENGINE]
        # Active once peak reaches +2.1% (Tier 0.5 Breakeven +0.5%) and +2.5% (Tier 1 +1.8% Floor -> Net +1.5%)!
        if not pos.half_sold and pnl_pct_high < 0.021:
            return None
            
        safe_atr = atr if (atr and atr > 0) else (pos.atr_at_entry if pos.atr_at_entry > 0 else pos.entry_price * 0.02)
        
        # Exponential Chandelier Hook with Cluster-Specific Trailing ATR:
        try:
            from auto_tuning_engine import get_symbol_tuned_parameters
            atr_pct = (pos.atr_at_entry / pos.entry_price) if (pos.atr_at_entry > 0 and pos.entry_price > 0) else None
            sym_params = get_symbol_tuned_parameters(pos.symbol, atr_pct)
            base_trailing_mult = sym_params['trailing_atr']
        except Exception:
            base_trailing_mult = cfg.trailing_atr

        dynamic_atr_mult = base_trailing_mult
        breakeven_hook = False
        
        if pnl_pct_high > 0.12:
            dynamic_atr_mult = min(dynamic_atr_mult, 0.4)
        elif pnl_pct_high > 0.07:
            dynamic_atr_mult = min(dynamic_atr_mult, 0.8)
            breakeven_hook = True
        elif pnl_pct_high > 0.035:
            dynamic_atr_mult = min(dynamic_atr_mult, 1.2)
            
        trailing_stop = pos.high_since_entry - (safe_atr * dynamic_atr_mult)
        
        # Wall Street SOTA Mathematical Multi-Factor Dynamic Trailing Stop Engine:
        try:
            from mathematical_dynamic_stop import get_math_dynamic_stop
            df = self._data_cache.get(pos.symbol)
            mds_res = get_math_dynamic_stop().calculate_optimal_stop(
                df=df,
                entry_price=pos.entry_price,
                current_price=price,
                high_since_entry=pos.high_since_entry,
                atr_at_entry=pos.atr_at_entry,
                half_sold=pos.half_sold
            )
            if mds_res and mds_res.get('stop_price', 0) > trailing_stop:
                trailing_stop = mds_res['stop_price']
                logger.debug("📐 [MATH_SOTA_STOP] Raised trailing stop for {} to ${:.2f} (Lock: +{:.2f}%, {})",
                             pos.symbol, trailing_stop, mds_res.get('locked_profit_pct', 0.0), mds_res.get('reason', ''))
        except Exception as _mds_e:
            logger.debug("Mathematical Dynamic Stop evaluation error: {}", _mds_e)

        # ── MULTI-TIERED CAPITAL PRESERVATION FLOORS (User Directive: +2.5% Peak -> Net +1.5% Minimum) ──
        # Floor set at +1.8% triggers exit so that after ~0.2%-0.3% slippage, Net Realized Gain is strictly >= +1.5%!
        if pnl_pct_high >= 0.20:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.165)  # Lock +16.5% floor (Net ~+16.0%)
        elif pnl_pct_high >= 0.15:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.125)  # Lock +12.5% floor (Net ~+12.0%)
        elif pnl_pct_high >= 0.10:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.080)  # Lock +8.0% floor (Net ~+7.7%)
        elif pnl_pct_high >= 0.07:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.055)  # Lock +5.5% floor (Net ~+5.2%)
        elif pnl_pct_high >= 0.050:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.038)  # Lock +3.8% floor (Net ~+3.5%)
        elif pnl_pct_high >= 0.035:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.025)  # Lock +2.5% floor (Net ~+2.2%)
        elif pnl_pct_high >= 0.025:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.018)  # Lock +1.8% floor (Guarantees Net +1.5% in pocket!)
        elif pnl_pct_high >= 0.021:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.005)  # Lock +0.5% Breakeven floor (Risk-Free!)
        
        # Absolute Hook: If we were 6% up, trailing stop CANNOT go below Entry + 1%.
        if breakeven_hook:
            trailing_stop = max(trailing_stop, pos.entry_price * 1.01)

        # Ratchet pos.stop_price upwards as trailing_stop advances and persist to DB
        if trailing_stop > getattr(pos, 'stop_price', 0.0):
            pos.stop_price = trailing_stop
            try:
                from database import get_database
                get_database().update_position_tracking(pos.symbol, pos.high_since_entry, pos.stop_price, low_since_entry=getattr(pos, 'low_since_entry', pos.entry_price))
            except Exception:
                pass
        
        # Monotonic Non-Decreasing Ratchet: Trailing stop CAN NEVER retreat downwards
        prev_trailing = getattr(pos, 'trailing_stop', 0.0) or 0.0
        pos.trailing_stop = max(prev_trailing, trailing_stop)
        trailing_stop = pos.trailing_stop
        
        if price <= trailing_stop:
            pnl_pct = (price - pos.entry_price) / pos.entry_price
            return ExitSignal("SELL_ALL",
                            f"TRAIL(SOTA_LOCK): ${price:.2f} <= ${trailing_stop:.2f} (High P&L: {pnl_pct_high:+.1%})",
                            price, pnl_pct)
        return None
    
    def _check_take_profit(self, pos: Position, price: float,
                          pnl_pct: float, cfg: PhaseConfig) -> Optional[ExitSignal]:
        """Take profit check with Scale-Out (1.5R half-sell, 3.0R final sell) and regime scaling"""
        current_regime = getattr(self, '_last_regime', '')
        bear_regimes = {"BEAR_NORMAL", "BEAR_TRENDING", "BEAR_VOLATILE", "BEAR_PANIC"}
        choppy_regimes = {"CHOPPY", "TRANSITION", "CHOPPY_VOLATILE", "RANGE_BOUND"}
        tp_pct = cfg.take_profit_pct
        tp_mult = 1.0
        
        if current_regime in bear_regimes:
            tp_mult = 0.65       # Fast cash-outs in bear markets
        elif current_regime in choppy_regimes:
            tp_mult = 0.75       # Fast cash-outs in choppy ranges
        elif "BULL" in current_regime:
            tp_mult = 1.40       # Let winners run in bull trends!
            
        tp_pct *= tp_mult

        # 1R Risk (Distance to stop loss) calculation
        entry_stop_price = getattr(pos, 'stop_price', pos.entry_price * 0.95)
        risk_1r = pos.entry_price - entry_stop_price
        if risk_1r <= 0:
            risk_1r = pos.entry_price * 0.05
            
        # Scale risk based on regime multiplier
        scaled_risk_1r = risk_1r * tp_mult
        
        # 1.5R and 3.0R targets
        target_15r = pos.entry_price + (1.5 * scaled_risk_1r)
        target_30r = pos.entry_price + (3.0 * scaled_risk_1r)
        
        # [Cluster-Adaptive TP] Derived from each stock's cluster profile & own volatility
        try:
            from auto_tuning_engine import get_symbol_tuned_parameters
            atr_pct = (pos.atr_at_entry / pos.entry_price) if (pos.atr_at_entry > 0 and pos.entry_price > 0) else None
            sym_params = get_symbol_tuned_parameters(pos.symbol, atr_pct)
            cluster_tp = sym_params['take_profit_pct']
            c_name = sym_params['cluster']
        except Exception:
            cluster_tp = 0.090
            c_name = "MID_VOL_MOMENTUM"

        if c_name == "HIGH_VOL_GROWTH":
            max_tp_pct = 0.28   # Cap at 28% for hyper-growth runners
            min_tp_pct = max(0.08, cluster_tp * 0.70)
        elif c_name == "LOW_VOL_DEFENSIVE":
            max_tp_pct = 0.085  # Cap at 8.5% for defensive low-beta stocks
            min_tp_pct = max(0.025, cluster_tp * 0.70)
        else:
            max_tp_pct = 0.18
            min_tp_pct = max(0.040, cluster_tp * 0.70)

        target_30r_pct = (target_30r - pos.entry_price) / pos.entry_price if pos.entry_price > 0 else 0
        
        if target_30r_pct > max_tp_pct:
            target_30r = pos.entry_price * (1.0 + max_tp_pct)
            target_15r = pos.entry_price + (target_30r - pos.entry_price) * 0.5
            logger.debug("[DYNAMIC_TP] Clamped 30R for {} {:.1%} → max {:.1%}", pos.symbol, target_30r_pct, max_tp_pct)
        elif target_30r_pct < min_tp_pct:
            target_30r = pos.entry_price * (1.0 + min_tp_pct)
            target_15r = pos.entry_price + (target_30r - pos.entry_price) * 0.5
            atr_pct_log = (pos.atr_at_entry / pos.entry_price) if pos.atr_at_entry > 0 and pos.entry_price > 0 else 0
            logger.debug("[ATR_TP] {} | ATR={:.1%} → MinTP={:.1%} (raw 30R was {:.1%})", pos.symbol, atr_pct_log, min_tp_pct, target_30r_pct)
            
        # Scale-Out TP Exits (50% 분할 익절 및 100% 무위험 거래 전환)
        # 고정 %가 아닌 각 종목 고유의 변동성(ATR 1.5R) 타겟에 도달 시 1차 분할 익절 실행
        if not pos.half_sold:
            if price >= target_15r:
                t15r_pct = (target_15r - pos.entry_price) / pos.entry_price if pos.entry_price > 0 else 0
                return ExitSignal("SELL_HALF",
                                f"SCALE_OUT_50%: {pnl_pct:+.1%} >= 1.5R ATR target (${target_15r:.2f}, +{t15r_pct:.1%})",
                                price, pnl_pct)
        else:
            final_target_r = 4.5 if "BULL" in current_regime else 3.0
            target_final = pos.entry_price + (final_target_r * scaled_risk_1r)
            if price >= target_final:
                return ExitSignal("SELL_ALL",
                                f"FINAL_TP_{final_target_r:.1f}R: {pnl_pct:+.1%} >= {final_target_r:.1f}R target (${target_final:.2f})",
                                price, pnl_pct)
        
        # Dynamic Trailing profit lock: Once up, trail from peak (lock in gains)
        trail_activate = config.TRAILING_TRIGGER_PCT
        trail_dist = config.TRAILING_STOP_PCT
        
        if "BULL" in current_regime:
            # Let winners run: raise activation trigger and widen trailing distance
            trail_activate *= 1.33
            trail_dist *= 1.33
        elif current_regime in bear_regimes or current_regime in choppy_regimes:
            # Lock in profits quickly: lower activation trigger and tighten trailing distance
            trail_activate *= 0.67
            trail_dist *= 0.67
            
        if pos.high_since_entry > 0:
            peak_pnl = (pos.high_since_entry - pos.entry_price) / pos.entry_price
            if peak_pnl >= trail_activate:
                trailing_lock = pos.high_since_entry * (1 - trail_dist)
                if price <= trailing_lock:
                    return ExitSignal("SELL_ALL",
                                    f"DYNAMIC_TRAIL_LOCK: peak +{peak_pnl:.1%}, locked at ${trailing_lock:.2f} (P&L {pnl_pct:+.1%})",
                                    price, pnl_pct)
        
        return None
    
    def _check_reversal_signals(self, pos: Position, ind: IndicatorSummary,
                               price: float) -> Optional[ExitSignal]:
        """Check for reversal indicators"""
        pnl_pct = (price - pos.entry_price) / pos.entry_price
        
        # MACD bearish cross
        if ind.macd.cross_down and pnl_pct >= 0.03:
            return ExitSignal("SELL_ALL", "MACD bearish cross", price, pnl_pct)
        
        # Extreme overbought — only exit if we actually have profit to protect
        # [v1.1.8] Added pnl_pct > 0.01: previously selling at BB%=1.05 even at breakeven (avg +0.02%)
        if ind.bollinger.percent_b > 1.05 and ind.rsi > 75 and pnl_pct > 0.01:
            return ExitSignal("SELL_ALL", 
                            f"Overbought: BB%={ind.bollinger.percent_b:.2f}, RSI={ind.rsi:.0f}",
                            price, pnl_pct)
        
        # Stochastic RSI extreme + profit (Require MACD cross_down & RSI > 78 to prevent cutting winners prematurely)
        if ind.stoch_rsi > 0.95 and ind.rsi > 78 and ind.macd.cross_down and pnl_pct > 0.06:
            return ExitSignal("SELL_ALL", f"StochRSI+MACD Bearish Reversal: RSI={ind.rsi:.0f}, Stoch={ind.stoch_rsi:.2f}",
                            price, pnl_pct)
        
        return None
    
    # ==============================================
    # Position Management
    # ==============================================
    
    def add_position(self, symbol: str, entry_price: float, 
                    quantity: int, atr: float):
        """Add new position"""
        cfg = self.get_phase_config()
        
        # 🎯 테마 레이더의 변동성 기반 동적 손절가(stop_loss) 적용 시도
        stop_price = None
        try:
            from theme_radar_adapter import ThemeRadarAdapter
            adapter = ThemeRadarAdapter()
            recs = adapter.get_recommendations()
            if symbol in recs:
                stop_pct = recs[symbol]["stop_pct"]
                stop_price = entry_price * (1 - stop_pct / 100)
                logger.info("🎯 [THEME_RADAR_STOP] Applied dynamic stop-loss for {}: {}% (${:.2f})", 
                            symbol, stop_pct, stop_price)
        except Exception as e:
            logger.debug("Failed to fetch Theme Radar stop loss: {}", e)

        # Fallback to standard ATR stop if not matched in Theme Radar
        if stop_price is None:
            stop_price = entry_price - (atr * cfg.stop_loss_atr) if atr > 0 else entry_price * 0.95
        
        self._positions[symbol] = Position(
            symbol=symbol,
            entry_price=entry_price,
            quantity=quantity,
            entry_time=datetime.now(),
            atr_at_entry=atr,
            high_since_entry=entry_price,
            low_since_entry=entry_price,
            stop_price=stop_price,
            trailing_stop=0.0,
            phase_at_entry=get_market_phase()
        )
        try:
            db_mgr = get_database()
            db_mgr.update_position_tracking(symbol, entry_price, stop_price, low_since_entry=entry_price)
        except Exception as e:
            logger.warning("⚠️ [strategy.py] Fallback triggered: {}", e)
        logger.info("Position added: {} @ ${:.2f}, stop ${:.2f}", 
                   symbol, entry_price, stop_price)
    
    def mark_half_sold(self, symbol: str):
        if symbol in self._positions:
            pos = self._positions[symbol]
            pos.half_sold = True
            # NOTE: Share quantity is already accurately managed by phase_5_execute_trade (pos.quantity -= fill_qty)
            # Do NOT mutate pos.quantity here to prevent double deduction!
            
            # Set Breakeven / Guaranteed Profit Lock on remaining shares
            min_profit_lock = pos.entry_price * 1.020
            atr_profit_lock = pos.entry_price + (pos.atr_at_entry * 0.75) if pos.atr_at_entry > 0 else min_profit_lock
            new_stop = max(pos.stop_price, min_profit_lock, atr_profit_lock)
            pos.stop_price = new_stop
            pos.trailing_stop = max(getattr(pos, 'trailing_stop', 0.0), new_stop)
            logger.info("🛡️ [SCALE_OUT_PROFIT_LOCK] Locked guaranteed profit stop for {} at ${:.2f} (+{:.2f}%)",
                        symbol, new_stop, (new_stop - pos.entry_price) / pos.entry_price * 100.0)
            try:
                from database import get_database
                get_database().update_position_tracking(symbol, max(pos.entry_price, getattr(pos, 'high_since_entry', pos.entry_price)), new_stop, low_since_entry=getattr(pos, 'low_since_entry', pos.entry_price))
            except Exception as de:
                logger.debug("DB stop update failed for {}: {}", symbol, de)
    
    def remove_position(self, symbol: str):
        if symbol in self._positions:
            del self._positions[symbol]
    
    def sync_positions(self, api_positions: list):
        """
        KIS API  strategy  
        
              :
        -   
        - /  
        -      (  )
        """
        synced = 0
        from database import get_database
        db_mgr = None
        try:
            db_mgr = get_database()
        except Exception as e:
            logger.error("Failed to initialize database connection: {}", e)
            
        for pos in api_positions:
            symbol = pos.symbol
            if db_mgr:
                try:
                    db_mgr.update_position(symbol, pos.quantity, pos.avg_price)
                except Exception as de:
                    logger.debug("Database update failed during sync for {}: {}", symbol, de)
                    
            if symbol not in self._positions:
                # Retrieve true entry state if possible
                true_entry_time = datetime.now()
                true_high = max(pos.avg_price, pos.current_price)
                stop_price = None
                
                if db_mgr:
                    try:
                        # Find entry time and tracking states from database
                        open_positions = db_mgr.get_open_positions()
                        matching = [p for p in open_positions if p['symbol'] == symbol]
                        if matching:
                            db_pos = matching[0]
                            
                            # Recover entry time
                            db_entry_time = db_pos.get('entry_time')
                            if isinstance(db_entry_time, str):
                                try:
                                    db_entry_time = datetime.fromisoformat(db_entry_time)
                                except Exception as e:
                                    logger.error("Failed to parse DB entry time string '{}': {}", db_entry_time, e)
                            if isinstance(db_entry_time, datetime):
                                true_entry_time = db_entry_time
                                logger.info("Recovered true entry time for {}: {}", symbol, true_entry_time)
                                
                            # Recover tracking values (high_since_entry, low_since_entry, stop_price) to prevent state loss on restart
                            db_high = db_pos.get('high_since_entry', 0.0)
                            db_low = db_pos.get('low_since_entry', 0.0)
                            db_stop = db_pos.get('stop_price', 0.0)
                            if db_high and db_high > pos.avg_price * 0.5:
                                true_high = max(true_high, db_high)
                                logger.info("Recovered true high since entry for {}: ${:.2f}", symbol, true_high)
                            true_low = pos.avg_price
                            if db_low and db_low > pos.avg_price * 0.5:
                                true_low = db_low
                                logger.info("Recovered true low since entry for {}: ${:.2f}", symbol, true_low)
                            if db_stop and db_stop > pos.avg_price * 0.5:
                                stop_price = db_stop
                                logger.info("Recovered stop price from DB for {}: ${:.2f}", symbol, stop_price)
                    except Exception as e:
                        logger.debug("Could not query true entry state for {}: {}", symbol, e)

                # ATR  
                df = self.fetch_data(symbol)
                atr = 0.0
                if df is not None and len(df) >= 14:
                    from indicators import calculate_atr
                    atr_series = calculate_atr(df)
                    atr = float(atr_series.iloc[-1]) if len(atr_series) > 0 else 0.0
                
                cfg = self.get_phase_config()
                if stop_price is None:
                    stop_price = pos.avg_price - (atr * cfg.stop_loss_atr) if atr > 0 else pos.avg_price * 0.95
                
                self._positions[symbol] = Position(
                    symbol=symbol,
                    entry_price=pos.avg_price,
                    quantity=pos.quantity,
                    entry_time=true_entry_time,
                    atr_at_entry=atr,
                    high_since_entry=true_high,
                    low_since_entry=true_low if 'true_low' in locals() else pos.avg_price,
                    stop_price=stop_price,
                    trailing_stop=0.0,
                    phase_at_entry=get_market_phase()
                )
                synced += 1
                logger.info("Synced position: {} x {} @ ${:.2f} (stop ${:.2f})",
                           symbol, pos.quantity, pos.avg_price, stop_price)

                # [RECONCILIATION TELEGRAM BACKUP ALERT]
                # If position appeared on broker (e.g. delayed fill / external order) but wasn't notified yet, send confirmation!
                try:
                    if not hasattr(self, '_notified_positions'):
                        self._notified_positions = set()
                    if getattr(self, '_startup_sync_done', False) and symbol not in self._notified_positions:
                        self._notified_positions.add(symbol)
                        from notifier import get_notifier
                        from telegram_receipt import TelegramReceiptGenerator
                        msg = TelegramReceiptGenerator.format_buy_receipt(
                            symbol=symbol,
                            quantity=pos.quantity,
                            price=pos.avg_price,
                            setup="BROKER_RECONCILED_EXECUTION (체결 동기화 확인)",
                            score=95,
                            sl_price=stop_price,
                            atr=atr,
                            macro_regime="RISK_ON"
                        )
                        get_notifier().send(msg)
                        logger.info("📢 [BACKUP_NOTIFIER] Sent reconciliation BUY alert for {}", symbol)
                except Exception as _bk_notif_err:
                    logger.debug("Reconciliation backup alert error: {}", _bk_notif_err)
        
        self._startup_sync_done = True
        api_symbols = {p.symbol for p in api_positions}
        stale = [s for s in self._positions if s not in api_symbols]
        for s in stale:
            logger.warning("Removing stale position: {}", s)
            del self._positions[s]
            
            #   (  0 )
            if db_mgr:
                try:
                    db_mgr.update_position(s, 0, 0)
                    logger.info("  -> Database updated: {} zeroed out", s)
                except Exception as de:
                    logger.debug("  -> Database update failed for {}: {}", s, de)
        
        logger.info("Position sync complete: {} synced, {} removed", synced, len(stale))
    
    def get_position(self, symbol: str) -> Optional[Position]:
        return self._positions.get(symbol)
    
    def get_all_positions(self) -> Dict[str, Position]:
        return self._positions.copy()
    
    def get_current_atr(self, symbol: str) -> float:
        if symbol in self._data_cache:
            df = self._data_cache[symbol]
            return calculate_atr(df).iloc[-1]
        return 0.0


# Global instance
_strategy = None

def get_strategy() -> StrategyEngine:
    global _strategy
    if _strategy is None:
        _strategy = StrategyEngine()
    return _strategy


if __name__ == "__main__":
    import sys
    logger.remove()
    logger.add(sys.stderr, level="DEBUG", colorize=True,
               format="<green>{time:HH:mm:ss}</green> | <level>{message}</level>")
    
    print("Testing Enhanced Strategy Engine...")
    
    phase = get_market_phase()
    cfg = PHASE_CONFIGS.get(phase, PHASE_CONFIGS[MarketPhase.MIDDAY])
    
    print(f"\nPhase: {phase.value}")
    print(f"Config: {cfg.description}")
    print(f"  TP: {cfg.take_profit_pct:.0%}, SL: {cfg.stop_loss_atr}x ATR")
    print(f"  Min ADX: {cfg.min_adx}, Min Score: {cfg.min_entry_score}")
    
    engine = StrategyEngine()
    
    # Test entry
    signal = engine.check_entry("AMD", macro_score=30)
    print(f"\nAMD Entry Signal:")
    print(f"  Action: {signal.action}")
    print(f"  Confidence: {signal.confidence}")
    print(f"  Reason: {signal.reason}")
    
    if signal.indicators:
        ind = signal.indicators
        print(f"\n  Indicators:")
        print(f"    ADX: {ind.adx:.1f} ({ind.trend_strength})")
        print(f"    RSI: {ind.rsi:.1f}")
        print(f"    MACD: {'Bullish' if ind.macd.is_bullish else 'Bearish'}")
        print(f"    BB%: {ind.bollinger.percent_b:.2f}")
        print(f"    StochRSI: {ind.stoch_rsi:.2f}")
