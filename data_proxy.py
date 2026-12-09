"""
Data Proxy for Monkey Patching yfinance
=========================================
This module intercepts calls to `yfinance.download` AND `yfinance.Ticker`
made by 70+ legacy modules and routes them to KIS API data.

Usage:
    Import this at the very top of your entry-point:
    import data_proxy
"""

import os
import yfinance as yf
from kis_data import download as kis_download
from loguru import logger
import pandas as pd
import time
import threading
try:
    import config
except ImportError:
    config = None

# Isolate yfinance SQLite cache directory per PID to prevent cross-process futex deadlocks
try:
    import yfinance.cache as yfc
    _yf_pid_dir = f"/tmp/py-yf-{os.getpid()}"
    os.makedirs(_yf_pid_dir, exist_ok=True)
    if hasattr(yfc, 'set_cache_location'):
        yfc.set_cache_location(_yf_pid_dir)
    if hasattr(yf, 'set_tz_cache_location'):
        yf.set_tz_cache_location(_yf_pid_dir)
except Exception as _ce:
    pass

# ============================================================
# PART 1: yf.download() Shim (기존)
# ============================================================

_cache = {}
_cache_expiry = 300  # 5 minutes
_download_locks = {}
_locks_lock = threading.Lock()

_original_yf_download = yf.download
_yf_call_count = 0
_yf_last_reset_time = time.time()
YF_CALL_LIMIT_PER_HOUR = 300  # Safe limit for yfinance fallback calls (KIS-only paths unaffected)

_yf_lock = threading.RLock()

def _safe_original_yf_download(tickers, *args, **kwargs):
    """
    Executes yfinance download with a strict circuit breaker to avoid IP bans.
    """
    global _yf_call_count, _yf_last_reset_time
    now = time.time()
    
    # Reset count every 1 hour (3600 seconds)
    if now - _yf_last_reset_time > 3600:
        _yf_call_count = 0
        _yf_last_reset_time = now
        logger.info("yfinance Circuit Breaker: Hourly counter reset.")
        
    if _yf_call_count >= YF_CALL_LIMIT_PER_HOUR:
        logger.error(f"yfinance Circuit Breaker TRIPPED! Call limit ({YF_CALL_LIMIT_PER_HOUR}/hour) exceeded. Blocking call for {tickers} to protect IP reputation.")
        return pd.DataFrame()
        
    # Enforce strict timeout to prevent indefinite socket hangs
    kwargs['timeout'] = 10
    
    with _yf_lock:
        _yf_call_count += 1
        logger.info(f"yfinance proxy call (Count: {_yf_call_count}/{YF_CALL_LIMIT_PER_HOUR}) for {tickers}")
        try:
            return _original_yf_download(tickers, *args, **kwargs)
        except Exception as e:
            logger.error(f"yfinance original download failed for {tickers}: {e}")
            return pd.DataFrame()

def _proxy_download(tickers, *args, **kwargs):
    """
    Intercepts yfinance download requests and routes them to kis_data.download.
    """
    period = kwargs.get('period', '3mo')
    interval = kwargs.get('interval', '1d')
    progress = kwargs.get('progress', False)
    auto_adjust = kwargs.get('auto_adjust', True)
    
    # All GICS Sector ETFs and Macro ETFs/Indices are bypassed to yfinance directly
    # to protect KIS API rate limits for target stock scans
    BYPASS_TICKERS = {
        "KRW=X", "TIP", "HYG", "TLT", "XLI", "XLF",
        "VIXY", "UUP", "LQD", "GLD", "SPY", "QQQ", "IWM", "USO", "BTC-USD", "CL=F",
        "CPER", "FXY", "EEM", "KBE", "^VIX", "^VIX3M", "^VVIX", "^TNX", "^IRX", "^GSPC", "^DJI", "^IXIC",
        "XLK", "XLV", "XLC", "XLY", "XLP", "XLE", "XLU", "XLRE", "XLB"
    }
    
    # Standardize cache key
    if isinstance(tickers, list):
        tickers_key = tuple(sorted(tickers))
    else:
        tickers_key = tickers

    cache_key = f"{tickers_key}_{period}_{interval}_{auto_adjust}"
    now = time.time()
    
    # Check if exact ticker, index (^), FX/Futures (=), or crypto (-USD) requires direct yfinance bypass
    if isinstance(tickers, str):
        parsed_syms = [s.strip().upper() for s in tickers.replace(",", " ").split() if s.strip()]
        is_bypass = any(s in BYPASS_TICKERS or s.startswith("^") or "=" in s or s.endswith("-USD") for s in parsed_syms)
    elif isinstance(tickers, list):
        is_bypass = any(
            (str(t).strip().upper() in BYPASS_TICKERS) or str(t).strip().startswith("^") or "=" in str(t) or str(t).strip().upper().endswith("-USD")
            for t in tickers
        )
    else:
        is_bypass = False

    # Dynamic Interval-Aware TTL:
    # - Minute bars expire fast (40s) for live freshness
    # - Bypassed daily macro/sector ETFs cache for 900s to avoid burning yfinance quota
    if interval in ['1m', '2m', '5m']:
        effective_expiry = 40
    elif interval in ['15m', '30m', '60m', '1h']:
        effective_expiry = 120
    elif is_bypass:
        effective_expiry = 900
    else:
        effective_expiry = _cache_expiry  # 300s for daily/historical
    
    # 1. Cache Check FIRST (Lock-free, fast path)
    if cache_key in _cache:
        cached_df, timestamp = _cache[cache_key]
        if now - timestamp < effective_expiry:
            return cached_df.copy()
            
    # Get or create re-entrant lock for this specific cache_key (prevents self-deadlock on nested proxy calls)
    with _locks_lock:
        if cache_key not in _download_locks:
            _download_locks[cache_key] = threading.RLock()
        lock = _download_locks[cache_key]
        
    with lock:
        now = time.time()
        # Double-check cache inside the lock
        if cache_key in _cache:
            cached_df, timestamp = _cache[cache_key]
            if now - timestamp < effective_expiry:
                return cached_df.copy()
                
        # 2. Non-bypassed KIS path
        if not is_bypass and ((isinstance(tickers, str)) or (isinstance(tickers, list) and len(tickers) == 1)):
            symbol = tickers[0] if isinstance(tickers, list) else tickers
            try:
                df = kis_download(tickers=symbol, period=period, interval=interval, 
                                  progress=progress, auto_adjust=auto_adjust)
                if df is not None and not df.empty:
                    _cache[cache_key] = (df.copy(), now)
                    return df
            except Exception as e:
                logger.error(f"DataProxy Error fetching KIS data for {symbol}: {e}")

        # 3. Bypassed macro/FX tickers or multiple tickers using original yfinance
        with _yf_lock:
            # Double-check cache under lock
            if cache_key in _cache:
                cached_df, timestamp = _cache[cache_key]
                if now - timestamp < effective_expiry:
                    return cached_df.copy()
                    
            df = _safe_original_yf_download(tickers, *args, **kwargs)
            if df is not None and not df.empty:
                _cache[cache_key] = (df.copy(), now)
                return df

            # [FAIL-SAFE REDUNDANCY] 복수 티커 다운로드 실패 시 개별 분해 복구 (쿼터 여유 있을 때 <= 12개만 허용)
            if (df is None or df.empty) and isinstance(tickers, list) and 1 < len(tickers) <= 12 and _yf_call_count < (YF_CALL_LIMIT_PER_HOUR - 40):
                logger.warning(f"⚠️ Multiple tickers download failed for {tickers}. Decomposing to individual fallbacks...")
                sub_dfs = {}
                for t in tickers:
                    tdf = _proxy_download(t, *args, **kwargs)
                    if tdf is not None and not tdf.empty:
                        sub_dfs[t] = tdf.copy()
                
                if sub_dfs:
                    try:
                        # yfinance 복수 다운로드의 MultiIndex 컬럼 형식(Metric, Ticker)을 에뮬레이션
                        for t, tdf in sub_dfs.items():
                            if not isinstance(tdf.columns, pd.MultiIndex):
                                tdf.columns = pd.MultiIndex.from_product([tdf.columns, [t]])
                        merged_df = pd.concat(list(sub_dfs.values()), axis=1)
                        _cache[cache_key] = (merged_df.copy(), now)
                        logger.info(f"✅ Successfully reconstructed MultiIndex DataFrame for {tickers} from fallbacks.")
                        return merged_df
                    except Exception as ce:
                        logger.error(f"Failed to concat individual fallbacks for {tickers}: {ce}")

            # --- yfinance download FAILED -> Attempt recovery for macro tickers ---
            symbol = tickers[0] if isinstance(tickers, list) else tickers
            if isinstance(symbol, str):
                symbol = symbol.upper()
                logger.warning(f"yfinance download failed for {symbol}. Attempting multi-source fallback recovery...")
                
                recovered_df = pd.DataFrame()
                days_back = 90
                # Resolve days_back from period
                if period == '1mo':
                    days_back = 30
                elif period == '3mo':
                    days_back = 90
                elif period == '6mo':
                    days_back = 180
                elif period == '1y':
                    days_back = 365
                
                try:
                    # 1. KIS API Fallback (for standard ETFs like SPY, GLD, TLT)
                    if not symbol.startswith("^") and symbol not in ["BTC-USD", "KRW=X", "CL=F"]:
                        logger.info(f"Attempting KIS API fallback download for {symbol}...")
                        df = kis_download(tickers=symbol, period=period, interval=interval, 
                                          progress=progress, auto_adjust=auto_adjust)
                        if df is not None and not df.empty:
                            recovered_df = df

                    # 2. Multi-source Fallbacks (Finnhub & FRED)
                    if recovered_df.empty:
                        # 2.1. Crypto Fallback
                        if symbol == "BTC-USD":
                            from finnhub_client import get_finnhub_client
                            fc = get_finnhub_client()
                            if fc.is_enabled():
                                res = fc.get_candles("BINANCE:BTCUSDT", category="crypto", days_back=days_back)
                                recovered_df = _parse_finnhub_candle(res)
                            if recovered_df.empty:
                                from fred_macro import get_fred_analyzer
                                fa = get_fred_analyzer()
                                if fa.is_enabled():
                                    recovered_df = fa.fetch_series_df("CBBTCUSD", limit=days_back * 2)
                                    
                        # 2.2. Oil Fallback (via USO ETF or FRED WTI Spot Price)
                        elif symbol == "CL=F":
                            from finnhub_client import get_finnhub_client
                            fc = get_finnhub_client()
                            if fc.is_enabled():
                                res = fc.get_candles("USO", category="stock", days_back=days_back)
                                recovered_df = _parse_finnhub_candle(res)
                            if recovered_df.empty:
                                from fred_macro import get_fred_analyzer
                                fa = get_fred_analyzer()
                                if fa.is_enabled():
                                    recovered_df = fa.fetch_series_df("DCOILWTICO", limit=days_back * 2)
                                    
                        # 2.3. Forex Fallback (Finnhub USD_KRW or FRED DEXKOUS)
                        elif symbol == "KRW=X":
                            from finnhub_client import get_finnhub_client
                            fc = get_finnhub_client()
                            if fc.is_enabled():
                                res = fc.get_candles("OANDA:USD_KRW", category="forex", days_back=days_back)
                                recovered_df = _parse_finnhub_candle(res)
                            if recovered_df.empty:
                                from fred_macro import get_fred_analyzer
                                fa = get_fred_analyzer()
                                if fa.is_enabled():
                                    recovered_df = fa.fetch_series_df("DEXKOUS", limit=days_back * 2)
                                    
                        # 2.4. VIX Fallback (FRED VIXCLS)
                        elif symbol in ["^VIX", "VIXY"]:
                            from fred_macro import get_fred_analyzer
                            fa = get_fred_analyzer()
                            if fa.is_enabled():
                                recovered_df = fa.get_vix_history(days_back=days_back)
                                
                        # 2.5. Standard Macro ETFs via Finnhub Stock
                        elif any(etf in symbol for etf in ["SPY", "TLT", "GLD", "TIP", "HYG", "UUP", "LQD", "XLI", "XLF", "XLK", "XLV", "XLC", "XLY", "XLP", "XLE", "XLU", "XLRE", "XLB"]):
                            from finnhub_client import get_finnhub_client
                            fc = get_finnhub_client()
                            if fc.is_enabled():
                                res = fc.get_candles(symbol, category="stock", days_back=days_back)
                                recovered_df = _parse_finnhub_candle(res)
                except Exception as recovery_err:
                    logger.error(f"Failed to recover {symbol} via fallback sources: {recovery_err}")
                
                if recovered_df is not None and not recovered_df.empty:
                    logger.info(f"SUCCESSFULLY recovered {symbol} macro DataFrame from backup sources (len={len(recovered_df)})")
                    _cache[cache_key] = (recovered_df.copy(), now)
                    return recovered_df
                    
            return pd.DataFrame()

def _parse_finnhub_candle(res: dict) -> pd.DataFrame:
    if not res or res.get("s") != "ok":
        return pd.DataFrame()
    try:
        df = pd.DataFrame({
            'Open': res['o'],
            'High': res['h'],
            'Low': res['l'],
            'Close': res['c'],
            'Volume': res['v']
        })
        df.index = pd.to_datetime(res['t'], unit='s')
        df.index.name = 'Date'
        df['Adj Close'] = df['Close']
        for col in df.columns:
            df[col] = df[col].astype('float64')
        return df.sort_index()
    except Exception as e:
        logger.error(f"Error parsing Finnhub candle JSON to DataFrame: {e}")
        return pd.DataFrame()

yf.download = _proxy_download

# ============================================================
# PART 2: yf.Ticker() Shim (신규 — 15+ 모듈 수정 없이 동작)
# ============================================================

import os
_CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
FUNDAMENTAL_CACHE_FILE = os.path.join(_CURRENT_DIR, "fundamental_cache.json")

def _load_fundamental_cache() -> dict:
    import json, os
    try:
        if os.path.exists(FUNDAMENTAL_CACHE_FILE):
            with open(FUNDAMENTAL_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.debug(f"Failed to load fundamental cache: {e}")
    return {}

def _save_fundamental_cache(cache: dict):
    import json
    try:
        with open(FUNDAMENTAL_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.debug(f"Failed to save fundamental cache: {e}")


class KISTickerProxy:
    """
    yf.Ticker() 대체 프록시 클래스.
    
    KIS API에서 제공하는 데이터로 최선의 결과를 반환하고,
    지원하지 않는 기능(옵션, 인사이더 등)은 빈 데이터로 안전하게 반환.
    
    지원 메서드:
    - .info → 현재가 + 가격 기반 메트릭
    - .history() → kis_data.download()
    - .options → 빈 리스트
    - .option_chain() → 빈 DataFrame
    - .institutional_holders → 빈 DataFrame
    - .insider_transactions → 빈 DataFrame
    - .earnings_history → 빈 DataFrame
    - .calendar → 빈 DataFrame
    """
    
    def __init__(self, symbol: str):
        self._symbol = symbol
        self._info_cache = None
        self._hist_cache = {}
    
    @property
    def info(self) -> dict:
        """주식 기본 정보 — yfinance, Finnhub, KIS API 및 캐시를 결합한 4단계 Fallback"""
        if self._info_cache is not None:
            return self._info_cache
            
        symbol = self._symbol.upper()
        now = time.time()
        
        # 1. 파일 캐시 체크
        file_cache = _load_fundamental_cache()
        if symbol in file_cache:
            entry = file_cache[symbol]
            if now - entry.get("timestamp", 0) < 86400:
                self._info_cache = entry.get("data")
                return self._info_cache

        info = {
            'symbol': symbol,
            'regularMarketPrice': 0.0,
            'previousClose': 0.0,
            'averageVolume': 0.0,
            'volume': 0.0,
            'marketCap': 0.0,
            'shortPercentOfFloat': 0.0,
            'institutionPercentHeld': 0.0,
            'insidersPercentHeld': 0.0,
            'earningsGrowth': 0.0,
            'revenueGrowth': 0.0,
            'trailingPE': 0.0,
            'forwardPE': 0.0,
            'pegRatio': 0.0,
            'priceToBook': 0.0,
            'priceToSalesTrailing12Months': 0.0,
            'trailingEps': 0.0,
            'profitMargins': 0.0,
            'returnOnEquity': 0.0,
            'debtToEquity': 0.0,
            'currentRatio': 0.0,
            'freeCashflow': 0.0,
            'beta': 1.0,
            'fiftyTwoWeekHigh': 0.0,
            'fiftyTwoWeekLow': 0.0,
            'sector': '',
        }
        
        resolved_layer = "default"
        
        # Layer 1: Live original yfinance (Skip for ETFs to avoid yfinance 404 errors)
        inverse_etfs = set()
        try:
            import config
            inverse_etfs = getattr(config, 'INVERSE_ETFS', set())
        except Exception:
            pass

        IS_ETF = symbol in {
            "SQQQ", "TQQQ", "SPY", "QQQ", "DIA", "IWM", "SOXL", "SOXS", "UVXY", "VIXY", 
            "GLD", "SLV", "USO", "UNG", "TLT", "IEF", "SHY", "HYG", "LQD", "BIL"
        } or symbol in inverse_etfs
        
        if not IS_ETF:
            try:
                orig_ticker_cls = getattr(yf, "_original_yf_Ticker", None) or getattr(yf, "_OriginalTicker", None)
                if orig_ticker_cls:
                    orig_ticker = orig_ticker_cls(symbol)
                    orig_info = orig_ticker.info
                    if orig_info and isinstance(orig_info, dict) and orig_info.get("trailingPE", 0) > 0:
                        for k, v in orig_info.items():
                            if k in info:
                                info[k] = v
                        info['sector'] = orig_info.get('sector', '')
                        resolved_layer = "yfinance"
            except Exception as e:
                logger.debug(f"Layer 1 (yfinance) failed for {symbol}: {e}")

        # Layer 2: Finnhub API Backup
        if resolved_layer == "default":
            try:
                from finnhub_client import get_finnhub_client
                fc = get_finnhub_client()
                if fc.is_enabled():
                    metrics_data = fc.get_basic_financials(symbol)
                    profile_data = fc.get_company_profile(symbol)
                    
                    if metrics_data and "metric" in metrics_data:
                        m = metrics_data["metric"]
                        
                        info['trailingPE'] = float(m.get("peTTM") or m.get("peBasicExclExtraTTM") or 0.0)
                        info['forwardPE'] = float(m.get("forwardPE") or 0.0)
                        info['pegRatio'] = float(m.get("pegTTM") or m.get("forwardPEG") or 0.0)
                        info['priceToBook'] = float(m.get("pb") or m.get("pbQuarterly") or m.get("pbAnnual") or 0.0)
                        info['priceToSalesTrailing12Months'] = float(m.get("psTTM") or m.get("psAnnual") or 0.0)
                        info['trailingEps'] = float(m.get("epsTTM") or m.get("epsBasicExclExtraItemsTTM") or 0.0)
                        
                        info['earningsGrowth'] = float(m.get("epsGrowthTTMYoy") or m.get("epsGrowthQuarterlyYoy") or 0.0) / 100.0
                        info['revenueGrowth'] = float(m.get("revenueGrowthTTMYoy") or m.get("revenueGrowthQuarterlyYoy") or 0.0) / 100.0
                        info['profitMargins'] = float(m.get("netProfitMarginTTM") or m.get("netProfitMarginAnnual") or 0.0) / 100.0
                        info['returnOnEquity'] = float(m.get("roeTTM") or m.get("roeRfy") or 0.0) / 100.0
                        
                        info['debtToEquity'] = float(m.get("totalDebt/totalEquityQuarterly") or m.get("totalDebt/totalEquityAnnual") or 0.0) * 100.0
                        info['currentRatio'] = float(m.get("currentRatioQuarterly") or m.get("currentRatioAnnual") or 0.0)
                        
                        info['fiftyTwoWeekHigh'] = float(m.get("52WeekHigh") or 0.0)
                        info['fiftyTwoWeekLow'] = float(m.get("52WeekLow") or 0.0)
                        info['marketCap'] = float(m.get("marketCapitalization") or 0.0) * 1000000.0
                        info['beta'] = float(m.get("beta") or 1.0)
                        
                        if profile_data:
                            info['sector'] = profile_data.get("finnhubIndustry", "")
                        
                        resolved_layer = "finnhub"
            except Exception as e:
                logger.debug(f"Layer 2 (Finnhub) failed for {symbol}: {e}")

        # Layer 3: KIS API price-detail Backup
        if resolved_layer == "default":
            try:
                import kis_data
                k_data = kis_data.get_fundamental_data(symbol)
                if k_data:
                    info['trailingPE'] = k_data.get("trailingPE", 0.0)
                    info['priceToBook'] = k_data.get("priceToBook", 0.0)
                    info['trailingEps'] = k_data.get("trailingEps", 0.0)
                    info['marketCap'] = k_data.get("marketCap", 0.0)
                    info['fiftyTwoWeekHigh'] = k_data.get("fiftyTwoWeekHigh", 0.0)
                    info['fiftyTwoWeekLow'] = k_data.get("fiftyTwoWeekLow", 0.0)
                    
                    pe = info['trailingPE']
                    pb = info['priceToBook']
                    if pe > 0 and pb > 0:
                        info['returnOnEquity'] = pb / pe
                        
                    resolved_layer = "kis_detail"
            except Exception as e:
                logger.debug(f"Layer 3 (KIS detail) failed for {symbol}: {e}")

        # Layer 4: KIS Current Price (Supplement details anyway, skip index tickers)
        if not symbol.startswith('^'):
            try:
                import kis_data
                price_data = kis_data.get_current_price(symbol)
                if price_data:
                    info['regularMarketPrice'] = price_data.get('last', 0.0)
                    info['previousClose'] = price_data.get('base', 0.0)
                    info['volume'] = price_data.get('tvol', 0.0)
                    
                df = kis_data.download(symbol, period="1mo", progress=False)
                if df is not None and not df.empty:
                    close = df['Close']
                    info['averageVolume'] = float(df['Volume'].mean())
                    if info['fiftyTwoWeekHigh'] <= 0:
                        info['fiftyTwoWeekHigh'] = float(close.max())
                    if info['fiftyTwoWeekLow'] <= 0:
                        info['fiftyTwoWeekLow'] = float(close.min())
                    if info['marketCap'] <= 0:
                        info['marketCap'] = float(close.iloc[-1]) * info['averageVolume'] * 20
                    if info['earningsGrowth'] <= 0 and len(df) >= 20:
                        info['earningsGrowth'] = float(close.iloc[-1] / close.iloc[0] - 1)
                        info['revenueGrowth'] = info['earningsGrowth'] * 0.6
                    
                    returns = close.pct_change().dropna()
                    if len(returns) > 15:
                        info['beta'] = float(returns.std() * (252 ** 0.5) / 0.16)
            except Exception as e:
                logger.debug(f"Layer 4 (KIS Price supplement) failed for {symbol}: {e}")

        logger.info(f"Fundamental data resolved for {symbol} via Layer: [{resolved_layer}] (PE={info['trailingPE']:.2f}, PB={info['priceToBook']:.2f}, ROE={info['returnOnEquity']*100:.1f}%)")

        # 캐시 쓰기
        self._info_cache = info
        file_cache[symbol] = {
            "timestamp": now,
            "data": info
        }
        _save_fundamental_cache(file_cache)
        
        return info
    
    def history(self, period: str = "1mo", interval: str = "1d", **kwargs) -> pd.DataFrame:
        """주가 히스토리 — kis_data.download()로 라우팅"""
        cache_key = f"{period}_{interval}"
        if cache_key in self._hist_cache:
            return self._hist_cache[cache_key].copy()
        
        try:
            df = _proxy_download(self._symbol, period=period, interval=interval, progress=False)
            if df is not None and not df.empty:
                self._hist_cache[cache_key] = df.copy()
                return df
        except Exception as e:
            logger.debug(f"KISTickerProxy.history failed for {self._symbol}: {e}")
        
        return pd.DataFrame(columns=['Open', 'High', 'Low', 'Close', 'Volume'])
    
    @property
    def options(self) -> list:
        """옵션 만기일 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            return list(orig.options or [])
        except Exception:
            return []
    
    def option_chain(self, date: str = None):
        """옵션 체인 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            return orig.option_chain(date)
        except Exception as e:
            logger.debug(f"Option chain fetch failed for {self._symbol}: {e}")
            class EmptyChain:
                calls = pd.DataFrame(columns=['strike', 'volume', 'openInterest', 'impliedVolatility'])
                puts = pd.DataFrame(columns=['strike', 'volume', 'openInterest', 'impliedVolatility'])
            return EmptyChain()
    
    @property
    def institutional_holders(self) -> pd.DataFrame:
        """기관 보유 현황 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            df = orig.institutional_holders
            return df if df is not None else pd.DataFrame(columns=['Holder', 'Shares', 'Date Reported', '% Out', 'Value'])
        except Exception:
            return pd.DataFrame(columns=['Holder', 'Shares', 'Date Reported', '% Out', 'Value'])
    
    @property
    def insider_transactions(self) -> pd.DataFrame:
        """내부자 거래 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            df = orig.insider_transactions
            return df if df is not None else pd.DataFrame(columns=['Shares', 'Value', 'Start Date', 'Text'])
        except Exception:
            return pd.DataFrame(columns=['Shares', 'Value', 'Start Date', 'Text'])
    
    @property
    def earnings_history(self) -> pd.DataFrame:
        """실적 히스토리 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            df = orig.earnings_history
            return df if df is not None else pd.DataFrame(columns=['epsActual', 'epsEstimate', 'epsDifference', 'surprisePercent'])
        except Exception:
            return pd.DataFrame(columns=['epsActual', 'epsEstimate', 'epsDifference', 'surprisePercent'])
    
    @property
    def calendar(self) -> pd.DataFrame:
        """실적 달력 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            cal = orig.calendar
            return cal if cal is not None else pd.DataFrame()
        except Exception:
            return pd.DataFrame()
    
    @property
    def recommendations(self) -> pd.DataFrame:
        """애널리스트 추천 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            rec = orig.recommendations
            return rec if rec is not None else pd.DataFrame(columns=['Firm', 'To Grade', 'From Grade', 'Action'])
        except Exception:
            return pd.DataFrame(columns=['Firm', 'To Grade', 'From Grade', 'Action'])
    
    @property
    def major_holders(self) -> pd.DataFrame:
        """주요 주주 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            mh = orig.major_holders
            return mh if mh is not None else pd.DataFrame()
        except Exception:
            return pd.DataFrame()
    
    @property  
    def dividends(self) -> pd.Series:
        """배당금 — Original yfinance Ticker로 프록시"""
        try:
            orig = _original_yf_Ticker(self._symbol)
            div = orig.dividends
            return div if div is not None else pd.Series(dtype=float)
        except Exception:
            return pd.Series(dtype=float)
    
    @property
    def fast_info(self):
        """fast_info proxy supporting both dict and attribute access"""
        info = self.info
        curr_price = float(info.get('regularMarketPrice') or info.get('currentPrice') or info.get('previousClose') or 0.0)
        prev_close = float(info.get('previousClose') or info.get('regularMarketPreviousClose') or curr_price)
        open_price = float(info.get('regularMarketOpen') or info.get('open') or prev_close)
        day_high = float(info.get('dayHigh') or curr_price)
        day_low = float(info.get('dayLow') or curr_price)

        class FastInfoProxy(dict):
            _KEY_ALIASES = {
                'last_price': 'regularMarketPrice',
                'regular_market_price': 'regularMarketPrice',
                'previous_close': 'regularMarketPreviousClose',
                'regular_market_previous_close': 'regularMarketPreviousClose',
                'open': 'regularMarketOpen',
                'regular_market_open': 'regularMarketOpen',
                'day_high': 'dayHigh',
                'day_low': 'dayLow',
                'last_volume': 'regularMarketVolume',
                'regular_market_volume': 'regularMarketVolume',
                'market_cap': 'marketCap',
                'year_high': 'fiftyTwoWeekHigh',
                'year_low': 'fiftyTwoWeekLow',
                'fifty_two_week_high': 'fiftyTwoWeekHigh',
                'fifty_two_week_low': 'fiftyTwoWeekLow',
                'fifty_day_average': 'fiftyDayAverage',
                'two_hundred_day_average': 'twoHundredDayAverage',
                'shares': 'sharesOutstanding',
                'shares_outstanding': 'sharesOutstanding',
            }

            def _resolve_key(self, key):
                if key in self:
                    return key
                mapped = self._KEY_ALIASES.get(key)
                if mapped and mapped in self:
                    return mapped
                for k, v in self._KEY_ALIASES.items():
                    if v == key and k in self:
                        return k
                return None

            def __getitem__(self, key):
                resolved = self._resolve_key(key)
                if resolved:
                    return dict.__getitem__(self, resolved)
                if key in info:
                    return info[key]
                return 0.0

            def get(self, key, default=None):
                resolved = self._resolve_key(key)
                if resolved:
                    return dict.get(self, resolved, default)
                if key in info:
                    return info[key]
                return default

            def __getattr__(self, name):
                if name.startswith('_'):
                    raise AttributeError(name)
                resolved = self._resolve_key(name)
                if resolved:
                    return self[resolved]
                if name in info:
                    return info[name]
                return 0.0

        data = {
            'last_price': curr_price,
            'regularMarketPrice': curr_price,
            'previous_close': prev_close,
            'regularMarketPreviousClose': prev_close,
            'open': open_price,
            'regularMarketOpen': open_price,
            'day_high': day_high,
            'dayHigh': day_high,
            'day_low': day_low,
            'dayLow': day_low,
            'market_cap': info.get('marketCap', 0),
            'marketCap': info.get('marketCap', 0),
            'year_high': float(info.get('fiftyTwoWeekHigh') or day_high),
            'fiftyTwoWeekHigh': float(info.get('fiftyTwoWeekHigh') or day_high),
            'year_low': float(info.get('fiftyTwoWeekLow') or day_low),
            'fiftyTwoWeekLow': float(info.get('fiftyTwoWeekLow') or day_low),
            'fifty_day_average': float(info.get('fiftyDayAverage') or curr_price),
            'fiftyDayAverage': float(info.get('fiftyDayAverage') or curr_price),
            'two_hundred_day_average': float(info.get('twoHundredDayAverage') or curr_price),
            'twoHundredDayAverage': float(info.get('twoHundredDayAverage') or curr_price),
            'shares_outstanding': info.get('sharesOutstanding', 0),
            'sharesOutstanding': info.get('sharesOutstanding', 0),
            'currency': 'USD',
            'timezone': 'America/New_York'
        }
        return FastInfoProxy(data)

    @property
    def splits(self) -> pd.Series:
        """주식 분할 — KIS API 미지원"""
        return pd.Series(dtype=float)


# Save original and apply monkey patch
# NOTE: Must save as attribute on yf module so kis_data.py can access via
# hasattr(yf, '_original_yf_Ticker'). Local var alone is NOT accessible there.
_original_yf_Ticker = yf.Ticker
yf._original_yf_download = _original_yf_download
yf._original_yf_Ticker = _original_yf_Ticker
yf._OriginalTicker = _original_yf_Ticker
yf.Ticker = KISTickerProxy

logger.info("Data Proxy initialized: yfinance.download AND yfinance.Ticker have been shimmed to kis_data.")
