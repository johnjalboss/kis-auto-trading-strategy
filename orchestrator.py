"""
Grand Orchestrator v2
=====================
Controls the 6-Phase Lifecycle of the complete 130-module trading bot.
Coordinates Infrastructure, Macro Analysis, Signal Generation, Risk Management,
Execution, and Analytics into one cohesive 24/7 autonomous loop.

Designed for Oracle Cloud Free Tier (Ampere A1) unattended operation.
"""

from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional
import time
import threading
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, TimeoutError as FuturesTimeoutError
from loguru import logger
from datetime import datetime, timedelta
import sys
import config

# Import Core Systems
from trader import Trader
from strategy import StrategyEngine
from screener import DynamicScreener
from risk_manager import RiskManager
from database import TradeDatabase
from smart_order import OrderType

@dataclass
class GlobalState:
    """Master state passed between phases"""
    is_trading_active: bool = False
    global_risk_level: str = "NORMAL"
    max_exposure_pct: float = 1.0
    allow_long: bool = True
    allow_short: bool = False
    current_regime: str = "UNKNOWN"
    target_universe: List[str] = field(default_factory=list)
    macro_data: Dict[str, Any] = field(default_factory=dict)
    last_macro_refresh: Optional[datetime] = None
    last_screen_refresh: Optional[datetime] = None
    modules_loaded: int = 0
    modules_failed: int = 0
    screened_symbols: List[str] = field(default_factory=list)

_orchestrator_instance = None

def get_orchestrator():
    global _orchestrator_instance
    return _orchestrator_instance

class BotOrchestrator:
    def __init__(self, trader: Trader, strategy: StrategyEngine, rm: RiskManager, db: TradeDatabase, is_dry_run: bool = False):
        global _orchestrator_instance
        self.trader = trader
        self.strategy = strategy
        self.rm = rm
        self.db = db
        self.is_dry_run = is_dry_run
        self.state = GlobalState()
        self._freq_controller = None
        self._exec_tracker = None
        self._manipulation_defense = None
        
        # Daily trade counter & upgrade counter
        self._daily_trade_count = 0
        self._daily_upgrade_count = 0
        self._last_trade_date = None
        self._recently_sold = {}  # symbol -> datetime of sale
        self._load_recently_sold_from_db()
        
        _orchestrator_instance = self
        logger.info("BotOrchestrator Booting... Initializing 130-Module Lifecycle")
        
    def _load_recently_sold_from_db(self):
        """Restore recently sold symbols from trades.db on startup to maintain 24h lockout across restarts"""
        try:
            import sqlite3
            import os
            db_path = getattr(config, 'DB_PATH', 'trades.db')
            if not os.path.exists(db_path):
                db_path = 'trades.db'
            if os.path.exists(db_path):
                conn = sqlite3.connect(db_path)
                c = conn.cursor()
                cutoff = (datetime.now() - timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S')
                c.execute("SELECT symbol, COALESCE(exit_time, created_at) FROM trades WHERE side='SELL' AND COALESCE(exit_time, created_at) >= ?", (cutoff,))
                rows = c.fetchall()
                conn.close()
                for sym, exit_time_str in rows:
                    try:
                        clean_str = str(exit_time_str).split('.')[0]
                        dt = datetime.strptime(clean_str, '%Y-%m-%d %H:%M:%S')
                        self._recently_sold[sym] = dt
                    except Exception:
                        self._recently_sold[sym] = datetime.now()
                if self._recently_sold:
                    logger.info("🛡️ [RE_ENTRY_GUARD] Restored {} recently sold symbols from DB (24h Anti-Chasing Active): {}", len(self._recently_sold), list(self._recently_sold.keys()))
        except Exception as e:
            logger.debug("Failed to restore recently sold from DB: {}", e)

    def update_and_save_status(self):
        try:
            import os
            import json
            bp = self.trader.get_buying_power()
            positions = self.strategy.get_all_positions()
            total_equity = bp
            for sym, pos in positions.items():
                p_price = self.trader.get_price(sym)
                if p_price > 0:
                    total_equity += p_price * pos.quantity
                else:
                    total_equity += pos.entry_price * pos.quantity
            
            status_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_status.json")
            status_data = {
                "total_equity": total_equity,
                "cash": bp,
                "regime": self.state.current_regime,
                "updated_at": datetime.now().isoformat()
            }
            tmp_status = f"{status_file}.tmp"
            with open(tmp_status, "w", encoding="utf-8") as f:
                json.dump(status_data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_status, status_file)
            logger.info("Saved bot status: Equity=${:.2f}, Regime={}", total_equity, self.state.current_regime)
            
            # Update drawdown controller state with latest total equity
            try:
                from drawdown_controller import get_drawdown_controller
                dc = get_drawdown_controller(total_equity)
                dc.update_capital(total_equity)
            except Exception as dc_err:
                logger.error("Failed to update drawdown controller: {}", dc_err)
        except Exception as e:
            logger.error("Failed to save bot status: {}", e)
    
    # Core watchlist: Expanded to 150+ quality stocks & ETFs across sectors (2026-05)
    FALLBACK_UNIVERSE = [
        # Mega-cap Tech & Communication
        "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "NFLX",
        # Semiconductors & Hardware
        "NVDA", "AMD", "AVGO", "INTC", "MU", "QCOM", "TXN", "LRCX", "KLAC", "ASML", "ARM",
        "ON", "WDC", "STX", "SMCI", "ANET", "MRVL", "ADI", "MCHP", "SWKS", "QRVO",
        # Software & Cloud & Cybersecurity
        "CRM", "ADBE", "NOW", "PANW", "CRWD", "PLTR", "MSTR", "COIN", "IONQ", "RGTI",
        "SOFI", "HOOD", "DDOG", "ZS", "NET", "MDB", "VRT", "VST", "AI", "WDAY", "SNPS",
        "CDNS", "FTNT", "CHKP", "OKTA", "TEAM", "MNDY", "FSLY", "PINS", "ROKU", "TTD", "U",
        # Finance & Payments
        "JPM", "BAC", "GS", "V", "MA", "PYPL", "AFRM", "UPST", "NU", "AXP", "WFC", "C", "MS", "COF",
        "XYZ", "MARA", "RIOT", "CLSK", "BLK", "SPGI", "MCO", "CME", "ICE",
        # Healthcare & Biotech
        "UNH", "LLY", "JNJ", "ABBV", "PFE", "MRNA", "GILD", "AMGN", "VRTX", "ISRG", "DXCM",
        "PODD", "REGN", "BMY", "MRK", "TMO", "DHR", "ABT", "SYK", "BSX", "ZTS", "ILMN",
        # Consumer & Retail
        "WMT", "COST", "HD", "MCD", "SBUX", "NKE", "DIS", "ABNB", "UBER", "LULU", "RCL", "CCL",
        "DKNG", "LOW", "CMG", "DPZ", "YUM", "MAR", "HLT", "BKNG", "EXPE", "RIVN", "LCID", "F", "GM",
        # Industrial & Energy & Defense
        "XOM", "CVX", "CAT", "BA", "LMT", "FANG", "BKR", "COP", "SLB", "EOG", "MPC", "VLO",
        "OXY", "CCJ", "UEC", "URA", "NEM", "FCX", "ALB",
        "FSLR", "ENPH", "GE", "RTX", "HON", "MMM", "NOC", "GD", "TDG", "LHX", "TXT", "DE", "PCAR",
        # Defensive & Reits
        "PG", "KO", "PEP", "PM", "MO", "CL", "KMB", "GIS", "SYY", "KR", "MDLZ", "HSY",
        "AMT", "PLD", "EQIX", "VTR", "PSA", "O", "SPG", "CCI", "DLR", "SBAC", "DOC",
        # Leveraged / Beta ETFs
        "SPY", "QQQ", "DIA", "IWM", "TQQQ", "SQQQ", "SOXL", "SOXS",
        # Defensive / Macro ETFs
        "GLD", "TLT", "XLU"
    ]
        
    def _safe_import(self, description: str, import_func):
        """Safely import and execute a module, tracking success/failure"""
        try:
            result = import_func()
            self.state.modules_loaded += 1
            return result
        except Exception as e:
            self.state.modules_failed += 1
            # [Fail-Safe Audit] 리스크에 민감한 핵심 매크로 모듈 에러 시 강제 락다운 트리거
            critical_risk_modules = ["geopolitical", "vix_structure", "hidden_markov_regime", "macro_news_analyzer", "macro"]
            if description in critical_risk_modules:
                logger.error("🚨 CRITICAL RISK MODULE FAILED: {}! Engaging Fail-Safe RISK_OFF Lockdown. Error: {}", description, e)
                self.state.global_risk_level = "RISK_OFF"
                self.state.max_exposure_pct = 0.2
                try:
                    from watchdog import send_tg
                    send_tg(
                        f"🚨 <b>시스템 긴급 리스크 락다운 발동!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"• 장애 모듈: <code>{description}</code>\n"
                        f"• 에러내용: {str(e)[:150]}\n"
                        f"• 결과: 강제 <b>RISK_OFF</b> 봉인 (최대 비중 20% 제한)"
                    )
                except Exception as err:
                    logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
            else:
                logger.warning("⚠️ Non-critical module failed/skipped: {}. Error: {}", description, e)
            return None

    # ==========================================
    # PHASE 1: SYSTEM BOOT & INFRASTRUCTURE
    # ==========================================
    def phase_1_boot_infrastructure(self):
        """Start background utilities: health, keepalive, watchdog, frequency control, execution tracker"""
        logger.info("=" * 60)
        logger.info("[PHASE 1] Starting System Infrastructure (10 modules)")
        logger.info("=" * 60)
        
        # 1. Keepalive (Oracle Cloud anti-idle)
        def _keepalive():
            from keepalive import start_keepalive
            start_keepalive()
            logger.info("  -> keepalive.py activated (Oracle anti-idle)")
        self._safe_import("keepalive", _keepalive)
            
        # 2. Health Monitor
        def _health():
            from health_monitor import get_health_monitor
            self._health_monitor = get_health_monitor()
            self._health_monitor.set_api_status("OK")
            logger.info("  -> health_monitor.py activated")
        self._safe_import("health_monitor", _health)
            
        # 3. Watchdog / Telegram Startup Alert
        def _watchdog():
            from watchdog import send_tg
            send_tg(f"\U0001F680 <b>\ud2b8\ub798\uc774\ub529\ubd07 \uc2dc\uc791 (130-Module)</b>\n\u23F0 \uc2dc\uac04: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\U0001F4CD \uc704\uce58: Oracle Cloud")
            logger.info("  -> watchdog.py: Telegram startup alert sent")
        self._safe_import("watchdog", _watchdog)
        
        # 4. Frequency Controller
        def _freq():
            from frequency_controller import get_frequency_controller
            self._freq_controller = get_frequency_controller("SWING_DAY_HYBRID")
            logger.info("  -> frequency_controller.py: mode=SWING_DAY_HYBRID, max {} trades/day", 
                       self._freq_controller.config.max_trades_per_day)
        self._safe_import("frequency_controller", _freq)
        
        # 5. Execution Tracker
        def _exec():
            from execution_tracker import get_execution_tracker
            self._exec_tracker = get_execution_tracker()
            logger.info("  -> execution_tracker.py: {} historical records", len(self._exec_tracker.records))
        self._safe_import("execution_tracker", _exec)
        
        # 6. Manipulation Defense
        def _manip():
            from manipulation_defense import get_manipulation_defense
            self._manipulation_defense = get_manipulation_defense()
            logger.info("  -> manipulation_defense.py: stop hunt / fake breakout detection active")
        self._safe_import("manipulation_defense", _manip)
        
        # 7. Realtime Monitor
        def _rtm():
            from realtime_monitor import get_realtime_monitor
            self._realtime_monitor = get_realtime_monitor()
            logger.info("  -> realtime_monitor.py activated")
        self._safe_import("realtime_monitor", _rtm)
        
        # 8. Notification
        def _notif():
            from notification import get_notifier
            self._notifier = get_notifier()
            logger.info("  -> notification.py ready")
        self._safe_import("notification", _notif)
        
        # 9. Trade Journal
        def _journal():
            from trade_journal import get_trade_journal
            self._journal = get_trade_journal()
            logger.info("  -> trade_journal.py ready")
        self._safe_import("trade_journal", _journal)
        
        # 10. Emergency Stop
        # Sync positions from API & Auto-Reconcile with DB
        try:
            from reconciliation_guard import BrokerPositionReconciliationGuard
            reconcile_res = BrokerPositionReconciliationGuard().reconcile(self.trader)
            logger.info("  -> reconciliation_guard.py: Broker vs DB reconciliation complete: {}", reconcile_res)
        except Exception as _rec_err:
            logger.debug("Broker reconciliation failed: {}", _rec_err)

        api_positions = self.trader.get_positions()
        self.strategy.sync_positions(api_positions)

        # 11. Telegram Interactive Bot
        # [BUG FIX] telegram_interactive_bot.py already runs as a STANDALONE process
        # (managed by watchdog / systemd). Launching it again here causes TWO bot
        # instances to poll Telegram simultaneously → every button click sends 2 messages.
        # We only store a reference stub so other modules can call self._interactive_bot
        # without actually spawning a second polling loop.
        self._interactive_bot = None
        logger.info("  -> telegram_interactive_bot.py: Running as standalone daemon (not duplicating).")

        # 12. Real-Time Web Dashboard Server
        def _dash():
            try:
                from web_dashboard import start_dashboard_server
                start_dashboard_server()
                logger.info("  -> web_dashboard.py: Live Web Dashboard Server active at http://0.0.0.0:8080")
            except Exception as _d_err:
                logger.debug("Web Dashboard server startup failed: {}", _d_err)
        self._safe_import("web_dashboard", _dash)

        # 13. Self-Healing & Daily DB Backup Guardian
        def _guardian():
            try:
                from self_healing_recovery import SelfHealingRecoveryDaemon
                self._guardian_daemon = SelfHealingRecoveryDaemon()
                self._guardian_daemon.start_background_guardian()
                logger.info("  -> self_healing_recovery.py: 24/7 Self-Healing & DB Backup Guardian active")
            except Exception as _g_err:
                logger.debug("Self-Healing Guardian startup failed: {}", _g_err)
        self._safe_import("self_healing_recovery", _guardian)
        
        logger.info("Phase 1 Complete. Modules: {}/{} loaded", 
                    self.state.modules_loaded, self.state.modules_loaded + self.state.modules_failed)

    # ==========================================
    # PHASE 2: MACRO & PRE-MARKET EVALUATION
    # ==========================================
    def phase_2_macro_evaluation(self):
        """Evaluate 15+ macro/risk modules: geopolitical, fed, vix, HMM regime, 
        intermarket, correlation, sector rotation, economic calendar, stress test"""
        logger.info("=" * 60)
        logger.info("[PHASE 2] Evaluating Macro & Pre-market Risk (15 modules)")
        logger.info("=" * 60)
        penalty = 0
        
        # 1. Geopolitical Risk
        def _geo():
            nonlocal penalty
            from geopolitical import GeopoliticalMonitor
            geo = GeopoliticalMonitor()
            geo_analysis = geo.analyze()
            logger.info("  -> geopolitical.py: Level={}, Rec={}", geo_analysis.overall_risk_level, geo_analysis.recommendation)
            if geo_analysis.reduce_exposure:
                self.state.max_exposure_pct *= 0.5
                penalty += 20
        self._safe_import("geopolitical", _geo)

        # 2. Fed Watch / Rate Monitor
        def _fed():
            from fed_watch import analyze_fed_policy
            fed = analyze_fed_policy()
            logger.info("  -> fed_watch.py: {}", fed)
        self._safe_import("fed_watch", _fed)
            
        # 3. VIX Structure
        def _vix():
            nonlocal penalty
            from vix_structure import get_vix_metrics
            vix = get_vix_metrics()
            if getattr(vix, 'term_structure', '') == 'BACKWARDATION':
                logger.warning("  -> vix_structure.py: VIX Backwardation! Extreme Caution.")
                self.state.max_exposure_pct *= 0.5
                penalty += 30
            else:
                logger.info("  -> vix_structure.py: contango={}", getattr(vix, 'term_structure', 'N/A'))
        self._safe_import("vix_structure", _vix)

        # 4. Hidden Markov Regime
        def _hmm():
            nonlocal penalty
            from hidden_markov_regime import HiddenMarkovRegime
            hmm = HiddenMarkovRegime()
            hmm_result = hmm.analyze()
            self.state.current_regime = hmm_result.get('regime', 'UNKNOWN')
            risk_score = hmm_result.get('risk_score', 50)
            logger.info("  -> hidden_markov_regime.py: Regime={} (Risk: {})", self.state.current_regime, risk_score)
            if "BEAR_PANIC" in self.state.current_regime or risk_score >= 80:
                penalty += 40
            #  CRITICAL: Wire regime to strategy engine so bear guard fires
            self.strategy._last_regime = self.state.current_regime
            logger.info("  -> strategy._last_regime synced to: {}", self.state.current_regime)
        self._safe_import("hidden_markov_regime", _hmm)
        
        # 5. Intermarket Analysis
        def _inter():
            from intermarket import get_intermarket
            inter = get_intermarket()
            result = inter.analyze()
            logger.info("  -> intermarket.py: {}", getattr(result, 'trading_recommendation', 'OK'))
        self._safe_import("intermarket", _inter)
        
        # 6. Correlation Regime
        def _corr():
            from correlation_regime import get_correlation_regime
            corr = get_correlation_regime()
            result = corr.analyze()
            regime_name = getattr(result, 'regime', None) or (result.get('regime') if isinstance(result, dict) else 'N/A')
            logger.info("  -> correlation_regime.py: regime={}", regime_name)
        self._safe_import("correlation_regime", _corr)
        
        # 7. Sector Rotation   strategy state  (  )
        def _sector():
            from sector_rotator import get_sector_rotator
            sr = get_sector_rotator()
            result = sr.analyze()
            if result:
                #  3 (OVERWEIGHT)  ETF 
                leading_etfs  = [r.etf    for r in result[:3]]
                leading_names = [r.sector for r in result[:3]]
                #  3 (UNDERWEIGHT)   
                lagging_etfs  = [r.etf    for r in result[-3:]]
                lagging_names = [r.sector for r in result[-3:]]
                
                # strategy   check_entry()  
                self.strategy._leading_sectors = leading_names    # ['Technology', ...]
                self.strategy._leading_etfs    = leading_etfs     # ['XLK', ...]
                self.strategy._lagging_sectors = lagging_names
                self.strategy._lagging_etfs    = lagging_etfs
                self.strategy._sector_rankings = {r.etf: r for r in result}
                
                # state   screener 
                self.state.leading_sectors = leading_names
                self.state.lagging_sectors = lagging_names
                
                logger.info("  -> sector_rotator.py:  leading={} |  lagging={}",
                            leading_names, lagging_names)
            else:
                logger.info("  -> sector_rotator.py: no data, sector filter disabled")
        self._safe_import("sector_rotator", _sector)
        
        # 8. Economic Calendar
        def _econ():
            from economic_calendar import get_economic_calendar
            cal = get_economic_calendar()
            events = cal.check_today().events_today if hasattr(cal, 'check_today') else []
            logger.info("  -> economic_calendar.py: {} upcoming events", len(events) if events else 0)
        self._safe_import("economic_calendar", _econ)
        
        # 9. Stress Test
        def _stress():
            from stress_test import get_stress_test
            st = get_stress_test()
            result = st.run_test()
            scenario = f"Loss {result.worst_case_loss_pct:.1f}%" if result else "N/A"
            logger.info("  -> stress_test.py: worst={}", scenario)
        self._safe_import("stress_test", _stress)
        # 10. Macro News Sentiment with Quant Feedback Loop (VIX scaling)
        def _news():
            nonlocal penalty
            try:
                from macro_news_analyzer import MacroNewsAnalyzer
                mna = MacroNewsAnalyzer()
                news_result = mna.analyze()
                raw_penalty = news_result.get("penalty", 0)
                
                # [Quant Feedback Loop] 뉴스 영향력을 실제 시장 가격 지표 반응으로 2차 필터링 및 보정
                # 진짜 영향력 있는 뉴스라면 이미 VIX나 SPY 가격 움직임에 반영되었을 것임
                # 상승장(BULL) 레짐일 때는 뉴스 페널티를 최대 15로 제한하여 단독으로 RISK_OFF를 유발하지 못하도록 함
                is_bull_regime = self.state.current_regime in {"BULL_TRENDING", "BULL_VOLATILE"}
                
                vix_factor = 1.0
                try:
                    vix_price = self.trader.get_price("^VIX")
                    if vix_price > 0:
                        # VIX가 20 이상으로 높으면 공포 증폭(페널티 1.3배), 15 이하로 극도로 안정적이면 노이즈 처리(페널티 0.6배)
                        if vix_price > 20.0:
                            vix_factor = 1.3
                        elif vix_price < 15.0:
                            vix_factor = 0.6
                except Exception as err:
                    logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
                
                adjusted_penalty = int(raw_penalty * vix_factor)
                if is_bull_regime:
                    adjusted_penalty = min(15, adjusted_penalty)
                    logger.info("[MACRO_NEWS] Bull regime detected. Capping news penalty to 15 to prevent false RISK_OFF.")
                    
                self.state.macro_data['news_events'] = news_result.get("events_identified", [])
                self.state.macro_data['news_reason'] = news_result.get("reason", "")
                self.state.macro_data['news_risk_level'] = news_result.get("risk_level", "NORMAL")

                logger.info("  -> macro_news_analyzer.py: Level={}, Penalty={}(raw={}), Identified={}",
                            news_result.get("risk_level"), adjusted_penalty, raw_penalty, news_result.get("events_identified"))
                penalty += adjusted_penalty
            except Exception as ne:
                logger.debug("Macro news sentiment analysis failed: {}", ne)
        self._safe_import("macro_news_analyzer", _news)
        
        # 10. Macro Shield (aggregate decision)
        prev_risk_level = self.state.global_risk_level
        if penalty >= 50:
            self.state.global_risk_level = "RISK_OFF"
            self.state.max_exposure_pct *= 0.2
            logger.warning("  -> MACRO SHIELD ENGAGED: RISK_OFF (penalty={})", penalty)
            if prev_risk_level != "RISK_OFF":
                try:
                    spy_price = self.trader.get_price("SPY")
                    self.db.record_macro_decision(
                        risk_level="RISK_OFF",
                        penalty=penalty,
                        reason=f"Orchestrator penalty threshold hit: {penalty}",
                        spy_price=spy_price if spy_price > 0 else None
                    )
                    logger.info("[MACRO_SHIELD] Recorded RISK_OFF decision to DB. SPY: {}", spy_price)
                except Exception as db_err:
                    logger.warning("[MACRO_SHIELD] Failed to record macro decision: {}", db_err)

                try:
                    events_list = self.state.macro_data.get('news_events', [])
                    events_str = "\n".join([f"  • {e}" for e in events_list[:3]]) if events_list else "  • 글로벌 지정학적 긴장 및 거시 지표 충격"
                    news_reason = self.state.macro_data.get('news_reason', '지정학/에너지 위기로 인한 단기 변동성 확대')
                    news_lvl = self.state.macro_data.get('news_risk_level', 'EXTREME')

                    from watchdog import send_tg
                    send_tg(
                        f"🚨 <b>매크로 리스크 긴급 경보 (RISK_OFF 발동)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"<b>[ 🌐 긴급 거시 악재 분석 ]</b>\n"
                        f"• 종합 위험 페널티: <b>{penalty}점</b> (위험 등급: {news_lvl})\n"
                        f"• 감시 시장 레짐: <b>{self.state.current_regime}</b>\n"
                        f"• 주요 감지 사건:\n{events_str}\n"
                        f"• AI 상세 브리핑: <i>{news_reason}</i>\n\n"
                        f"<b>[ 🛡️ 퀀트 포트폴리오 방어 조치 ]</b>\n"
                        f"• 신규 주식 비중 한도: <b>{self.state.max_exposure_pct:.0%}</b>로 긴급 방어 축소\n"
                        f"• 신규 매수 통제: 고위험 뇌동 추격 매수 전면 동결 (현금 수성)\n"
                        f"• 보유 종목 관리: 스탑로스(-4.5%) 및 이익 보존선 밀착 감시\n\n"
                        f"<b>[ 💡 대표님을 위한 실전 투자 수칙 ]</b>\n"
                        f"• 거시적 악재가 쏟아지는 국면에서는 무리한 진입보다 <b>'자본 보존(현금)'</b>이 최선의 알파입니다.\n"
                        f"• 시장이 악재를 소화하고 지수가 안정을 되찾으면 경보가 자동 해제되며 주도주 매매를 재개합니다."
                    )
                except Exception as err:
                    logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
        else:
            if prev_risk_level == "RISK_OFF":
                self.state.global_risk_level = "NORMAL"
                try:
                    from watchdog import send_tg
                    send_tg(
                        f"✅ <b>매크로 리스크 경보 해제 (NORMAL 정상 복구)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"<b>[ 🌐 시장 국면 안정화 확인 ]</b>\n"
                        f"• 종합 리스크 페널티: <b>{penalty}점</b> (정상 안정권 진입)\n"
                        f"• 감시 시장 레짐: <b>{self.state.current_regime}</b>\n\n"
                        f"<b>[ 🚀 정상 운용 복귀 조치 ]</b>\n"
                        f"• 주식 비중 한도: <b>100% 정상 복구</b>\n"
                        f"• 신규 매수 재개: 5대 직교 팩터 1위 최우량 주도주 정상 편입\n\n"
                        f"<b>[ 💡 대표님을 위한 실전 투자 수칙 ]</b>\n"
                        f"• 거시 악재 소화 완료 확인 후, 탄탄한 지지선을 형성한 주도주를 선별하여 정교하게 공략합니다."
                    )
                except Exception as err:
                    logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
            
        # 11. Macro Event Horizon & Earnings D-Day Shield
        # 12. Global Macro & Cross-Border Capital Flow Sentinel (Japan/Europe/China/EM)
        try:
            from global_macro import get_global_macro_signal
            gms = get_global_macro_signal()
            if gms:
                if gms.overall_risk == "RISK_OFF":
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.40)
                    logger.warning("🚨 [GLOBAL_MACRO_SENTINEL] Global Risk-Off! Alerts: {}", gms.active_alerts)
                elif gms.overall_risk == "CAUTION":
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.70)
                logger.info("  -> global_macro.py: Global Risk={}, US Relative Flow={:.3f}", gms.overall_risk, gms.us_outperformance_ratio)
        except Exception as _gms_err:
            logger.debug("Global macro sentinel in Phase 2 skipped: {}", _gms_err)

        # 13. Institutional Fed Net Liquidity & Money Supply Engine (WALCL - TGA - RRP & M2 YoY)
        try:
            from institutional_liquidity_engine import get_liquidity_macro_report
            liq_rep = get_liquidity_macro_report()
            if liq_rep:
                if liq_rep.liquidity_regime == "CONTRACTION":
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.50)
                    logger.warning("🚨 [FED_LIQUIDITY_CONTRACTION] Net Liquidity draining! Exposure throttled to 50%")
                logger.info("  -> institutional_liquidity_engine.py: Net Liq=${:.2f}T, M2 YoY=+{:.1f}%, Regime={}",
                            liq_rep.fed_net_liquidity_trillion, liq_rep.m2_yoy_growth_pct, liq_rep.liquidity_regime)
        except Exception as _liq_err:
            logger.debug("Institutional liquidity in Phase 2 skipped: {}", _liq_err)

        # 14. US Election & Political Policy Uncertainty Sentinel (EPU & Midterm Seasonality)
        try:
            from us_election_policy_sentinel import get_election_policy_signal
            elec_sig = get_election_policy_signal()
            if elec_sig:
                # [v11.1 CAPITAL ALLOCATION FIX] Only cap exposure if EPU is in severe crisis (>350) AND macro is RISK_OFF.
                # During normal market or post-election relief rally, guarantee 100% exposure cap for 3 full slots.
                if elec_sig.epu_index > 350 and self.state.global_risk_level == "RISK_OFF":
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.70)
                    logger.warning("🚨 [ELECTION_POLICY_PANIC] EPU Index >350 in RISK_OFF! Exposure capped at 70%")
                logger.info("  -> us_election_policy_sentinel.py: EPU={:.1f} ({}), Phase={}, D-{} days",
                            elec_sig.epu_index, elec_sig.epu_regime, elec_sig.election_cycle_phase, elec_sig.days_to_election)
        except Exception as _elec_err:
            logger.debug("US Election sentinel in Phase 2 skipped: {}", _elec_err)

        # 15. Apex Macro Intelligence Sentinel (Copper/Gold, Credit Quality, Banking Health, Bond Vol)
        try:
            from apex_macro_intelligence_sentinel import get_apex_macro_intelligence_signal
            apex_sig = get_apex_macro_intelligence_signal()
            if apex_sig:
                if apex_sig.banking_stress or apex_sig.risk_parity_deleveraging_risk:
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.50)
                    logger.warning("🚨 [APEX_MACRO_DEFENSE] Banking stress or Risk-Parity deleveraging alert! Exposure capped at 50%")
                logger.info("  -> apex_macro_intelligence_sentinel.py: Copper/Gold={}, Credit={}, BankingStress={}, BondVol={:.1f}%",
                            apex_sig.copper_gold_trend, apex_sig.credit_appetite_trend, apex_sig.banking_stress, apex_sig.bond_volatility_pct)
        except Exception as _apex_orch_err:
            logger.debug("Apex macro sentinel in Phase 2 skipped: {}", _apex_orch_err)

        # 16. Dynamic Empirical Correlation Matrix & Theory Decoupling Validator
        try:
            from dynamic_correlation_matrix_validator import get_correlation_validator
            c_rep = get_correlation_validator().evaluate_matrix()
            if c_rep:
                logger.info("  -> dynamic_correlation_matrix_validator.py: Matrix active (HYG rho={:+.2f}, EEM rho={:+.2f}, CPER rho={:+.2f}, GLD rho={:+.2f})",
                            c_rep.correlations_with_spy.get('HYG', 0.0),
                            c_rep.correlations_with_spy.get('EEM', 0.0),
                            c_rep.correlations_with_spy.get('CPER', 0.0),
                            c_rep.correlations_with_spy.get('GLD', 0.0))
        except Exception as _corr_orch_err:
            logger.debug("Correlation validator in Phase 2 skipped: {}", _corr_orch_err)

        # 17. Omni Institutional Alpha Suite (VIX Term Structure Contango/Backwardation)
        try:
            from omni_institutional_alpha_suite import get_omni_alpha_suite
            omni_sig = get_omni_alpha_suite().evaluate_volatility_and_yield_regime()
            if omni_sig:
                if omni_sig.volatility_regime == "BACKWARDATION_PANIC":
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.40)
                    logger.warning("🚨 [VIX_BACKWARDATION_DEFENSE] Options curve inverted! Maximum portfolio exposure capped at 40%")
                logger.info("  -> omni_institutional_alpha_suite.py: VIX Term={}, Ratio={:.3f}, Spot={:.2f}, 10Y Yield={:.2f}%",
                            omni_sig.volatility_regime, omni_sig.vix_term_ratio, omni_sig.vix_spot, omni_sig.yield_10y)
        except Exception as _omni_orch_err:
            logger.debug("Omni alpha suite in Phase 2 skipped: {}", _omni_orch_err)

        # 18. Systematic CTA Trend-Following Fund Sentinel (Positioning & Cliff Level Monitoring)
        try:
            from cta_trend_following_sentinel import get_cta_sentinel
            cta_sig = get_cta_sentinel().analyze()
            if cta_sig:
                if cta_sig.cta_regime in ("UNWIND_RISK", "MAX_SHORT"):
                    self.state.max_exposure_pct = min(self.state.max_exposure_pct, 0.45)
                    logger.warning("🚨 [CTA_UNWIND_DEFENSE] Systematic CTA funds dumping equities! Portfolio exposure capped at 45%")
                logger.info("  -> cta_trend_following_sentinel.py: CTA Exposure={}% ({}), 20D Trigger=${:.2f} (Dist: {:+.1f}%)",
                            cta_sig.cta_net_exposure_pct, cta_sig.cta_regime,
                            cta_sig.trigger_levels.get('level_1_20d_sma', 0), cta_sig.distance_to_nearest_sell_trigger_pct)
        except Exception as _cta_orch_err:
            logger.debug("CTA sentinel in Phase 2 skipped: {}", _cta_orch_err)

        # 19. Monthly OpEx & Quadruple Witching Gamma Pin Sentinel
        try:
            from opex_gamma_pin_sentinel import get_opex_sentinel
            op_sig = get_opex_sentinel().evaluate_cycle()
            if op_sig:
                logger.info("  -> opex_gamma_pin_sentinel.py: Phase={}, DaysToOpEx={}, QuadWitching={}",
                            op_sig.opex_phase, op_sig.days_to_third_friday, op_sig.is_quadruple_witching)
        except Exception as _op_orch_err:
            logger.debug("OpEx sentinel in Phase 2 skipped: {}", _op_orch_err)

        self.state.last_macro_refresh = datetime.now()

        # AI Autonomous Auto-Tuning Engine: Periodically recalibrate weights, stops, and thresholds from live/shadow trades
        try:
            from auto_tuning_engine import AutoTuningEngine, load_autotune_overrides
            now_ts = time.time()
            if now_ts - getattr(self, '_last_autotune_ts', 0) > 1800:  # Every 30 minutes
                self._last_autotune_ts = now_ts
                tune_res = AutoTuningEngine().run_autotune()
                applied = load_autotune_overrides()
                if applied:
                    logger.info("🧠 [AI_AUTOTUNE] Autonomous self-calibration active: WinRate={:.1f}%, ProfitFactor={:.2f}, StopATR={}, MinScore={}",
                                tune_res.get("win_rate", 0), tune_res.get("profit_factor", 0),
                                applied.get("DYNAMIC_STOP_LOSS_ATR_MULT"), applied.get("DYNAMIC_MIN_SCORE"))
        except Exception as _at_err:
            logger.debug("AI AutoTuning periodic cycle skipped: {}", _at_err)

        # Daily Telegram Performance Report at Market Close (16:00 ET / 05:00 KST)
        try:
            from extended_hours_sentinel import _EASTERN_TZ
            now_et = datetime.now(_EASTERN_TZ)
            if now_et.hour == 16 and now_et.minute < 5 and getattr(self, '_last_daily_report_date', None) != now_et.date():
                self._last_daily_report_date = now_et.date()
                from daily_performance_report import DailyPerformanceReport
                DailyPerformanceReport().send_daily_report_to_telegram()
                try:
                    from post_exit_tracker import get_post_exit_tracker
                    get_post_exit_tracker().update_tracking()
                    from auto_tuning_engine import AutoTuningEngine
                    AutoTuningEngine().run_autotune()
                except Exception as _at_err:
                    logger.debug("AutoTuningEngine & PostExitTracker trigger skipped: {}", _at_err)
        except Exception as _rpt_err:
            logger.debug("DailyPerformanceReport trigger skipped: {}", _rpt_err)

        logger.info("Phase 2 Complete. Exposure: {:.0%}, Risk: {}, Regime: {}", 
                    self.state.max_exposure_pct, self.state.global_risk_level, self.state.current_regime)
        self.update_and_save_status()

    # ==========================================
    # PHASE 3: SCREENER & UNIVERSE REDUCTION
    # ==========================================
    def phase_3_run_screener(self):
        """Screen universe using screener + liquidity filter + fundamental analyzer.
        
        Screener is cached for 45 minutes to prevent hammering 1000+ symbols
        with OHLCV API calls on every orchestrator cycle.
        """
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        logger.info("=" * 60)
        logger.info("[PHASE 3] Running Universe Screener (5 modules)")
        logger.info("=" * 60)
        
        # ---- Dynamic screener result cache ----
        now = datetime.now()
        cache_seconds = getattr(config, 'SCREENER_CACHE_MINUTES', 5) * 60
        # 타겟 유니버스가 5개 이상 충실하게 차 있을 때만 캐시를 사용 (1개만 남아 매매가 멈추는 현상 원천 방지)
        if (self.state.last_screen_refresh is not None and
                (now - self.state.last_screen_refresh).total_seconds() < cache_seconds and
                self.state.target_universe and len(self.state.target_universe) >= 5):
            logger.info("  -> Screener result cached ({} symbols, cache: {}s). Skipping re-scan.",
                        len(self.state.target_universe), cache_seconds)
            return
        
        try:
            # Reuse screener instance to keep _cache and _multi_source_hits alive
            if not hasattr(self, '_screener_instance') or self._screener_instance is None:
                self._screener_instance = DynamicScreener()
            screener = self._screener_instance
            
            from macro import MarketRegime
            regime = MarketRegime.RISK_OFF if self.state.global_risk_level == "RISK_OFF" else MarketRegime.RISK_ON
            
            # Exclude currently held symbols + recently sold symbols (within 4-hour cooldown)
            current_positions = self.strategy.get_all_positions()
            held_symbols = set(current_positions.keys())
            
            cooldown_period = timedelta(hours=24)  # 24h pure swing cooldown: prevents churn & chasing
            recently_sold_exclude = {
                sym for sym, sold_time in getattr(self, '_recently_sold', {}).items()
                if datetime.now() - sold_time < cooldown_period
            }
            exclude_symbols = held_symbols | recently_sold_exclude
            if recently_sold_exclude:
                logger.info("Excluding recently sold symbols from screener: {}", recently_sold_exclude)
            
            result = screener.screen(regime=regime, exclude_symbols=exclude_symbols)
            # 100% Pure Dynamic Screener Universe (Top 40 candidates from market scan):
            raw_candidates = result.tickers if result and result.tickers else []
            self.state.target_universe = raw_candidates[:40]
            self.state.last_screen_refresh = now
            
            logger.info("  -> screener.py: {} pure dynamic targets ready (excluding {} held positions: {})",
                       len(self.state.target_universe), len(held_symbols), list(held_symbols))
            
            # Apply additional liquidity filter
            def _liq():
                from liquidity_filter import get_liquidity_filter
                lf = get_liquidity_filter()
                filtered = []
                for t in self.state.target_universe:
                    check = lf.check(t)
                    if getattr(check, 'is_tradeable', False):
                        filtered.append(t)
                if filtered:
                    self.state.target_universe = filtered
                    logger.info("  -> liquidity_filter.py: {} survive liquidity check", len(filtered))
            self._safe_import("liquidity_filter", _liq)
            
        except Exception as e:
            logger.error("🚨 Screener Failed: {}. Halting new entries to prevent random purchases.", e)
            self.state.target_universe = [] # [Fail-Safe] 스크리너 장애 시 임의 매수 방지를 위해 진입 유니버스 완전 동결
            self.state.screened_symbols = []
            try:
                from watchdog import send_tg
                send_tg(
                    f"🚨 <b>스크리너 작동 장애 (진입 완전 동결)</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"• 에러내용: {str(e)[:150]}\n"
                    f"• 결과: 포트폴리오 보호를 위한 <b>신규 매수 완전 차단</b>"
                )
            except Exception as err:
                logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
        
        # Fallback: if screener returned 0 stocks, keep it empty to protect portfolio
        if not self.state.target_universe:
            logger.warning("⚠️ Screener returned NO results. Halting new entries for safety.")
            self.state.target_universe = []
            self.state.screened_symbols = []
        else:
            # Already set in try/except, but ensure screened_symbols is updated
            self.state.screened_symbols = self.state.target_universe[:]
            
        self.state.last_screen_refresh = datetime.now()
        logger.info("Phase 3 Complete. Universe: {}", self.state.target_universe[:10])

    # ==========================================
    # PHASE 4: INTRADAY SIGNAL ENGINE
    # ==========================================
    def _run_phase_4_cycle(self, engine):
        """Phase 4: Signal Acquisition & Decision Loop
        - Priority 1: Exit/Stop-loss check (Immediate safety)
        - Priority 2: Account balance & exposure check
        - Priority 3: Entry signal scanning
        - Priority 4: Position upgrade (Portfolio optimization)
        """
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        # --- PRIORITY 0: REAL-TIME AUTOTUNE OVERRIDES SYNC ---
        try:
            from auto_tuning_engine import load_autotune_overrides
            load_autotune_overrides()
        except Exception as _at_err:
            pass

        # --- SHADOW PAPER SANDBOX REAL-TIME PRICE & TRAILING STOP UPDATE ---
        try:
            from shadow_paper_engine import ShadowPaperEngine
            spe = ShadowPaperEngine()
            if spe.state.get("positions"):
                shadow_price_map = {}
                for s in list(spe.state["positions"].keys()):
                    p = self.trader.get_price(s)
                    if p and p > 0:
                        shadow_price_map[s] = p
                if shadow_price_map:
                    spe.update_prices(shadow_price_map)
        except Exception as _spe_up_err:
            logger.debug("Shadow paper price update skipped: {}", _spe_up_err)

        # --- PRIORITY 1: EXIT CHECK (Move to top for immediate response) ---
        positions = self.strategy.get_all_positions()
        if positions:
            logger.info("🔍 Checking exits for {} positions first...", len(positions))
            for sym, pos in list(positions.items()):
                try:
                    from self_healing_watchdog import touch_heartbeat
                    touch_heartbeat()
                except Exception:
                    pass
                try:
                    # [v11.0.6 EXTENDED HOURS DEFENSE] Check Pre-Market & After-Hours Emergency Liquidation (-7.0% gap down / disaster news)
                    try:
                        from extended_hours_sentinel import ExtendedHoursRiskSentinel
                        sentinel = ExtendedHoursRiskSentinel(self.trader, self.strategy)
                        ext_res = sentinel.check_extended_hours_emergency(sym, pos.entry_price, pos.quantity)
                        if ext_res.get('should_liquidate', False):
                            logger.error("🚨 [EXTENDED_HOURS_DEFENSE] Emergency Liquidation for {}: {}", sym, ext_res['reason'])
                            self.phase_5_execute_trade(sym, "SELL", pos.quantity, ext_res.get('extended_price', pos.current_price), ext_res['reason'])
                            self.strategy.remove_position(sym)
                            continue
                    except Exception as _ext_err:
                        logger.debug("ExtendedHoursRiskSentinel check skipped for {}: {}", sym, _ext_err)

                    curr_price = self.trader.get_price(sym)
                    if curr_price <= 0:
                        curr_price = pos.current_price

                    # [SMART PARTIAL TAKE-PROFIT & 1-SHARE BREAKEVEN LADDER]
                    try:
                        from partial_profit_router import SmartPartialTakeProfitRouter
                        tp_router = SmartPartialTakeProfitRouter()
                        atr = getattr(pos, 'atr_at_entry', 0.0)
                        if atr <= 0:
                            atr = getattr(self.strategy, '_atr_cache', {}).get(sym, pos.entry_price * 0.03)
                        risk = max(1.0, 2.0 * atr)
                        tp1 = pos.entry_price + (1.5 * risk)
                        tp2 = pos.entry_price + (2.5 * risk)
                        
                        tp_res = tp_router.evaluate_take_profit(
                            symbol=sym,
                            quantity=pos.quantity,
                            entry_price=pos.entry_price,
                            current_price=curr_price,
                            current_stop=getattr(pos, 'stop_price', 0.0),
                            tp1=tp1,
                            tp2=tp2
                        )
                        if tp_res['action'] == "PARTIAL_SELL":
                            sell_qty = tp_res['sell_qty']
                            self.phase_5_execute_trade(sym, "SELL", sell_qty, curr_price, tp_res['reason'])
                            pos.quantity = tp_res['remaining_qty']
                            pos.stop_price = tp_res['new_stop']
                            continue
                        elif tp_res['action'] == "LOCK_BREAKEVEN":
                            pos.stop_price = tp_res['new_stop']
                        elif tp_res['action'] == "SELL_ALL":
                            self.phase_5_execute_trade(sym, "SELL", pos.quantity, curr_price, tp_res['reason'])
                            self.strategy.remove_position(sym)
                            continue
                    except Exception as _tpr_err:
                        logger.debug("SmartPartialTakeProfitRouter skipped for {}: {}", sym, _tpr_err)

                    # [v11.0 OVERNIGHT RISK ASSESSOR: Pre-Close 15:45-16:00 ET Landmine Exit]
                    try:
                        from extended_hours_sentinel import _EASTERN_TZ
                        from datetime import datetime as _dt
                        now_et = _dt.now(_EASTERN_TZ)
                        if now_et.hour == 15 and now_et.minute >= 45:
                            from overnight_risk_assessor import OvernightRiskAssessor
                            ora_res = OvernightRiskAssessor().evaluate_position_overnight(sym, curr_price, pos.entry_price)
                            if ora_res.get('should_close_before_bell', False):
                                warn_str = ', '.join(ora_res.get('warnings', []))
                                logger.error("🚨 [OVERNIGHT_RISK_EXIT] Pre-close liquidation for {}: {}", sym, warn_str)
                                self.phase_5_execute_trade(sym, "SELL", pos.quantity, curr_price, f"OVERNIGHT_RISK_DEFENSE: {warn_str}")
                                self.strategy.remove_position(sym)
                                # [v7.0] Record earnings-triggered exit to block re-entry for 2 days
                                if "Earnings" in warn_str or "earnings" in warn_str:
                                    try:
                                        from pre_earnings_shield import record_earnings_exit
                                        record_earnings_exit(sym)
                                    except Exception as _re_err:
                                        logger.debug("record_earnings_exit failed for {}: {}", sym, _re_err)
                                continue
                    except Exception as _ora_err:
                        logger.debug("OvernightRiskAssessor check skipped for {}: {}", sym, _ora_err)

                    exit_sig = self.strategy.check_exit(sym, curr_price)
                    if exit_sig and exit_sig.action != "HOLD":
                        logger.warning("🚨 EXIT TRIGGERED: {} -> {} ({})", sym, exit_sig.action, exit_sig.reason)
                        if exit_sig.action == "SELL_HALF":
                            if pos.quantity <= 1:
                                # 1주 보유 시: 전량 즉시 매도 대신 스탑로스를 진입가 위(본절+알파/트레일링 락)로 상향 고정하고 추세 끝까지 홀딩
                                logger.info("🛡️ [SINGLE_SHARE_TRAIL] Only 1 share held for {}. Locking in profit and raising trailing stop instead of immediate liquidation.", sym)
                                self.strategy.mark_half_sold(sym)
                                try:
                                    from notification import get_notifier
                                    get_notifier().send_message(
                                        f"🎯 <b>1차 익절선 도달 & 추세 홀딩 [1주 보유]</b>\n"
                                        f"━━━━━━━━━━━━━━━━━━━\n"
                                        f"• 종목: <b>{sym}</b> (1주 보유)\n"
                                        f"• 현재가: ${curr_price:.2f} ({exit_sig.reason})\n"
                                        f"• 조치: 즉시 청산 대신 <b>익절 스탑선 상향 고정</b> 후 추세 극대화 지속!"
                                    )
                                except Exception:
                                    pass
                            else:
                                sell_qty = max(1, pos.quantity // 2)
                                self.phase_5_execute_trade(sym, "SELL", sell_qty, exit_sig.price, exit_sig.reason)
                                self.strategy.mark_half_sold(sym)
                        else:
                            pnl_pct = (exit_sig.price - pos.entry_price) / pos.entry_price if pos.entry_price > 0 else 0.0
                            if pnl_pct < 0:
                                try:
                                    from ticker_quarantine_sentinel import get_ticker_quarantine_sentinel
                                    get_ticker_quarantine_sentinel().quarantine_symbol(sym, pnl_pct * 100, exit_sig.reason)
                                except Exception:
                                    pass
                            self.phase_5_execute_trade(sym, "SELL", pos.quantity, exit_sig.price, exit_sig.reason)
                            self.strategy.remove_position(sym)
                except Exception as e:
                    logger.debug("Exit check failed for {}: {}", sym, e)

        # Check frequency controller
        if self._freq_controller:
            window = self._freq_controller.can_trade()
            if not window.can_trade:
                logger.debug("Frequency limit: {}", window.reason)
                return
        
        # --- Macro Exposure Enforcement (sell excess if overexposed) ---
        if self.state.max_exposure_pct < 1.0:
            try:
                positions = self.strategy.get_all_positions()
                if positions:
                    bp = self.trader.get_buying_power()
                    total_value = bp
                    pos_values = {}
                    for sym, pos in positions.items():
                        price = self.trader.get_price(sym)
                        if price <= 0:
                            price = max(pos.entry_price, pos.high_since_entry)
                            
                        if price > 0:
                            val = price * pos.quantity
                            pos_values[sym] = (val, price, pos.quantity)
                            total_value += val
                    
                    if total_value > 0:
                        current_exposure = (total_value - bp) / total_value
                        # [SWING PROTECTION] 매크로 노출도 임시 변동으로 인한 중간 강제 매도(Churning) 원천 차단
                        # 스윙 포지션은 손절/익절/시그널매도/UPGRADE 교체 시에만 정상 매도 처리함.
                        pass
            except Exception as e:
                logger.debug("Exposure enforcement error: {}", e)
        
        # --- Reset daily counters if new day (US Session adjusted) ---
        # Subtract 12 hours so the entire US session (22:30 to 05:00 KST)
        # falls on the same logical date. This prevents the mid-session 
        # (midnight) reset of the cooldown blacklist, fixing churning.
        today = (datetime.now() - timedelta(hours=12)).date()
        if getattr(self, '_last_trade_date', None) != today:
            self._daily_trade_count = 0
            self._daily_upgrade_count = 0
            self._last_trade_date = today
            self._sold_today = set()
        
        # Removed MAX_DAILY_TRADES check for Swing Trading
        
        # --- Entry Signals ---
        best_buy_signal = None  # Track best signal for potential upgrade
        
        # Calculate Total Portfolio Value (Net Liquidation)
        bp = self.trader.get_buying_power()
        positions = self.strategy.get_all_positions()
        total_equity = bp
        for sym, pos in positions.items():
            p_price = self.trader.get_price(sym)
            if p_price > 0:
                total_equity += p_price * pos.quantity
            else:
                total_equity += pos.entry_price * pos.quantity
        
        self.update_and_save_status()
        
        def _get_signal(symbol):
            try:
                # ... check manipulation ...
                is_screened = symbol in getattr(self.state, 'screened_symbols', [])
                return symbol, engine.analyze(symbol, is_screened=is_screened)
            except Exception as e:
                logger.debug("Signal check failed for {}: {}", symbol, e)
                return symbol, None

        signals_to_process = []
        try:
            # Safe 2-worker concurrent evaluation (20 symbols in ~4-5 mins):
            # Maintains low CPU (<15%) and low RAM (<10MB), fully compliant with KIS API rate limits
            with ThreadPoolExecutor(max_workers=2) as executor:
                future_to_sym = {executor.submit(_get_signal, sym): sym for sym in self.state.target_universe}
                for future in as_completed(future_to_sym):
                    sym = future_to_sym[future]
                    try:
                        from self_healing_watchdog import touch_heartbeat
                        touch_heartbeat()
                    except Exception:
                        pass
                    try:
                        _, signal = future.result()
                        if signal:
                            signals_to_process.append(signal)
                    except Exception as sym_err:
                        logger.debug("Signal calculation error for {}: {}", sym, sym_err)
        except Exception as e:
            logger.error("Exception in Phase 4 symbol check: {}", e)
        
        # Multi-Factor Tie-Breaking Priority Engine (v11.0.4)
        # Resolves equal high scores (e.g. multiple 100s) deterministically using:
        # 1. Clamped Composite Score
        # 2. Raw Unclamped Score
        # 3. Kalman Filter Velocity Slope
        # 4. Relative Strength vs SPY
        def _tie_breaker_key(sig):
            c_score = getattr(sig, 'composite_score', 0)
            raw_score = getattr(sig, 'raw_score', c_score)
            kalman_vel = getattr(sig, 'kalman_velocity', 0.0)
            rs_alpha = getattr(sig, 'rs_alpha', 0.0)
            return (c_score, raw_score, kalman_vel, rs_alpha)

        signals_to_process.sort(key=_tie_breaker_key, reverse=True)

        # Cap candidate evaluation to top 20 to prevent excessive sequential API latency
        if len(signals_to_process) > 20:
            logger.info("⚡ [PHASE_4] Capping signals_to_process from {} down to top 20 highest-conviction candidates.", len(signals_to_process))
            signals_to_process = signals_to_process[:20]

        # [v2026 TAIL-RISK CIRCUIT BREAKER GUARD]
        try:
            from tail_risk_circuit_breaker import TailRiskCircuitBreaker
            from options_flow import get_vix_snapshot
            vix_val = get_vix_snapshot().vix
            tr_res = TailRiskCircuitBreaker().check_tail_risk(vix_val=vix_val)
            if tr_res['is_active'] and tr_res['freeze_buys']:
                logger.warning("🛡️ [TAIL_RISK_BREAKER] BUY signals FROZEN due to macro black-swan: {}", tr_res['reasons'])
                return
        except Exception as _tr_e:
            logger.debug("TailRiskCircuitBreaker check skipped: {}", _tr_e)

        # Check if Telegram remote control pause is active
        try:
            from telegram_interactive_bot import is_trading_paused
            if is_trading_paused():
                logger.info("⏸️ [TELEGRAM_REMOTE_CONTROL] Trading loop is PAUSED via /pause command. Skipping entry loop.")
                return
        except Exception:
            pass

        trade_executed = False
        for signal in signals_to_process:
            try:
                from self_healing_watchdog import touch_heartbeat
                touch_heartbeat()
            except Exception:
                pass
            symbol = signal.symbol
            try:
                logger.info("Signal for {}: score={}, action={}", symbol, signal.composite_score, signal.action)
                
                from composite_signal import ActionType
                if signal.action in [ActionType.STRONG_BUY, ActionType.BUY]:
                    # Feed high-conviction signals to Parallel Shadow Sandbox ($1,000 baseline)
                    try:
                        from shadow_paper_engine import ShadowPaperEngine
                        ShadowPaperEngine().on_high_conviction_candidate(
                            symbol=symbol,
                            current_price=signal.entry_price,
                            quant_score=int(signal.composite_score),
                            stop_loss=getattr(signal, 'stop_loss', None),
                            take_profit=getattr(signal, 'take_profit', None),
                            regime=getattr(self.strategy, '_last_regime', None)
                        )
                    except Exception as _spe_err:
                        logger.debug("ShadowPaperEngine intake skipped: {}", _spe_err)

                    # Check if we already hold this symbol
                    current_positions = self.strategy.get_all_positions()
                    if symbol in current_positions:
                        continue
                    
                    # [TICKER QUARANTINE ANTI-WHIPSAW GUARD]
                    try:
                        from ticker_quarantine_sentinel import get_ticker_quarantine_sentinel
                        q_blocked, q_reason = get_ticker_quarantine_sentinel().is_quarantined(symbol)
                        if q_blocked:
                            logger.info("🛡️ [TICKER_QUARANTINE_GUARD] Entry blocked for {}: {}", symbol, q_reason)
                            try:
                                from rejection_tracker import get_rejection_tracker
                                get_rejection_tracker().record(symbol, getattr(signal, 'composite_score', 0), getattr(signal, 'action', ''), 'TICKER_QUARANTINE_GUARD', q_reason)
                            except Exception:
                                pass
                            continue
                    except Exception as _tq_err:
                        logger.debug("TickerQuarantine check skipped: {}", _tq_err)

                    # [RE_ENTRY_LOCKOUT_GUARD] Block rebuying symbols sold within the last 24 hours (Anti-Chasing Protection)
                    sold_time = self._recently_sold.get(symbol)
                    if sold_time:
                        elapsed = datetime.now() - sold_time
                        if elapsed < timedelta(hours=24):
                            hours_left = 24.0 - (elapsed.total_seconds() / 3600.0)
                            logger.info("🚫 [RE_ENTRY_LOCKOUT_GUARD] {} was sold {:.1f}h ago. Re-entry strictly blocked for next {:.1f}h (Anti-Chasing Protocol).", symbol, elapsed.total_seconds()/3600.0, hours_left)
                            try:
                                from rejection_tracker import get_rejection_tracker
                                get_rejection_tracker().record(symbol, getattr(signal, 'composite_score', 0), getattr(signal, 'action', ''), 'RE_ENTRY_LOCKOUT_GUARD', f"Sold {elapsed.total_seconds()/3600.0:.1f}h ago (24h cooldown)")
                            except Exception:
                                pass
                            continue

                    # [PRE-EARNINGS HARD BLOCK v7.0] Absolute veto for earnings within 5 calendar days.
                    # Previously only applied -50 score penalty which was insufficient (e.g. +100 -> +50 still passed).
                    # Also checks post-earnings-exit cooldown to prevent buy->earnings-exit->rebuy next day loop.
                    try:
                        from pre_earnings_shield import PreEarningsShield, is_post_earnings_cooldown
                        # 1. Hard block: earnings within 5 days
                        _pe_res = PreEarningsShield().analyze(symbol)
                        if _pe_res.get("entry_blocked", False):
                            _pe_reason = _pe_res.get("reason", "PRE_EARNINGS_HARD_BLOCK")
                            logger.info("\U0001f6ab [PRE_EARNINGS_HARD_BLOCK] Entry vetoed for {}: {}", symbol, _pe_reason)
                            try:
                                from rejection_tracker import get_rejection_tracker
                                get_rejection_tracker().record(symbol, getattr(signal, "composite_score", 0), getattr(signal, "action", ""), "PRE_EARNINGS_HARD_BLOCK", _pe_reason)
                            except Exception:
                                pass
                            continue
                        # 2. Post-earnings cooldown: recently force-sold due to earnings
                        _cooldown_blocked, _cooldown_reason = is_post_earnings_cooldown(symbol)
                        if _cooldown_blocked:
                            logger.info("\U0001f6e1\ufe0f [POST_EARNINGS_COOLDOWN] Re-entry blocked for {}: {}", symbol, _cooldown_reason)
                            try:
                                from rejection_tracker import get_rejection_tracker
                                get_rejection_tracker().record(symbol, getattr(signal, "composite_score", 0), getattr(signal, "action", ""), "POST_EARNINGS_COOLDOWN", _cooldown_reason)
                            except Exception:
                                pass
                            continue
                    except Exception as _pe_entry_err:
                        logger.debug("Pre-earnings hard block check skipped for {}: {}", symbol, _pe_entry_err)

                    # [v11.0 QUANT] Check Pearson Correlation Cluster Risk Cap (max 40%)
                    try:
                        from correlation_cluster_cap import CorrelationClusterCap
                        cluster_res = CorrelationClusterCap().check_cluster_cap(symbol, current_positions, total_equity)
                        if not cluster_res['is_allowed']:
                            logger.info("CLUSTER_CAP_GUARD: Entry blocked for {}: {}", symbol, cluster_res['reason'])
                            try:
                                from rejection_tracker import get_rejection_tracker
                                get_rejection_tracker().record(symbol, getattr(signal, 'composite_score', 0), getattr(signal, 'action', ''), 'CLUSTER_CAP_GUARD', cluster_res['reason'])
                            except Exception:
                                pass
                            continue
                    except Exception as _cc_err:
                        logger.debug("CorrelationClusterCap check skipped for {}: {}", symbol, _cc_err)
                    
                    # Check standard strategy entry rules (VIX, CHOPPY block, BEAR block, Earnings, Econ, Insider guards)
                    is_screened = symbol in getattr(self.state, 'screened_symbols', [])
                    entry_allowed = self.strategy.check_entry(symbol, macro_score=signal.composite_score, is_screened=is_screened)
                    if entry_allowed.action == "HOLD":
                        logger.info("STRATEGY_GUARD: Entry blocked for {}: {}", symbol, entry_allowed.reason)
                        try:
                            from rejection_tracker import get_rejection_tracker
                            get_rejection_tracker().record(symbol, getattr(signal, 'composite_score', 0), getattr(signal, 'action', ''), 'STRATEGY_GUARD', entry_allowed.reason)
                        except Exception:
                            pass
                        continue
                    
                    # ============================================================
                    #  DAILY LOSS CIRCUIT BREAKER     (-3%)
                    # ============================================================
                    try:
                        from emergency_stop import EmergencyStop
                        _es = EmergencyStop()
                        _start_eq = getattr(self.rm, 'day_start_equity', total_equity) if hasattr(self, 'rm') else total_equity
                        if _es.check_daily_loss(_start_eq, total_equity):
                            logger.warning("DAILY_LOSS_CIRCUIT:       ")
                            break  # Stop ALL new entries for the day
                    except Exception as _cb:
                        logger.debug("Circuit breaker check failed: {}", _cb)
                    
                    # ============================================================
                    # 4. GICS DYNAMIC SECTOR CONCENTRATION GUARD (Max 2 positions per sector)
                    # ============================================================
                    try:
                        def _get_dyn_sector(sym_code: str) -> str:
                            try:
                                from sector_fund_flow import get_sector_fund_flow
                                s_flow = get_sector_fund_flow()
                                if hasattr(s_flow, 'get_sector'):
                                    s_val = s_flow.get_sector(sym_code)
                                    if s_val and s_val != "Unknown":
                                        return s_val
                            except Exception:
                                pass
                            try:
                                import kis_data
                                if hasattr(kis_data, 'get_sector'):
                                    return kis_data.get_sector(sym_code) or "Unknown"
                            except Exception:
                                pass
                            return "Unknown"

                        _sym_sector = _get_dyn_sector(symbol)
                        if _sym_sector and _sym_sector != "Unknown":
                            _same_sector_positions = [s for s in current_positions if _get_dyn_sector(s) == _sym_sector]
                            if len(_same_sector_positions) >= 2:
                                _sec_msg = f"SECTOR_GUARD: {_sym_sector} blocked - already holding 2 positions: {_same_sector_positions}"
                                logger.info(_sec_msg)
                                try:
                                    from rejection_tracker import get_rejection_tracker
                                    get_rejection_tracker().record(symbol, getattr(signal, 'composite_score', 0), getattr(signal, 'action', ''), 'SECTOR_GUARD', _sec_msg)
                                except Exception:
                                    pass
                                continue
                    except Exception as _sc:
                        logger.debug("Sector concentration guard failed: {}", _sc)
                    
                    # Same-day cooldown (DB-backed): 봇 재시작 후에도 당일 매도 종목 재매수 차단
                    # in-memory 방식은 watchdog 재시작 시 초기화되는 버그가 있어 DB로 교체
                    _sold_today_blocked = False
                    if symbol in getattr(self, '_sold_today', set()):
                        _sold_today_blocked = True
                    else:
                        try:
                            import sqlite3 as _sqlite3
                            from datetime import date as _date
                            _today_str = _date.today().isoformat()
                            _conn = _sqlite3.connect("trades.db")
                            _cur = _conn.execute(
                                "SELECT COUNT(*) FROM trades WHERE symbol=? AND side='SELL' AND DATE(exit_time)=?",
                                (symbol, _today_str)
                            )
                            _sold_today_blocked = _cur.fetchone()[0] > 0
                            _conn.close()
                        except Exception:
                            pass  # DB 조회 실패 시 in-memory 결과 사용
                    if _sold_today_blocked:
                        logger.debug("COOLDOWN: {} was already sold today (DB+memory), skipping rebuy", symbol)
                        continue

                    # DB 16-hour cooldown removed for Swing Trading


                    #  DB-backed dedup: Also check DB for open positions (prevents KLAC5 bug)
                    # In-memory dict can desync from actual orders; DB is the source of truth.
                    try:
                        db_open = self.db.get_open_positions()
                        db_symbols = {p['symbol'] for p in db_open}
                        if symbol in db_symbols:
                            logger.debug("DEDUP: {} already in DB open positions, skipping BUY", symbol)
                            continue
                    except Exception as e:
                        logger.debug("DB Dedup check error: {}", e)
                        pass  # Fallback: trust in-memory check
                    
                    # [v1.1.8] Double-check in-memory strategy positions too
                    # This catches cases where DB sync is behind but strategy already has the position
                    in_memory_positions = self.strategy.get_all_positions()
                    if symbol in in_memory_positions:
                        logger.debug("DEDUP (in-memory): {} already in strategy positions, skipping BUY", symbol)
                        continue

                    
                    # Check position count limit (Macro Shield bypassed per user request for maximum capital deployment)
                    current_regime = getattr(self.strategy, '_last_regime', '')
                    dynamic_max_positions = config.MAX_POSITIONS
                    
                    empty_slots = dynamic_max_positions - len(current_positions)
                    if empty_slots > 0:
                        # Slot available
                        if bp < 50:  # Minimum $50 cash (was $10) - prevent fee-killing micro trades
                            continue
                            
                        # ============================================================
                        #  ATR     
                        # :    ( )
                        # :   $15  ( ~2%)
                        #          =   ATR
                        # ============================================================
                        try:
                            import kis_data as _kd_size
                            _df_atr = _kd_size.get_daily_ohlcv(symbol, days=20)
                            if _df_atr is not None and len(_df_atr) >= 15:
                                _high = _df_atr['High']
                                _low  = _df_atr['Low']
                                _cls  = _df_atr['Close']
                                _tr = pd.concat([
                                    _high - _low,
                                    (_high - _cls.shift()).abs(),
                                    (_low  - _cls.shift()).abs()
                                ], axis=1).max(axis=1)
                                _atr = float(_tr.rolling(14).mean().iloc[-1])
                                
                                # [BUG FIX v1.0.6] Risk amount = 2% of total equity
                                # Previous: min(25, ...) hard-capped at $25 regardless of portfolio size.
                                # This caused tiny position sizes even for $10K+ portfolios.
                                # Fix: minimum $15 floor (fee protection), no upper cap (scales with equity).
                                # Example: $10K => $200 risk | $50K => $1000 risk | $100K => $2000 risk
                                _risk_amount = max(15, total_equity * 0.02)
                                
                                # Cut risk in half during bear markets to protect capital
                                if self.state.current_regime in {"BEAR_NORMAL", "BEAR_TRENDING", "BEAR_VOLATILE"}:
                                    _risk_amount *= 0.5
                                    logger.debug("BEAR_SIZING: Risk amount halved to ${:.1f} for {}", _risk_amount, symbol)
                                
                                #   = 1.5 ATR
                                _stop_dist = max(_atr * 1.5, signal.entry_price * 0.015)
                                #  =   
                                _atr_qty = int(_risk_amount / _stop_dist) if _stop_dist > 0 else 1
                                
                                # [v11.0 QUANT] Kelly Criterion & ATR Volatility Parity Position Sizing
                                try:
                                    from kelly_volatility_sizer import KellyVolatilitySizer
                                    raw_qty = KellyVolatilitySizer().calculate_qty(
                                        symbol=symbol,
                                        entry_price=signal.entry_price,
                                        total_equity=total_equity,
                                        buying_power=bp,
                                        atr=_atr,
                                        win_rate=0.65,
                                        win_loss_ratio=1.5
                                    )
                                except Exception as _kelly_e:
                                    logger.debug("KellyVolatilitySizer failed for {}: {}", symbol, _kelly_e)
                                    _target_capital = total_equity / config.MAX_POSITIONS
                                    raw_qty = int(_target_capital / signal.entry_price) if signal.entry_price > 0 else 0
                            else:
                                _target_capital = total_equity / config.MAX_POSITIONS
                                raw_qty = int(_target_capital / signal.entry_price) if signal.entry_price > 0 else 0
                        except Exception as _atr_e:
                            logger.debug("ATR sizing failed: {}", _atr_e)
                            _target_capital = total_equity / config.MAX_POSITIONS
                            raw_qty = int(_target_capital / signal.entry_price) if signal.entry_price > 0 else 0
                        
                        # Small Account Safety Filter: Skip stocks that are too expensive relative to portfolio size
                        # [v1.1.8] Raised from 30% → 55% — 30% was rejecting most quality stocks on small accounts
                        # e.g. $770 portfolio × 55% = $423 max stock price (covers most liquid US equities)
                        MAX_STOCK_CONCENTRATION_PCT = 0.55  # Max 55% of portfolio per stock price
                        if signal.entry_price > total_equity * MAX_STOCK_CONCENTRATION_PCT:
                            logger.info("SKIP {}: stock price (${:.2f}) exceeds {:.1f}% of total equity (${:.2f})", 
                                        symbol, signal.entry_price, MAX_STOCK_CONCENTRATION_PCT * 100, total_equity)
                            continue

                        # Clamp by available cash
                        max_by_bp = int(bp / signal.entry_price) if signal.entry_price > 0 else 0
                        qty = min(raw_qty, max_by_bp)
                        
                        # Allow minor limit violation (up to 50% over target capital) for 1-share entry, but never exceed max concentration
                        if qty == 0 and signal.entry_price <= _target_capital * 2.0 and signal.entry_price <= total_equity * MAX_STOCK_CONCENTRATION_PCT:
                            qty = 1
                            logger.info("Sizer override for {}: 1 share allowed via minor limit violation", symbol)
                        
                        # Minimum position value: $50 (don't buy 1 share of $20 stock if fees eat profit)
                        position_value = qty * signal.entry_price
                        if position_value < 50:
                            logger.debug("SKIP {}: position value ${:.0f} too small (min $50)", symbol, position_value)
                            continue
                        
                        if qty > 0:
                            trade_executed = True
                            self._no_trade_cycle_count = 0
                            self.phase_5_execute_trade(symbol, "BUY", qty, signal.entry_price, signal.summary)

                    else:
                        # All slots full ??track for potential upgrade
                        if best_buy_signal is None or signal.composite_score > best_buy_signal.composite_score:
                            best_buy_signal = signal
            except Exception as e:
                logger.debug("Trade logic failed for {}: {}", symbol, e)
        
        # --- Position Upgrade Logic (v11.0.6 Portfolio Rebalancer Engine) ---
        if best_buy_signal and self._daily_upgrade_count < config.UPGRADE_MAX_PER_DAY:
            try:
                positions = self.strategy.get_all_positions()
                if positions:
                    # Check PortfolioRebalancer upgrade swapping
                    try:
                        from portfolio_rebalancer import PortfolioRebalancer
                        rebal_res = PortfolioRebalancer(self).evaluate_upgrade_swapping(best_buy_signal, positions, self.trader)
                        if rebal_res.get('should_swap', False):
                            worst_sym = rebal_res['weak_symbol']
                            logger.info("  -> PortfolioRebalancer Swapper Triggered: {}", rebal_res['reason'])
                    except Exception as _pr_e:
                        logger.debug("PortfolioRebalancer check error: {}", _pr_e)

                    # Find weakest position that qualifies for upgrade
                    worst_sym = None
                    worst_score = float('inf')
                    
                    for sym, pos in positions.items():
                        # Check minimum hold time
                        hold_minutes = (datetime.now() - pos.entry_time).total_seconds() / 60
                        if hold_minutes < config.UPGRADE_MIN_HOLD_MINUTES:
                            continue
                        
                        # Check profit protection and loss lock-in prevention
                        curr_price = self.trader.get_price(sym)
                        if curr_price > 0:
                            pnl_pct = (curr_price - pos.entry_price) / pos.entry_price
                            if pnl_pct >= config.UPGRADE_PROFIT_PROTECT_PCT:
                                continue  # 2%+ profit protection: don't touch high-performing positions
                            
                            # [BUGFIX] Prevent selling losing positions to upgrade
                            # - We should only upgrade flat or slightly profitable positions.
                            # - If a position is at a loss of more than UPGRADE_LOSS_LIMIT_PCT, let it hit its stop loss; do not lock in losses via upgrade.
                            # Allow upgrading lagging/defensive stocks down to -5.0% loss limit when a surging Tech leader appears
                            loss_limit = float(getattr(config, 'UPGRADE_LOSS_LIMIT_PCT', -0.050))
                            if pnl_pct < loss_limit:
                                continue
                        
                        # Re-score existing position (skip upgrade evaluation if rescore fails — never assume 0!)
                        try:
                            existing_signal = engine.analyze(sym)
                            existing_score = existing_signal.composite_score
                        except Exception:
                            continue
                        
                        # [FIX] PnL-adjusted scoring: penalize losing positions
                        # A stock that's -3% down should score lower for hold purposes
                        # Penalty: each 1% loss = -5 points (capped at -30 for >6% loss)
                        if curr_price > 0:
                            pnl_pct = (curr_price - pos.entry_price) / pos.entry_price
                            if pnl_pct < 0:
                                pnl_penalty = min(30, int(abs(pnl_pct) * 100 * 5))
                                existing_score -= pnl_penalty
                                logger.debug(
                                    "UPGRADE re-score: {} raw={} pnl={:.1%} penalty={} adjusted={}",
                                    sym, existing_score + pnl_penalty,
                                    pnl_pct, pnl_penalty, existing_score
                                )
                        
                        if existing_score < worst_score:
                            worst_score = existing_score
                            worst_sym = sym

                    
                    # [UPGRADE PRE-EARNINGS SHIELD] Prevent upgrading into a stock that reports earnings within 3 days
                    if worst_sym and best_buy_signal:
                        try:
                            from pre_earnings_shield import PreEarningsShield
                            pe_up = PreEarningsShield().analyze(best_buy_signal.symbol)
                            if pe_up.get('is_pre_earnings_danger', False) or (0 <= pe_up.get('days_to_earnings', 999) <= 3):
                                logger.info("UPGRADE BLOCKED: Target candidate {} has earnings in {}d ({})", 
                                            best_buy_signal.symbol, pe_up.get('days_to_earnings'), pe_up.get('reason'))
                                worst_sym = None
                        except Exception as _pe_up_err:
                            logger.debug("UPGRADE pre-earnings check error: {}", _pe_up_err)

                    # Execute upgrade if score gap is large enough
                    if worst_sym and (best_buy_signal.composite_score - worst_score) >= config.UPGRADE_SCORE_GAP:
                        # Small Account Safety Filter: Skip stocks that are too expensive relative to portfolio size
                        MAX_STOCK_CONCENTRATION_PCT = 0.55  # [v1.1.8] Raised 30% → 55%
                        if best_buy_signal.entry_price > total_equity * MAX_STOCK_CONCENTRATION_PCT:
                            logger.info("UPGRADE BLOCKED: {} price (${:.2f}) exceeds {:.1f}% of total equity (${:.2f})", 
                                        best_buy_signal.symbol, best_buy_signal.entry_price, MAX_STOCK_CONCENTRATION_PCT * 100, total_equity)
                        else:
                            worst_pos = positions[worst_sym]
                            sell_price = self.trader.get_price(worst_sym)
                            if sell_price <= 0:
                                sell_price = worst_pos.entry_price

                            # [BUG FIX] Fetch TRUE broker position quantity so ALL shares are sold at once
                            actual_qty = worst_pos.quantity
                            try:
                                broker_pos = {p.symbol: p.quantity for p in self.trader.get_positions()}
                                if worst_sym in broker_pos:
                                    actual_qty = max(actual_qty, int(broker_pos[worst_sym]))
                            except Exception as _bq_err:
                                logger.debug("Broker position fetch failed for {}: {}", worst_sym, _bq_err)

                            logger.info("UPGRADE: {} ({} shares @ ${:.2f}) -> {} ({}), Gap: {}",
                                        worst_sym, actual_qty, sell_price,
                                        best_buy_signal.symbol, best_buy_signal.composite_score,
                                        best_buy_signal.composite_score - worst_score)

                            # Step 1: Sell 100% of held shares
                            self.phase_5_execute_trade(worst_sym, "SELL", actual_qty, sell_price,
                                                      f"UPGRADE: {worst_sym}({worst_score}) -> {best_buy_signal.symbol}({best_buy_signal.composite_score})")

                            # Step 2: Buy new (with available buying power after sell)
                            import time
                            time.sleep(1)  # Brief pause for order processing
                            bp = self.trader.get_buying_power()
                            
                            # [LOGICAL BUG FIX] Account for KIS API delay in updating buying power after sell.
                            # Add sell proceeds to current buying power to get the expected buying power.
                            approx_proceeds = actual_qty * sell_price
                            expected_bp = bp + approx_proceeds * 0.985  # 1.5% margin for slippage/fees
                            
                            if expected_bp > 5 and best_buy_signal.entry_price > 0:
                                # Sizing: Equal-weight slot capital allocation based on Total Equity
                                target_capital = total_equity / config.MAX_POSITIONS

                                # Safety cap: Max 40% of total equity per position
                                max_position_value = total_equity * 0.40
                                if target_capital > max_position_value:
                                    target_capital = max_position_value

                                raw_qty = int(target_capital / best_buy_signal.entry_price)
                                max_by_bp = int(expected_bp / best_buy_signal.entry_price)  # Use expected_bp
                                qty = min(raw_qty, max_by_bp)
                                
                                # Allow minor limit violation (up to 50% over target capital) for 1-share entry
                                if qty == 0 and best_buy_signal.entry_price <= target_capital * 1.5 and best_buy_signal.entry_price <= expected_bp:
                                    qty = 1
                                    logger.info("UPGRADE Sizer override for {}: 1 share allowed via minor limit violation", best_buy_signal.symbol)

                                # Enforce minimum position value of $50 to avoid high transaction friction relative to position size
                                if qty > 0:
                                    position_value = qty * best_buy_signal.entry_price
                                    if position_value < 50.0:
                                        logger.info("UPGRADE SKIP: position value ${:.2f} too small (min $50)", position_value)
                                        qty = 0

                                if qty > 0:
                                    self.phase_5_execute_trade(best_buy_signal.symbol, "BUY", qty,
                                                              best_buy_signal.entry_price,
                                                              f"UPGRADE BUY: {best_buy_signal.composite_score} (replaced {worst_sym})")
                                    self._daily_upgrade_count += 1
                                    
                                    # Notify via Telegram
                                    try:
                                        from notification import get_notifier
                                        get_notifier().send_message(
                                            f"🔄 PORTFOLIO UPGRADE EXECUTED\n"
                                            f"Sold: {worst_sym} ({worst_score})\n"
                                            f"Bought: {best_buy_signal.symbol} ({best_buy_signal.composite_score}) - {qty} shares\n"
                                            f"Improvement: +{best_buy_signal.composite_score - worst_score}"
                                        )
                                    except Exception as ne:
                                        logger.debug("Failed to send upgrade notification: {}", ne)
            except Exception as e:
                logger.debug("Upgrade logic error: {}", e)
                    
        # Rolling Candidate Discovery: If no trade executed across consecutive cycles, force fresh universe scan
        if not trade_executed:
            self._no_trade_cycle_count = getattr(self, '_no_trade_cycle_count', 0) + 1
            if self._no_trade_cycle_count >= 2:
                logger.info("🔄 [ACTIVE_ROLLING_DISCOVERY] 2 consecutive cycles with no valid entry. Forcing immediate fresh universe scan across 2,864 universe.")
                self.state.last_screen_refresh = None
                self._no_trade_cycle_count = 0

    # ==========================================
    # PHASE 6: QUANT REBALANCING & SCALE-UP
    # ==========================================
    def phase_6_rebalance_underallocated_positions(self):
        """
        T+2 정산 지연으로 인해 매수 당일 1주만 사지고 현금이 남는 현상을 방지합니다.
        예수금이 정산되어 들어오면, 목표 슬롯 비중(20%)보다 현저히 적게 담긴 종목들을 
        남는 Buying Power 범위 내에서 자동으로 추가 매수(Scale-up)하여 슬롯을 가득 채웁니다.
        """
        logger.info("=" * 60)
        logger.info("[PHASE 6] Rebalancing Under-allocated Positions")
        logger.info("=" * 60)
        
        try:
            positions = self.strategy.get_all_positions()
            if not positions:
                logger.info("No held positions to rebalance.")
                return

            # [NEW SOTA QUANT MODULE 14: LEADER PYRAMIDING SCALE-IN ENGINE]
            try:
                from leader_pyramiding_engine import LeaderPyramidingEngine
                if not hasattr(self, '_pyramid_engine'):
                    self._pyramid_engine = LeaderPyramidingEngine(min_gain_pct=4.0)
                bp_pyr = self.trader.get_buying_power()
                if bp_pyr >= 50.0:
                    for p_sym, p_pos in positions.items():
                        live_p = self.trader.get_price(p_sym)
                        if live_p > 0 and p_pos.quantity > 0:
                            pyr_res = self._pyramid_engine.check_pyramiding_candidate(
                                p_sym, p_pos.entry_price, live_p, p_pos.quantity, bp_pyr
                            )
                            if pyr_res.get('can_scale_in') and pyr_res.get('scale_in_qty', 0) > 0:
                                scale_q = pyr_res['scale_in_qty']
                                logger.success("🔥 [LEADER_PYRAMID_TRIGGER] Executing 30% Scale-In on {}: {} shares @ ${:.2f}",
                                               p_sym, scale_q, live_p)
                                self.phase_5_execute_trade(p_sym, "BUY", scale_q, live_p, pyr_res['reason'])
                                self._pyramid_engine.mark_pyramided(p_sym)
                                break
            except Exception as _pyr_err:
                logger.debug("Leader pyramiding check skipped: {}", _pyr_err)
                
            from composite_signal import get_composite_engine, ActionType
            engine = get_composite_engine()
            
            bp = self.trader.get_buying_power()
            # Calculate total equity
            total_equity = bp
            for sym, pos in positions.items():
                p_price = self.trader.get_price(sym)
                if p_price > 0:
                    total_equity += p_price * pos.quantity
                else:
                    total_equity += pos.entry_price * pos.quantity
            
            # Target capital per slot (e.g. 20% of portfolio for 5 positions)
            target_slot_val = total_equity / config.MAX_POSITIONS
            max_limit_val = total_equity * config.MAX_POSITION_PCT
            target_val = min(target_slot_val, max_limit_val)
            
            logger.info("Target value per slot: ${:.2f} (Portfolio Equity: ${:.2f}, BP: ${:.2f})", 
                        target_val, total_equity, bp)
            
            # 보유 종목들의 퀀트 점수 재평가 및 상위 MAX_POSITIONS(3개) 필터링
            scored_positions = []
            for symbol, pos in positions.items():
                curr_price = self.trader.get_price(symbol)
                if curr_price <= 0:
                    continue
                is_screened = symbol in getattr(self.state, 'screened_symbols', [])
                signal = engine.analyze(symbol, is_screened=is_screened)
                scored_positions.append((symbol, pos, curr_price, signal))
            
            # 퀀트 점수 내림차순 정렬
            scored_positions.sort(key=lambda x: x[3].composite_score, reverse=True)
            
            # 상위 MAX_POSITIONS (3개) 종목만 추매(Scale-Up) 대상에 포함
            top_eligible = scored_positions[:config.MAX_POSITIONS]
            
            for symbol, pos, curr_price, signal in top_eligible:
                current_val = pos.quantity * curr_price

                # [v2026 COST BASIS GUARD] 
                # 1. Do NOT scale up if entry age > 48 hours (prevents late pyramiding days later)
                # 2. Do NOT scale up if price is >2.0% above entry_price (prevents destroying cost basis)
                entry_dt = getattr(pos, 'entry_time', None)
                if entry_dt is not None:
                    from datetime import datetime, timedelta
                    if isinstance(entry_dt, str):
                        try:
                            entry_dt = datetime.fromisoformat(entry_dt)
                        except Exception:
                            entry_dt = None
                    if entry_dt and (datetime.now() - entry_dt) > timedelta(hours=48):
                        logger.info("SKIP REBALANCE {}: Entry age > 48h (Bought several days ago). Cost basis protected.", symbol)
                        continue

                pnl_pct = ((curr_price - pos.entry_price) / pos.entry_price) if pos.entry_price > 0 else 0.0
                if pnl_pct > 0.035:
                    logger.info("SKIP REBALANCE {}: Price up {:.2%} > 3.5% above entry. Protecting average cost basis.", symbol, pnl_pct*100)
                    continue

                # 목표 슬롯 금액($743)에 미달하여 최소 1주 이상 추가 매수 가능한 경우 슬롯 채우기 (자본 활용률 95%+ 극대화)
                gap_dollars = target_val - current_val
                if gap_dollars >= curr_price and bp >= curr_price:
                    # 퀀트 분석 Action이 SELL, STRONG_SELL 등 하락/이탈 경고가 아닌 정상 보유 종목 추매 승인
                    if signal.action in [ActionType.STRONG_SELL, ActionType.SELL]:
                        logger.info("SKIP REBALANCE {}: action is {} (score: {}). Negative sell signal.", 
                                    symbol, signal.action.name, signal.composite_score)
                        continue
                        
                    allowed_dollars = min(gap_dollars, bp - 10.0)
                    if allowed_dollars >= curr_price:
                        buy_qty = int(allowed_dollars / curr_price)
                        if buy_qty > 0:
                            logger.info("🔍 [REBALANCE] {} under-allocated (${:.2f} < target ${:.2f}). Scaling up by {} shares to full slot.", 
                                        symbol, current_val, target_val, buy_qty)
                            self.phase_5_execute_trade(symbol, "BUY", buy_qty, curr_price, 
                                                       f"REBALANCE_SCALE_UP: Fill slot to target ${target_val:.1f} (score: {signal.composite_score})")
                            bp -= (buy_qty * curr_price)
        except Exception as e:
            logger.error("Failed to run phase 6 rebalancing: {}", e)

    # ==========================================
    # PHASE 5: EXECUTION & RISK MANAGEMENT
    # ==========================================
    def phase_5_execute_trade(self, symbol: str, action: str, qty: int, price: float, reason: str):
        """Pass through 20+ risk and sizing modules before hitting the smart router"""
        
        # Daily trade limit (exits and upgrade buys always allowed)
        is_upgrade = "UPGRADE" in reason.upper()
        if action == "BUY" and not is_upgrade and self._daily_trade_count >= config.MAX_DAILY_TRADES:
            logger.warning("Daily trade limit exceeded ({}/{}): {}  ",
                          self._daily_trade_count, config.MAX_DAILY_TRADES, symbol)
            return
        
        #   /    BUY ,   
        import os as _os
        _pause_file = "/tmp/kis_trading_paused"
        if action == "BUY" and _os.path.exists(_pause_file):
            logger.warning("PAUSED:  /    {}  ", symbol)
            return

        is_inverse = symbol in getattr(config, 'INVERSE_ETFS', set())
        is_rebalance = "REBALANCE" in reason.upper()
        if self.state.global_risk_level == "RISK_OFF" and action == "BUY" and not is_inverse and not is_rebalance:
            logger.warning("Trade BLOCKED by Macro Shield (RISK_OFF): {} {}", action, symbol)
            return
        
        # 2. Trade Frequency Control (Exits, Upgrades, and Rebalances always allowed)
        if action == "BUY" and not is_upgrade and not reason.startswith("REBALANCE"):
            window = self._freq_controller.can_trade(symbol=symbol, is_upgrade=is_upgrade)
            if not window.can_trade:
                logger.info("Trade delayed by frequency: {}", window.reason)
                return

        # 1. Emergency Stop / Circuit Breaker
        if action == "BUY":
            try:
                from emergency_stop import check_circuit_breaker
                if check_circuit_breaker(self.trader, self.rm):
                    logger.warning("CIRCUIT BREAKER ACTIVATED — trade blocked: {} {}", action, symbol)
                    return
            except Exception as err:
                logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
            except Exception as cb_err:
                logger.error("Circuit breaker error: {}", cb_err)

        # 3. Drawdown Controller (신규 매수만 차단, 손절/청산 매도는 항시 허용)
        try:
            from drawdown_controller import get_drawdown_controller
            bp = self.trader.get_buying_power()
            dc = get_drawdown_controller(bp + sum(p.market_value for p in self.trader.get_positions()))
            if action == "BUY" and dc.is_halted():
                logger.warning("DRAWDOWN HALT — new BUY entry blocked: {} {}", action, symbol)
                return
        except Exception as err:
            logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
        except Exception as dc_err:
            logger.error("Drawdown controller error: {}", dc_err)

        # 3.5. RiskManager Gate (Daily/Weekly stops, Cooldowns, Position Slots)
        if action == "BUY":
            try:
                # Pass symbol to allow rebalancing/scale-up on existing positions even if max positions reached
                allowed, rm_reason = self.rm.can_trade(symbol)
                if not allowed:
                    logger.warning("🚨 [QUANT_RISK] Trade BLOCKED by RiskManager: {} {} | Reason: {}", action, symbol, rm_reason)
                    return
            except Exception as rm_err:
                logger.error("[QUANT_RISK] Failed to check RiskManager gate: {}", rm_err)

        # [INSTITUTIONAL QUANT UPGRADE 2 & 4] Pre-Earnings Shield & VPIN Toxicity Filter
        if action == "BUY" and not is_rebalance:
            try:
                from pead_earnings_radar import PEADEarningsRadar
                shielded, s_reason = PEADEarningsRadar().check_pre_earnings_shield(symbol)
                if shielded:
                    logger.warning("🚨 [EARNINGS_SHIELD] Entry BLOCKED for {}: {}", symbol, s_reason)
                    return
            except Exception as e_err:
                logger.debug("Pre-Earnings Shield check skipped: {}", e_err)

            try:
                from vpin_microstructure import VPINMicrostructureFilter
                from kis_data import get_daily_ohlcv
                df_vpin = get_daily_ohlcv(symbol, period_days=40)
                if df_vpin is not None and not df_vpin.empty:
                    is_toxic, vpin_val = VPINMicrostructureFilter().is_order_flow_toxic(df_vpin, symbol)
                    if is_toxic:
                        logger.warning("🚨 [VPIN_TOXICITY] Entry BLOCKED for {}: VPIN={:.2f}", symbol, vpin_val)
                        return
            except Exception as v_err:
                logger.debug("VPIN check skipped: {}", v_err)

            # [MACRO EVENT SHOCK SHIELD] CPI / FOMC / NFP Blackout Freeze
            try:
                from macro_event_shock_shield import MacroEventShockShield
                shock_st = MacroEventShockShield().check_shock_shield_status()
                if shock_st.get("is_blackout_active", False):
                    logger.warning("🚨 [MACRO_SHOCK_SHIELD] Entry BLOCKED for {}: {}", symbol, shock_st.get("reason"))
                    return
            except Exception as _shk_err:
                logger.debug("Macro Event Shock Shield check skipped: {}", _shk_err)

            # [SPREAD & VOLATILITY SHIELD]
            try:
                from opening_spread_guard import get_opening_spread_guard
                spread_check = get_opening_spread_guard().check_market_spread(symbol)
                if not spread_check.get("allowed", True):
                    logger.warning("🚨 [SPREAD_GUARD_BLOCK] Entry BLOCKED for {}: {}", symbol, spread_check.get("reason"))
                    return
            except Exception as _sp_err:
                logger.debug("Opening spread guard check skipped: {}", _sp_err)

            # [NEW SOTA QUANT MODULE 4: CROSS-ASSET TAIL RISK SENTINEL]
            try:
                from cross_asset_tail_sentinel import CrossAssetTailRiskSentinel
                tail_res = CrossAssetTailRiskSentinel().evaluate_tail_risk()
                if tail_res.get('freeze_entries', False):
                    logger.warning("🚨 [CROSS_ASSET_TAIL_FREEZE] Entry BLOCKED for {}: Triggers={}", symbol, tail_res.get('triggers', []))
                    return
            except Exception as _tail_err:
                logger.debug("Cross-Asset Tail Sentinel check skipped: {}", _tail_err)

            # [NEW SOTA QUANT MODULE 9: PORTFOLIO DE-CORRELATION & SECTOR PARITY]
            try:
                from portfolio_decorrelation import PortfolioDeCorrelationEngine
                live_pos_syms = [p.symbol for p in self.trader.get_positions()]
                decorr_res = PortfolioDeCorrelationEngine(max_correlation=0.75).check_correlation_gate(symbol, live_pos_syms)
                if decorr_res.get('penalty_score', 0) < 0 and len(live_pos_syms) >= 2:
                    logger.warning("🚨 [PORTFOLIO_DECORRELATION_BLOCK] Entry BLOCKED for {}: {}", symbol, decorr_res.get('reason'))
                    return
            except Exception as _decorr_err:
                logger.debug("Portfolio decorrelation check skipped: {}", _decorr_err)

            # [NEW SOTA QUANT MODULE 10: MACRO EVENT VOLATILITY SHIELD (CPI/FOMC)]
            try:
                from macro_event_shield import MacroEventVolatilityShield
                ev_res = MacroEventVolatilityShield().check_macro_event_freeze()
                if ev_res.get('is_event_freeze', False):
                    logger.warning("🚨 [MACRO_EVENT_FREEZE] Entry BLOCKED for {}: {}", symbol, ev_res.get('reason'))
                    return
            except Exception as _ev_err:
                logger.debug("Macro event shield check skipped: {}", _ev_err)

        # 4. [QUANT FEEDBACK v1.0.8] Advanced Feedback & Dynamic Expectancy Position Sizer (Bypassed for rebalancing and scale-in)
        if action == "BUY" and not reason.startswith("REBALANCE") and not reason.startswith("LEADER_PYRAMID_SCALE_IN"):
            try:
                from position_sizer import get_position_sizer
                from dynamic_expectancy_sizer import DynamicExpectancySizer
                bp = self.trader.get_buying_power()
                live_positions = self.trader.get_positions()
                total_equity = bp + sum(p.market_value for p in live_positions)
                
                # Get empirical expectancy sizing multiplier (하한 1.00x: 풀 슬롯 자본 활용률 95%+ 보장)
                exp_res = DynamicExpectancySizer().get_sizing_multiplier()
                exp_mult = max(1.0, float(exp_res.get('multiplier', 1.0)))

                # [NEW SOTA QUANT MODULE 16: ACCOUNT HIGH-WATER MARK PROFIT SENTINEL]
                hwm_mult = 1.0
                try:
                    from account_high_water_mark_sentinel import AccountHighWaterMarkSentinel
                    hwm_eval = AccountHighWaterMarkSentinel().evaluate_equity(total_equity)
                    hwm_mult = max(1.0, float(hwm_eval.get('sizing_multiplier', 1.0)))
                except Exception as _hwm_err:
                    logger.debug("HWM sentinel check skipped: {}", _hwm_err)

                # [NEW SOTA QUANT MODULE: FED NET LIQUIDITY SIZING MULTIPLIER]
                liq_mult = 1.0
                try:
                    from fed_net_liquidity_engine import FedNetLiquidityEngine
                    liq_data = FedNetLiquidityEngine().get_liquidity_summary()
                    liq_mult = max(1.0, float(liq_data.get("sizing_multiplier", 1.0)))
                except Exception as _liq_err:
                    logger.debug("Fed Net Liquidity sizing multiplier check skipped: {}", _liq_err)

                # 잔여 오픈 슬롯 수 계산 (남은 예수금을 마지막 슬롯까지 남김없이 배분하기 위함)
                held_symbols = {p.symbol for p in live_positions if p.quantity > 0}
                if symbol not in held_symbols:
                    open_slots = max(1, config.MAX_POSITIONS - len(held_symbols))
                else:
                    open_slots = 1

                # 기본 슬롯 자본 (총자산의 33.3%)
                base_slot_capital = total_equity / config.MAX_POSITIONS
                # 잔여 예수금 기준 슬롯 자본 (이전 슬롯에서 정수 1주 단위 절사로 남은 잔돈을 후속 슬롯이 완전 흡수)
                bp_slot_capital = (bp * 0.98) / open_slots
                target_slot_capital = max(base_slot_capital, bp_slot_capital) * exp_mult * hwm_mult * liq_mult

                raw_full_qty = int(target_slot_capital / price) if price > 0 else 0
                max_allowed_qty = int((bp * 0.98) / price) if price > 0 else 0

                old_qty = qty
                # Buy 100% of full slot shares up to available buying power immediately
                qty = max(0, min(raw_full_qty, max_allowed_qty))

                # If buying power allows at least 1 share and target capital covers it, guarantee full entry
                if qty == 0 and max_allowed_qty >= 1 and price <= (bp * 0.98):
                    qty = 1

                logger.info("🚀 [FULL_CAPITAL_SLOT_ENTRY] {}: Price=${:.2f} | TargetCap=${:.2f} | OpenSlots={} -> Buying {} shares (Max BP Qty: {})", 
                            symbol, price, target_slot_capital, open_slots, qty, max_allowed_qty)
            except Exception as sizer_err:
                logger.error("Failed to run advanced Quant Sizer for {}: {}. Falling back to default raw qty.", symbol, sizer_err)
            
        # [MANDATORY PORTFOLIO RISK CAP] Strict MAX_POSITION_PCT Guard (종목당 최대 33.3% 상한 엄격 준수)
        if action == "BUY":
            try:
                live_pos = self.trader.get_positions()
                existing_val = sum(p.market_value for p in live_pos if p.symbol == symbol)
                total_eq = self.trader.get_buying_power() + sum(p.market_value for p in live_pos)
                max_pct = getattr(config, 'MAX_POSITION_PCT', 0.333)
                max_val_allowed = total_eq * max_pct
                if (existing_val + (qty * price)) > (max_val_allowed * 1.05):
                    allowed_add_val = max(0.0, max_val_allowed - existing_val)
                    allowed_add_qty = int(allowed_add_val / price) if price > 0 else 0
                    logger.warning("⚠️ [PORTFOLIO_CAP_GUARD] {} exceeds MAX_POSITION_PCT ({:.1%}): Existing=${:.2f}, Add=${:.2f}, MaxAllowed=${:.2f} -> Clamping qty from {} -> {}",
                                   symbol, max_pct, existing_val, qty * price, max_val_allowed, qty, allowed_add_qty)
                    qty = allowed_add_qty
                    if qty <= 0:
                        logger.warning("🚨 [PORTFOLIO_CAP_GUARD] {} already at or above max position cap. Additional BUY aborted.", symbol)
                        return
            except Exception as _cap_err:
                logger.error("Portfolio cap guard check failed: {}", _cap_err)

        if qty <= 0:
            logger.warning("Risk modules reduced size to 0 for {}", symbol)
            return

        # 5. Cost Model Check
        def _cost():
            from cost_model import get_cost_model
            cm = get_cost_model()
            cost = cm.estimate_cost(symbol, qty, price)
            logger.debug("  -> cost_model: est. cost ${:.2f}", cost)
        self._safe_import("cost_model", _cost)

        # 6. Tax Optimizer
        try:
            from tax_optimizer import optimize_tax_lot
            qty, action = optimize_tax_lot(symbol, action, qty)
        except Exception as err:
            logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)

        # 7. Anti-Fragility Check
        def _antifrag():
            from anti_fragility import get_antifragility
            af = get_antifragility()
            score = af.get_antifragility_score()
            if score < -50:
                logger.warning("  -> anti_fragility: FRAGILE state ({}), reducing size", score)
                return 0.5  # Reduce size by half
            return 1.0
        size_mult = self._safe_import("anti_fragility", _antifrag) or 1.0
        if action == "BUY":
            qty = max(1, int(qty * size_mult))

        # 8. Hedge Manager
        def _hedge():
            from hedge_manager import get_hedge_manager
            bp = self.trader.get_buying_power()
            total_equity = bp + sum(p.market_value for p in self.trader.get_positions())
            hm = get_hedge_manager(total_equity)
            hedge_rec = hm.check_hedge_needed(self.trader.get_positions())
            if hedge_rec:
                logger.info("  -> hedge_manager: {}", hedge_rec)
        self._safe_import("hedge_manager", _hedge)

        # ??SELL SAFETY CHECK: Verify actual KIS position qty before selling
        # Prevents '?????????? (order qty > available qty) errors
        if action == "SELL":
            try:
                actual_positions = self.trader.get_positions()
                actual_qty = next((p.quantity for p in actual_positions if p.symbol == symbol), 0)
                if actual_qty == 0:
                    logger.warning("?  SELL CANCELLED: {} not found in KIS account (phantom position). Removing from strategy.", symbol)
                    self.strategy.remove_position(symbol)
                    return
                if qty > actual_qty:
                    logger.warning("?  SELL QTY CAPPED: {} requested {} but KIS only holds {}. Selling {}.",
                                   symbol, qty, actual_qty, actual_qty)
                    qty = actual_qty
            except Exception as e:
                logger.warning("Could not verify KIS position for {}: {}", symbol, e)

        # DRY RUN gate
        if self.is_dry_run:
            logger.info("[DRY RUN] {} {} x {} @ ${:.2f} ({})", action, symbol, qty, price, reason)
            if self._freq_controller:
                self._freq_controller.record_trade(symbol=symbol, is_entry=(action == "BUY"))
            return

        # 9. Smart Order Execution
        try:
            from smart_order import get_smart_executor, OrderStatus, OrderType
            executor = get_smart_executor(self.trader)
            
            # [v1.1.8] Refresh price right before execution
            # Scan→analyze→execute can take minutes, stale price = missed fill
            if action == "BUY":
                try:
                    fresh_price = self.trader.get_price(symbol)
                    if fresh_price and fresh_price > 0:
                        if abs(fresh_price - price) / price > 0.005:  # >0.5% drift
                            logger.info("Price refresh for {}: ${:.2f} -> ${:.2f} ({:+.2%})",
                                       symbol, price, fresh_price, (fresh_price-price)/price)
                        price = fresh_price
                except Exception:
                    pass  # Use original price if refresh fails
            
            order = executor.execute(symbol, action, qty, price)
            
            if order.status != OrderStatus.REJECTED:
                logger.info("🎯 Trade Executed: {} {} x {} via smart_order ({})", 
                           action, symbol, qty, getattr(order.order_type, 'value', str(order.order_type)))
                
                if action == "SELL":
                    self._recently_sold[symbol] = datetime.now()
                    try:
                        from post_exit_tracker import get_post_exit_tracker
                        get_post_exit_tracker().sync_recent_sells_from_trades_db()
                    except Exception as _pet_err:
                        logger.debug("PostExitTracker sync error: {}", _pet_err)
                
                # --- BROKER EXECUTION SENTINEL & RECONCILIATION ---
                # Double-check live broker positions: if action is SELL and position decreased/cleared,
                # or action is BUY and position appeared, then the trade WAS FILLED on broker!
                try:
                    live_broker_pos = {p.symbol: p.quantity for p in self.trader.get_positions()}
                    if action == "SELL":
                        if symbol not in live_broker_pos or live_broker_pos[symbol] < qty:
                            if order.status != OrderStatus.FILLED:
                                logger.info("🛡️ [BROKER_SENTINEL] SELL for {} verified filled on broker (remaining qty: {}). Upgrading status to FILLED.",
                                            symbol, live_broker_pos.get(symbol, 0))
                                order.status = OrderStatus.FILLED
                                order.filled_quantity = qty
                                order.avg_fill_price = order.avg_fill_price or price
                    elif action == "BUY":
                        if symbol in live_broker_pos and live_broker_pos[symbol] >= qty:
                            if order.status != OrderStatus.FILLED:
                                logger.info("🛡️ [BROKER_SENTINEL] BUY for {} verified filled on broker (held qty: {}). Upgrading status to FILLED.",
                                            symbol, live_broker_pos[symbol])
                                order.status = OrderStatus.FILLED
                                order.filled_quantity = qty
                                order.avg_fill_price = order.avg_fill_price or price
                except Exception as _bs_err:
                    logger.debug("Broker sentinel check skipped: {}", _bs_err)

                # Send Trade Notification
                try:
                    from notification import get_notifier
                    notifier = get_notifier()
                    # Send trade receipt for valid orders (FILLED, PARTIAL, PENDING, PLACED, SUBMITTED)
                    is_valid_order = order.status not in [OrderStatus.REJECTED, OrderStatus.FAILED, OrderStatus.CANCELLED]
                    if is_valid_order:
                        fill_qty = order.filled_quantity if order.filled_quantity > 0 else qty
                        fill_px = order.avg_fill_price or price
                        if action == "BUY":
                            try:
                                from telegram_receipt import TelegramReceiptGenerator
                                sb = getattr(self.strategy, '_last_score_breakdown', {}).get(symbol, None)
                                q_score = getattr(self.strategy, '_last_scores', {}).get(symbol, 100)
                                atr_val = self.strategy.get_current_atr(symbol) if hasattr(self.strategy, 'get_current_atr') else 0.0
                                sl_calc = fill_px - (atr_val * 1.5) if atr_val > 0 else fill_px * 0.95
                                macro_name = getattr(self, '_current_regime', 'RISK_ON')
                                receipt_msg = TelegramReceiptGenerator.format_buy_receipt(
                                    symbol=symbol,
                                    quantity=fill_qty,
                                    price=fill_px,
                                    setup=reason,
                                    score=q_score,
                                    sl_price=sl_calc,
                                    atr=atr_val,
                                    score_breakdown=sb,
                                    macro_regime=macro_name
                                )
                                notifier.send(receipt_msg)
                            except Exception as _tr_err:
                                logger.warning("Telegram BUY receipt fallback: {}", _tr_err)
                                notifier.trade_entry(symbol, fill_qty, fill_px, reason)
                        else:
                            entry_p = 0.0
                            if symbol in self.strategy._positions:
                                entry_p = getattr(self.strategy._positions[symbol], 'entry_price', 0.0)
                            elif hasattr(self, '_last_entry_prices') and symbol in self._last_entry_prices:
                                entry_p = self._last_entry_prices[symbol]
                            else:
                                entry_p = fill_px
                            pnl_pct_val = ((fill_px - entry_p) / entry_p) if entry_p > 0 else 0.0
                            try:
                                from telegram_receipt import TelegramReceiptGenerator
                                receipt_msg = TelegramReceiptGenerator.format_sell_receipt(
                                    symbol=symbol,
                                    quantity=fill_qty,
                                    entry_price=entry_p,
                                    exit_price=fill_px,
                                    reason=reason
                                )
                                notifier.send(receipt_msg)
                            except Exception as _tr_err:
                                logger.warning("Telegram SELL receipt error, using fallback: {}", _tr_err)
                                notifier.trade_exit(symbol, fill_qty, fill_px, pnl_pct_val, reason)
                    else:
                        logger.info("Trade alert suppressed for {}: order status={}",
                                   symbol, getattr(order.status, 'value', str(order.status)))
                except Exception as ne:
                    logger.error("Trade notification error for {}: {}", symbol, ne)

                
                # Record in frequency controller
                if self._freq_controller:
                    self._freq_controller.record_trade(symbol=symbol, is_entry=(action == "BUY"))
                
                # Increment daily trade counter
                self._daily_trade_count += 1
                
                # Record execution quality
                if self._exec_tracker:
                    self._exec_tracker.record(symbol, price, getattr(order, 'avg_fill_price', price),
                                             getattr(order.order_type, 'value', "LIMIT"))
                
                # [QUANT UPGRADE: PARTIAL FILL & REAL EXECUTION PRICE ACCOUNTING]
                fill_qty = getattr(order, 'filled_quantity', 0)
                if fill_qty <= 0 and order.status == OrderStatus.FILLED:
                    fill_qty = qty
                fill_price = getattr(order, 'avg_fill_price', 0.0) or price

                if fill_qty > 0:
                    if action == "BUY":
                        atr = self.strategy.get_current_atr(symbol)
                        self.strategy.add_position(symbol, fill_price, fill_qty, atr)
                        try:
                            score = getattr(self.strategy, '_last_scores', {}).get(symbol, 80)
                            self.db.record_entry(symbol, fill_qty, fill_price, self.state.current_regime, quant_score=score)
                        except Exception as db_err:
                            logger.error("Failed to record entry in DB for {}: {}", symbol, db_err)
                            
                        try:
                            from trade_error_notebook import TradeErrorNotebook
                            sb = getattr(self.strategy, '_last_score_breakdown', {}).get(symbol, {})
                            score = getattr(self.strategy, '_last_scores', {}).get(symbol, 80)
                            TradeErrorNotebook().record_entry_detail(symbol, fill_qty, fill_price, score, sb, self.state.current_regime, reason=reason)
                        except Exception as nb_err:
                            logger.debug("TradeErrorNotebook entry logging skipped: {}", nb_err)
                        
                        # [RiskManager Sync] Track new position in RiskManager
                        try:
                            bp = self.trader.get_buying_power()
                            actual_positions = self.trader.get_positions()
                            total_portfolio = bp + sum(p.quantity * p.current_price for p in actual_positions)
                            exposure_pct = (fill_qty * fill_price) / total_portfolio if total_portfolio > 0 else 0
                            self.rm.add_position(symbol, fill_price, fill_qty, exposure_pct)
                            logger.info("[QUANT_RISK] Real-time position added to RiskManager: {} (exp={:.1%})", symbol, exposure_pct)
                        except Exception as rm_err:
                            logger.error("[QUANT_RISK] Failed to sync RiskManager for entry: {}", rm_err)
                    else:
                        # Get actual entry price before removing position to calculate PNL correctly
                        entry_price = fill_price  # fallback
                        mfe_pct = 0.0
                        mae_pct = 0.0
                        holding_minutes = 0.0
                        if symbol in self.strategy._positions:
                            pos = self.strategy._positions[symbol]
                            entry_price = pos.entry_price
                            if pos.entry_price > 0:
                                high_p = max(getattr(pos, 'high_since_entry', pos.entry_price), fill_price)
                                low_p = min(getattr(pos, 'low_since_entry', pos.entry_price), fill_price)
                                mfe_pct = (high_p - pos.entry_price) / pos.entry_price
                                mae_pct = (low_p - pos.entry_price) / pos.entry_price
                            if pos.entry_time:
                                holding_minutes = (datetime.now() - pos.entry_time).total_seconds() / 60.0
                            
                            # Handle partial sells properly without losing entry tracking
                            if fill_qty < pos.quantity:
                                pos.quantity -= fill_qty
                                logger.info("Partial sell: {} remaining {} -> {}", symbol, pos.quantity + fill_qty, pos.quantity)
                            else:
                                self.strategy.remove_position(symbol)
                                try:
                                    self.rm.remove_position(symbol)
                                    logger.info("[QUANT_RISK] Real-time position removed from RiskManager: {}", symbol)
                                except Exception as rm_err:
                                    logger.error("[QUANT_RISK] Failed to remove from RiskManager: {}", rm_err)
                        
                        try:
                            self.db.record_exit(symbol, fill_qty, fill_price, entry_price, reason,
                                                mfe_pct=mfe_pct, mae_pct=mae_pct, holding_minutes=holding_minutes)
                        except Exception as db_err:
                            logger.error("Failed to record exit in DB for {}: {}", symbol, db_err)
                        
                        try:
                            from trade_error_notebook import TradeErrorNotebook
                            _pnl = (fill_price - entry_price) * fill_qty
                            _pnl_pct = (_pnl / (entry_price * fill_qty)) if (entry_price * fill_qty) > 0 else 0.0
                            TradeErrorNotebook().record_exit_detail(symbol, fill_qty, fill_price, _pnl, _pnl_pct, reason)
                        except Exception as nb_err:
                            logger.debug("TradeErrorNotebook exit logging skipped: {}", nb_err)
                        
                        # [RiskManager Sync] Record realized trade results in RiskManager Daily & Weekly Stats
                        try:
                            _realized_pnl = (fill_price - entry_price) * fill_qty
                            self.rm.record_trade(_realized_pnl, _realized_pnl >= 0)
                            logger.info("[QUANT_RISK] Realized trade recorded in RiskManager: PnL=${:+.2f}", _realized_pnl)
                        except Exception as rm_err:
                            logger.error("[QUANT_RISK] Failed to record trade in RiskManager: {}", rm_err)
                        # ============================================================
                        #      strategy._consecutive_losses_today 
                        # ============================================================
                        try:
                            _realized_pnl = (price - entry_price) * qty
                            if _realized_pnl < 0:
                                _cur = getattr(self.strategy, '_consecutive_losses_today', 0)
                                self.strategy._consecutive_losses_today = _cur + 1
                                logger.warning("Loss recorded! Consecutive losses today: {}", 
                                               self.strategy._consecutive_losses_today)
                            else:
                                self.strategy._consecutive_losses_today = 0  # Reset
                        except Exception as pnl_err:
                            logger.debug("Failed to update consecutive losses: {}", pnl_err)
                else:
                    logger.warning("⚠️ Trade status for {} is {} (not FILLED). Skipping local database & portfolio updates.", symbol, order.status.value)
                    
                    # Add to same-day cooldown blacklist
                    if not hasattr(self, '_sold_today'):
                        self._sold_today = set()
                    self._sold_today.add(symbol)
                    logger.info("Added {} to same-day cooldown blacklist.", symbol)
            else:
                reject_reason = order.reason if hasattr(order, 'reason') else "unknown"
                logger.warning("??Order REJECTED for {} {}: {}", action, symbol, reject_reason)
                # If KIS permanently doesn't know this symbol, evict from universe
                if reject_reason in ("KIS_SYMBOL_NOT_FOUND", "KIS_BLACKLISTED"):
                    for attr in ('target_universe', 'screened_symbols'):
                        lst = getattr(self.state, attr, None)
                        if isinstance(lst, list) and symbol in lst:
                            lst.remove(symbol)
                    logger.info("Evicted {} from universe (KIS: symbol not found)", symbol)
        except Exception as e:
            logger.error("Execution failed for {} {}: {}", action, symbol, e)
                
    # ==========================================
    # PHASE 6: POST-MARKET ANALYTICS
    # ==========================================
    def phase_6_post_market(self):
        """Run 10+ daily evaluation, optimization, and reporting modules"""
        # Guard: Phase 6 Post-Market should NEVER run while the regular market is active!
        try:
            from scheduler import TradingScheduler
            _sch = TradingScheduler()
            if _sch.is_market_open():
                logger.warning("🚫 [PHASE 6 BLOCKED] Market is currently OPEN! Suppressing post-market settlement & reports.")
                return
        except Exception as _sch_err:
            logger.debug("Scheduler check in phase 6: {}", _sch_err)

        logger.info("=" * 60)
        logger.info("[PHASE 6] Running Post-Market Analytics (10 modules)")
        logger.info("=" * 60)
        
        # 1. Performance Diagnosis
        def _diag():
            from performance_diagnosis import get_diagnosis
            diag = get_diagnosis()
            result = diag.run_diagnosis()
            logger.info("  -> performance_diagnosis.py: {}", result.get('summary', 'done'))
        self._safe_import("performance_diagnosis", _diag)
        
        # 2. Winrate Optimizer
        def _winrate():
            from winrate_optimizer import get_winrate_optimizer
            wo = get_winrate_optimizer()
            wo.optimize()
            logger.info("  -> winrate_optimizer.py updated")
        self._safe_import("winrate_optimizer", _winrate)
        
        # 3. Performance Attribution
        def _attrib():
            from performance_attribution import get_attribution
            pa = get_attribution()
            result = pa.analyze()
            logger.info("  -> performance_attribution.py: {}", result.get('summary', 'done'))
        self._safe_import("performance_attribution", _attrib)
            
        # 4. Auto Compound
        def _compound():
            from auto_compound import update_compound_tier
            update_compound_tier(self.trader.get_buying_power())
            logger.info("  -> auto_compound.py updated growth tiers")
        self._safe_import("auto_compound", _compound)
        
        # 5. Dynamic Scaling
        def _scale():
            from dynamic_scaling import get_scaler
            bp = self.trader.get_buying_power()
            scaler = get_scaler(bp)
            logger.info("  -> dynamic_scaling.py: tier={}", scaler.get_tier() if hasattr(scaler, 'get_tier') else 'N/A')
        self._safe_import("dynamic_scaling", _scale)
            
        # 6. Auto Tuner +   ( )
        def _tuner():
            from auto_tuner_new import run_auto_tune
            threading.Thread(target=run_auto_tune, daemon=True, name="AutoTuner").start()
            logger.info("  -> auto_tuner_new.py: AI    ")
        self._safe_import("auto_tuner", _tuner)
        
        # 7. Execution Quality Summary
        if self._exec_tracker:
            try:
                stats = self._exec_tracker.get_stats()
                logger.info("  -> execution_tracker.py: avg slip {:.2f}%, best hour {}",
                           stats.avg_slippage_pct, stats.best_time_window)
            except Exception as err:
                logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
        
        # 8. Trade Journal      ( API )
        def _journal():
            from trade_journal import get_trade_journal
            tj = get_trade_journal()
            # generate_daily_entry()   get_stats()  
            stats = tj.get_stats() if hasattr(tj, 'get_stats') else {}
            recent = tj.get_recent(limit=5) if hasattr(tj, 'get_recent') else []
            logger.info("  -> trade_journal.py: today stats={}, recent={} trades", 
                        stats, len(recent) if recent else 0)
        self._safe_import("trade_journal", _journal)
            
        # 9. Reporter / Notification & Daily Settlement Card
        def _report():
            from reporter import get_reporter
            rpt = get_reporter()
            rpt.send_daily_summary()
            logger.info("  -> reporter.py pushed daily summary")
            rpt.send_weekly_report()

            # [NEW SOTA QUANT MODULE 17: DAILY SETTLEMENT TELEGRAM CARD & TAX CSV]
            try:
                from database import get_db
                from scheduler import TradingScheduler
                _td = TradingScheduler().now_est().date()
                _db = get_db()
                if _db.claim_report_sending_lock("DAILY_SETTLEMENT", _td):
                    from daily_settlement_reporter import DailySettlementReporter
                    from notification import get_notifier
                    ds_rep = DailySettlementReporter()
                    rep_data = ds_rep.generate_daily_report()
                    if rep_data.get('telegram_msg'):
                        get_notifier().send_message(rep_data['telegram_msg'])
                    ds_rep.export_tax_csv()
                    logger.info("📄 [DAILY_SETTLEMENT] Daily settlement report sent for {}", _td)
                else:
                    logger.info("📄 [DAILY_SETTLEMENT] Report already claimed/sent today ({}). Skipping duplicate.", _td)
            except Exception as _ds_err:
                logger.debug("Daily settlement reporter error: {}", _ds_err)

            # [월스트리트 AI 퀀트 일일 장 마감 성적표 자동 발송]
            try:
                from database import get_db
                from scheduler import TradingScheduler
                _td = TradingScheduler().now_est().date()
                _db = get_db()
                if _db.claim_report_sending_lock("DAILY_QUANT_CARD", _td):
                    from daily_quant_report import DailyQuantReportCard
                    DailyQuantReportCard().generate_and_send_report(self.trader)
                    logger.info("🏆 [DAILY_QUANT_CARD] Quant report card sent for {}", _td)
                else:
                    logger.info("🏆 [DAILY_QUANT_CARD] Report already claimed/sent today ({}). Skipping duplicate.", _td)
            except Exception as _dqr_err:
                logger.debug("DailyQuantReportCard error: {}", _dqr_err)

            # [AUTO EXECUTIVE AI REPORT: Friday after market close (>= 16:00 EST) or Saturday delivery]
            # [AUTO EXECUTIVE AI REPORT: Friday after market close (>= 16:00 EST) or Saturday delivery]
            from scheduler import TradingScheduler
            _sch = TradingScheduler()
            _est_now = _sch.now_est()
            is_post_friday = (_est_now.weekday() == 4 and _est_now.time() >= _sch.MARKET_CLOSE) or (_est_now.weekday() == 5)
            if is_post_friday:
                try:
                    from weekly_ai_report_generator import WeeklyAIReportGenerator
                    WeeklyAIReportGenerator().send_weekly_report()
                    logger.info("📜 [AUTO_WEEKLY_AI_REPORT] Automatically processed weekly AI investor letter for Telegram.")
                except Exception as _war_err:
                    logger.debug("Auto weekly report error: {}", _war_err)

            # [NEW SOTA QUANT MODULE 18: DB INTEGRITY & 7-DAY ROTATING BACKUP]
            try:
                from db_maintenance_guard import DBMaintenanceGuard
                DBMaintenanceGuard().run_daily_maintenance()
            except Exception as _dbm_err:
                logger.debug("DB maintenance guard error: {}", _dbm_err)
        self._safe_import("reporter", _report)
        
        # 10. ML Predictor (background training)
        def _ml():
            from ml_predictor import get_ml_predictor
            ml = get_ml_predictor()
            threading.Thread(target=ml.retrain, daemon=True).start()
            logger.info("  -> ml_predictor.py retraining in background")
        self._safe_import("ml_predictor", _ml)

        logger.info("Phase 6 Complete.")

    def _run_weekly_macro_tuning(self):
        """Runs post-mortem resolution on unresolved macro decisions and auto-tunes news sensitivity multiplier."""
        logger.info("⚙️ Starting Weekly Autonomous Macro Feedback & Self-Tuning...")
        
        # 1. Resolve pending feedbacks
        try:
            unresolved = self.db.get_unresolved_macro_feedbacks()
            logger.info("Found {} unresolved macro feedbacks.", len(unresolved))
        except Exception as e:
            logger.error("Failed to fetch unresolved feedbacks: {}", e)
            return
        
        import yfinance as yf
        resolved_count = 0
        for f in unresolved:
            f_id = f["id"]
            created_at_str = f["created_at"]
            try:
                if isinstance(created_at_str, str):
                    created_at = datetime.strptime(created_at_str.split(".")[0], "%Y-%m-%d %H:%M:%S")
                else:
                    created_at = created_at_str
            except Exception as pe:
                logger.warning("Failed to parse created_at for feedback {}: {}", f_id, pe)
                continue
                
            target_date = created_at + timedelta(days=3)
            spy_exit_price = None
            start_str = target_date.strftime("%Y-%m-%d")
            try:
                end_str = (target_date + timedelta(days=4)).strftime("%Y-%m-%d")
                df = yf.download("SPY", start=start_str, end=end_str, progress=False)
                if not df.empty:
                    if "Close" in df.columns:
                        spy_exit_price = float(df["Close"].iloc[0])
            except Exception as yf_err:
                logger.warning("yfinance fetch failed for date {}: {}", start_str, yf_err)
                
            if spy_exit_price is None:
                logger.warning("Could not retrieve SPY price for date {}. Skipping resolution for feedback {}.", start_str, f_id)
                continue
                
            spy_entry_price = f.get("spy_entry_price")
            if not spy_entry_price or spy_entry_price <= 0:
                accuracy = "UNKNOWN"
                price_change = 0
            else:
                price_change = (spy_exit_price - spy_entry_price) / spy_entry_price
                if price_change <= 0.005:
                    accuracy = "CORRECT"
                else:
                    accuracy = "FALSE_POSITIVE"
                    
            try:
                self.db.resolve_macro_feedback(f_id, spy_exit_price, accuracy)
                logger.info("Resolved feedback {}: Entry={}, Exit={}, Change={:.2%}, Outcome={}",
                            f_id, spy_entry_price, spy_exit_price, price_change, accuracy)
                resolved_count += 1
            except Exception as res_err:
                logger.error("Failed to update feedback resolution in DB: {}", res_err)
                
        logger.info("Resolution complete. Resolved {} cases.", resolved_count)
        
        # 2. Sensitivity Auto-Tuning
        try:
            recent = self.db.get_recent_resolved_feedbacks(days=30)
        except Exception as e:
            logger.error("Failed to get recent resolved feedbacks: {}", e)
            return

        if not recent:
            logger.info("No resolved feedback data within the last 30 days. Skipping sensitivity tuning.")
            return
            
        total = len(recent)
        correct_count = sum(1 for r in recent if r["accuracy"] == "CORRECT")
        fp_count = sum(1 for r in recent if r["accuracy"] == "FALSE_POSITIVE")
        
        correct_rate = correct_count / total
        fp_rate = fp_count / total
        
        import json
        import os
        config_path = os.path.join(os.path.dirname(__file__), "macro_config.json")
        current_multiplier = 1.0
        if os.path.exists(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f_cfg:
                    cfg = json.load(f_cfg)
                    current_multiplier = cfg.get("news_sensitivity_multiplier", 1.0)
            except Exception as cfg_err:
                logger.warning("Failed to read macro_config.json: {}", cfg_err)
                
        new_multiplier = current_multiplier
        if fp_rate > 0.6:
            new_multiplier = current_multiplier * 0.85
        elif correct_rate > 0.8:
            new_multiplier = current_multiplier * 1.15
            
        new_multiplier = max(0.5, min(2.0, new_multiplier))
        
        try:
            with open(config_path, "w", encoding="utf-8") as f_cfg:
                json.dump({"news_sensitivity_multiplier": new_multiplier}, f_cfg, indent=4)
            logger.info("Auto-tuned news sensitivity multiplier: {:.4f} -> {:.4f} (Correct: {:.1%}, FP: {:.1%})",
                        current_multiplier, new_multiplier, correct_rate, fp_rate)
        except Exception as save_err:
            logger.error("Failed to save auto-tuned multiplier to macro_config.json: {}", save_err)
            
        try:
            from watchdog import send_tg
            msg = (
                f"⚙️ <b>매크로 감도 자가 튜닝 리포트</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"• 분석 대상 (최근 30일): {total}건\n"
                f"• 방어 성공 (CORRECT): {correct_count}건 ({correct_rate:.1%})\n"
                f"• 오작동 방어 (FALSE_POSITIVE): {fp_count}건 ({fp_rate:.1%})\n"
                f"• 감도 승수 조정: {current_multiplier:.4f} ➔ <b>{new_multiplier:.4f}</b>"
            )
            send_tg(msg)
        except Exception as tg_err:
            logger.debug("Failed to send tuning TG alert: {}", tg_err)

    # ==========================================
    # 24/7 AUTONOMOUS MAIN LOOP
    # ==========================================
    def run_lifecycle(self):
        """
        Full autonomous 24/7 loop for Oracle Cloud.
        
        During market hours: runs Phase 4 signal loop
        Outside market hours: sleeps, re-evaluates macro every 4h
        Daily: runs Phase 6 post-market analytics
        """
        from scheduler import TradingScheduler
        scheduler = TradingScheduler()
        
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        # PHASE 1: Boot (once)
        self.phase_1_boot_infrastructure()
        
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        # PHASE 2: Initial macro evaluation
        self.phase_2_macro_evaluation()
        
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass

        # PHASE 3: Initial screen
        self.phase_3_run_screener()
        
        try:
            from self_healing_watchdog import touch_heartbeat
            touch_heartbeat()
        except Exception:
            pass
        
        # Load composite signal engine
        from composite_signal import get_composite_engine
        engine = get_composite_engine()
        
        # Log auto-discovered module count
        try:
            from base_adapters import get_available_adapters
            adapters = get_available_adapters()
            logger.info("Composite Signal Engine: {} analysis adapters loaded", len(adapters))
        except Exception as err:
            logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
        
        logger.info("=" * 60)
        logger.info("?? ENTERING 24/7 AUTONOMOUS TRADING LOOP")
        logger.info("=" * 60)
        
        scan_interval = self._freq_controller.get_scan_interval() * 60 if self._freq_controller else 60
        init_est = scheduler.now_est()
        # If bot starts up BEFORE regular market open (00:00 - 09:30 EST), regular session hasn't traded yet today.
        # Set ran_post_market_today = True to prevent false EOD triggers on pre-market startup.
        was_open_today = scheduler.is_market_open()
        ran_post_market_today = (init_est.time() < scheduler.MARKET_OPEN)
        was_closed = not scheduler.is_market_open()  # Avoid duplicate back-to-back scan if already open on boot
        
        try:
            while True:
                # ── HEARTBEAT SENTINEL (Stalling & Deadlock Protection) ──
                try:
                    with open("/tmp/kis_orchestrator_heartbeat", "w") as _hbf:
                        _hbf.write(f"{time.time()},{datetime.now().isoformat()}\n")
                except Exception:
                    pass

                # ── DYNAMIC PARAMETER RELOAD ──────────────────────────
                # Auto-Tuner .env 반영 (무중단 핫리로드)
                try:
                    import sys as _sys
                    from dotenv import load_dotenv
                    import importlib
                    load_dotenv(override=True)
                    if 'config' in _sys.modules:
                        importlib.reload(_sys.modules['config'])
                except Exception as e:
                    logger.debug("⚠️ [orchestrator.py] Dynamic config reload error: {}", e)
                
                now = datetime.now()
                
                # Check and recover emergency state if active
                try:
                    if hasattr(self, '_emergency') and self._emergency:
                        self._emergency.check_recovery()
                except Exception as erec:
                    logger.debug("Emergency recovery check failed: {}", erec)
                
                # ✦ 24/7 무중단 자동 패치 체크 (4시간 주기 원격 전략 자동 업데이트 동기화 및 자체 재기동)
                try:
                    if not hasattr(self, '_last_update_check') or (now - self._last_update_check).total_seconds() > 14400:
                        self._last_update_check = now
                        import updater
                        if updater.check_and_update():
                            logger.warning("🔄 [24/7 무중단 패치] 최신 전략 패치가 완료되었습니다. 봇을 즉시 자체 재기동합니다!")
                            import sys
                            import os
                            python_exe = sys.executable if sys.executable else "python3"
                            os.execvp(python_exe, ['python', 'main.py'] + sys.argv[1:])
                except Exception as ue:
                    logger.debug("24/7 무중단 업데이트 스킵: {}", ue)
                
                # ✦ 매주 일요일 자율 피드백 루프 및 자가 튜닝 스케줄러 (일요일에 1주 1회 실행)
                if now.weekday() == 6:  # Sunday
                    if not hasattr(self, '_last_weekly_tuning_date') or self._last_weekly_tuning_date != now.date():
                        self._last_weekly_tuning_date = now.date()
                        try:
                            self._run_weekly_tuning()
                        except Exception as te:
                            logger.error("Error during weekly tuning: {}", te)
                
                is_open = scheduler.is_market_open()
                
                # Health Check for fatal data errors
                try:
                    from health_monitor import get_health_monitor
                    status = get_health_monitor().check_health()
                    if status.errors_24h > 50:
                        if not hasattr(self, "_last_error_alert") or (now - self._last_error_alert).total_seconds() > 3600:
                            from notification import get_notifier
                            get_notifier().send_message(f"\u26A0 <b>\ud5ec\uc2a4\ucf00\uc5b4 \uacbd\uace0</b>\n\uc9c0\ub09c 24\uc2dc\uac04 \ub3d9\uc548 {status.errors_24h}\uac74 \uc774\uc0c1 \ubc1c\uc0dd. \uc815\ubc00\uc810\uac80 \uc694\ub9dd")
                            self._last_error_alert = now
                except Exception as e:
                    logger.debug("Health check alert failed: {}", e)
                

                if is_open:
                    was_open_today = True
                    ran_post_market_today = False  # Reset so it fires when market closes today!
                    # Market just opened -- force immediate macro + screener refresh
                    if was_closed:
                        logger.info("? Market OPEN detected! Running fresh macro + screener...")
                        self.state.max_exposure_pct = 1.0
                        self.phase_2_macro_evaluation()
                        self.phase_3_run_screener()
                        was_closed = False
                    
                    ran_post_market_today = False
                    
                    # EMERGENCY MACRO: Check VIX/SPY for sudden shocks every cycle
                    try:
                        spy_price = self.trader.get_price("SPY")
                        if spy_price > 0:
                            if not hasattr(self, '_spy_open'):
                                self._spy_open = spy_price
                            spy_change = (spy_price - self._spy_open) / self._spy_open
                            if spy_change < -0.02:  # SPY dropped >2% intraday
                                logger.warning("? EMERGENCY: SPY down {:.1%} intraday! Re-evaluating macro...", spy_change)
                                self.state.max_exposure_pct = 1.0
                                self.phase_2_macro_evaluation()
                                self._spy_open = spy_price  # Reset to avoid repeat triggers
                    except Exception as err:
                        logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
                    
                    # Refresh macro every 4 hours
                    if (self.state.last_macro_refresh is None or 
                        (now - self.state.last_macro_refresh) > timedelta(hours=4)):
                        self.state.max_exposure_pct = 1.0  # Reset before re-evaluation
                        self.phase_2_macro_evaluation()
                    
                    # Refresh screener every 15 minutes for rapid dynamic rotation
                    if (self.state.last_screen_refresh is None or 
                        (now - self.state.last_screen_refresh) > timedelta(minutes=15)):
                        self.phase_3_run_screener()
                    
                    # PHASE 4: Signal loop iteration
                    # Ensure internal position state is synced with API before processing
                    try:
                        self.strategy.sync_positions(self.trader.get_positions())
                    except Exception as se:
                        logger.error("Periodic position sync failed: {}", se)

                    self._run_phase_4_cycle(engine)
                    
                    # ✦ PHASE 6: Position Rebalancing & Scale-up
                    try:
                        if not hasattr(self, '_last_rebalance_time') or (now - self._last_rebalance_time).total_seconds() > 900:
                            self._last_rebalance_time = now
                            self.phase_6_rebalance_underallocated_positions()
                    except Exception as re_err:
                        logger.error("Periodic rebalancing failed: {}", re_err)
                    
                    #  Phase 4.5: FAST EXIT LOOP 
                    # Instead of sleeping blindly for 10+ minutes (which causes 7% slippage on ),
                    # run a fast background loop that wakes up every 60s just to check stops/profits.
                    sleep_elapsed = 0
                    while sleep_elapsed < scan_interval:
                        try:
                            positions = self.strategy.get_all_positions()
                            if positions:
                                for sym, pos in list(positions.items()):
                                    curr_price = self.trader.get_price(sym)
                                    if curr_price > 0:
                                        exit_sig = self.strategy.check_exit(sym, curr_price)
                                        if exit_sig and exit_sig.action != "HOLD":
                                            logger.warning(" FAST EXIT TRIGGERED: {} ({})", sym, exit_sig.reason)
                                            if exit_sig.action == "SELL_HALF":
                                                if pos.quantity <= 1:
                                                    logger.info("🛡️ [FAST_EXIT] 1 share held for {}. Locking in profits and raising trailing stop.", sym)
                                                    self.strategy.mark_half_sold(sym)
                                                else:
                                                    sell_qty = max(1, pos.quantity // 2)
                                                    self.phase_5_execute_trade(sym, "SELL", sell_qty, exit_sig.price, exit_sig.reason)
                                                    self.strategy.mark_half_sold(sym)
                                            else:
                                                self.phase_5_execute_trade(sym, "SELL", pos.quantity, exit_sig.price, exit_sig.reason)
                                                self.strategy.remove_position(sym)
                        except Exception as e:
                            logger.debug("Fast exit loop error: {}", e)
                            
                        # Break out immediately if market closes during sleep
                        if not scheduler.is_market_open():
                            break
                            
                        try:
                            with open("/tmp/kis_orchestrator_heartbeat", "w") as _hbf:
                                _hbf.write(f"{time.time()},{datetime.now().isoformat()}\n")
                        except Exception:
                            pass
                        time.sleep(60)
                        sleep_elapsed += 60
                else:
                    was_closed = True  # Track for next open
                    # Market closed -- run post-market ONLY after trading or in official EOD window (16:00-17:30 EST)
                    now_est = scheduler.now_est()
                    from datetime import time as dt_time
                    is_eod_window = scheduler.is_trading_day() and (scheduler.MARKET_CLOSE <= now_est.time() <= dt_time(17, 30))
                    if not ran_post_market_today and (was_open_today or is_eod_window):
                        logger.info("🏁 Market CLOSE confirmed. Running Phase 6 EOD post-market settlement...")
                        self.phase_6_post_market()
                        ran_post_market_today = True
                        was_open_today = False
                    
                    # ── 24/7 EXTENDED-HOURS EMERGENCY STOP SENTINEL ──
                    # Automatically checks stop loss during Pre-market and After-hours every 60s
                    # and fires immediate limit exit orders if hard stop is breached (자동감시주문 연동)
                    if scheduler.is_premarket() or scheduler.is_afterhours():
                        try:
                            positions = self.strategy.get_all_positions()
                            if positions:
                                for sym, pos in list(positions.items()):
                                    curr_price = self.trader.get_price(sym)
                                    if curr_price > 0:
                                        exit_sig = self.strategy.check_exit(sym, curr_price)
                                        if exit_sig and exit_sig.action != "HOLD":
                                            # [DUAL-THRESHOLD EXTENDED HOURS GUARD with SPOOF/WICK FILTER]
                                            # 1. Catastrophic Emergency News Risk (Gemini AI detected) -> Immediate exit.
                                            # 2. Catastrophic Price Drawdown (<= -7.5%) -> Requires 2 consecutive cycles
                                            #    to filter out single-tick spoof/wick anomalies in thin pre-market/after-hours.
                                            # 3. Routine Stop Loss (-3.5% to -5.0%) -> DEFERRED to regular open for liquidity.
                                            reason_upper = exit_sig.reason.upper()
                                            is_news_catastrophic = any(k in reason_upper for k in ["CIRCUIT", "PANIC", "BLACK_SWAN", "CATASTROPHIC", "BANKRUPTCY", "CLASS ACTION"])
                                            is_price_catastrophic = (curr_price <= pos.entry_price * 0.925)

                                            if is_news_catastrophic:
                                                logger.warning("🚨 [EXTENDED-HOURS CATASTROPHIC NEWS STOP] {} news emergency ({}) @ ${:.2f}. Immediate exit.", sym, exit_sig.reason, curr_price)
                                                self.phase_5_execute_trade(sym, "SELL", pos.quantity, curr_price, f"EXTENDED_HOURS_CATASTROPHIC_STOP: {exit_sig.reason}")
                                                self.strategy.remove_position(sym)
                                            elif is_price_catastrophic:
                                                if not hasattr(self, "_ext_price_strikes"):
                                                    self._ext_price_strikes = {}
                                                strikes = self._ext_price_strikes.get(sym, 0) + 1
                                                self._ext_price_strikes[sym] = strikes
                                                if strikes >= 2:
                                                    logger.warning("🚨 [EXTENDED-HOURS CATASTROPHIC STOP CONFIRMED] {} dropped <= -7.5% across 2 cycles @ ${:.2f} ({}). Executing emergency exit.",
                                                                   sym, curr_price, exit_sig.reason)
                                                    self.phase_5_execute_trade(sym, "SELL", pos.quantity, curr_price, f"EXTENDED_HOURS_CATASTROPHIC_STOP: {exit_sig.reason}")
                                                    self.strategy.remove_position(sym)
                                                    self._ext_price_strikes.pop(sym, None)
                                                else:
                                                    pnl_pct_calc = ((curr_price - pos.entry_price) / pos.entry_price) * 100.0
                                                    logger.warning("⚠️ [EXTENDED-HOURS DROP DETECTED] {} @ ${:.2f} ({:.1f}%). Confirming on next cycle to filter thin pre-market anomaly...",
                                                                   sym, curr_price, pnl_pct_calc)
                                            else:
                                                if hasattr(self, "_ext_price_strikes") and sym in self._ext_price_strikes:
                                                    self._ext_price_strikes.pop(sym, None)
                                                logger.info("⏳ [EXTENDED_HOURS_DEFERRED] {} exit signal ({}) deferred to regular market open for institutional liquidity.",
                                                           sym, exit_sig.reason)
                        except Exception as eh_err:
                            logger.debug("Extended hours stop check error: {}", eh_err)

                    # Sleep 60s during extended hours, or 300s during deep overnight
                    sleep_sec = 60 if (scheduler.is_premarket() or scheduler.is_afterhours()) else 300
                    logger.debug("Market closed (Extended Check). Next loop in {}s", sleep_sec)
                    time.sleep(sleep_sec)
                    
        except KeyboardInterrupt:
            logger.info("Interrupted by shutdown/restart signal.")
            now_est = scheduler.now_est()
            from datetime import time as dt_time
            is_eod_window = scheduler.is_trading_day() and (scheduler.MARKET_CLOSE <= now_est.time() <= dt_time(17, 30))
            if is_eod_window and not scheduler.is_market_open():
                logger.info("Shutdown within EOD post-market window (16:00-17:30 EST). Running final Phase 6...")
                self.phase_6_post_market()
            else:
                logger.info("Shutdown outside EOD window (intraday / maintenance). Skipping Phase 6 post-market reports.")
            logger.info("Shutdown complete.")
        except Exception as e:
            logger.exception("FATAL ERROR in main loop")
            try:
                from notification import get_notifier
                get_notifier().send_message(f"\U0001F6A8 <b>\ud2b8\ub798\uc774\ub529\ubd07 \ube44\uc815\uc0c1 \uc885\ub8cc</b>\n\uc0ac\uc720: {str(e)[:100]}\nWatchdog\uc5d0 \uc758\ud574 \uc7ac\uc2dc\uc791 \uc2dc\ub3c4\ub429\ub2c8\ub2e4.")
            except Exception as err:
                logger.warning("⚠️ [orchestrator.py] Fallback triggered: {}", err)
            raise

    def _run_weekly_tuning(self):
        """매주 일요일 자율 피드백 루프 및 자가 튜닝을 실행합니다."""
        logger.info("⚙️ [Weekly Tuning] 시작합니다...")
        try:
            # 1. 7일간의 거래 성과 분석 및 통계 생성
            from database import get_database
            import pandas as pd
            import numpy as np
            
            db = get_database()
            with db._get_conn() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT symbol, price, quantity, exit_time, pnl, pnl_pct
                    FROM trades
                    WHERE side = 'SELL' AND exit_time >= datetime('now', '-7 days')
                """)
                rows = [dict(row) for row in cursor.fetchall()]
                
            if not rows:
                logger.info("⚙️ [Weekly Tuning] 최근 7일간 완료된 거래가 없어 튜닝을 스킵합니다.")
                return
                
            df = pd.DataFrame(rows)
            
            # 2. 성과 메트릭 계산
            total_trades = len(df)
            winning_trades = len(df[df['pnl'] > 0])
            win_rate = winning_trades / total_trades if total_trades > 0 else 0
            avg_profit_rate = df['pnl_pct'].mean()
            total_profit = df['pnl'].sum()
            
            logger.info("⚙️ [Weekly Tuning] 최근 7일 성과 요약: 거래수={}, 승률={:.1%}, 평균수익률={:.2%}, 총수익={:.0f}원", 
                        total_trades, win_rate, avg_profit_rate, total_profit)
            
            # 3. .env 파일의 파라미터 조정을 위한 의사결정
            from dotenv import load_dotenv
            import os
            
            load_dotenv(override=True)
            current_tp_mult = float(os.getenv('ATR_TP_MULT', '1.5'))
            
            new_tp_mult = current_tp_mult
            reason = ""
            
            if win_rate < 0.40:
                new_tp_mult = max(1.0, current_tp_mult - 0.2)
                reason = f"최근 7일 승률이 저조하여 ({win_rate:.1%}) ATR_TP_MULT를 {current_tp_mult}에서 {new_tp_mult:.1f}로 낮춰 익절 확률을 높립니다."
            elif win_rate > 0.65 and avg_profit_rate < 0.01:
                new_tp_mult = min(2.5, current_tp_mult + 0.2)
                reason = f"최근 7일 승률이 양호하여 ({win_rate:.1%}) ATR_TP_MULT를 {current_tp_mult}에서 {new_tp_mult:.1f}로 높여 수익 극대화를 시도합니다."
            
            if new_tp_mult != current_tp_mult:
                logger.warning("⚙️ [Weekly Tuning] Parameter Tuning Triggered: {}", reason)
                
                env_path = 'config.env' if os.path.exists('config.env') else '.env'
                if os.path.exists(env_path):
                    with open(env_path, 'r', encoding='utf-8') as f:
                        lines = f.readlines()
                    
                    updated = False
                    for i, line in enumerate(lines):
                        if line.strip().startswith('ATR_TP_MULT='):
                            lines[i] = f"ATR_TP_MULT={new_tp_mult:.1f}\n"
                            updated = True
                            break
                    
                    if not updated:
                        lines.append(f"\nATR_TP_MULT={new_tp_mult:.1f}\n")
                    
                    with open(env_path, 'w', encoding='utf-8') as f:
                        f.writelines(lines)
                        
                    logger.info("⚙️ [Weekly Tuning] {} 업데이트 완료.", env_path)
                    
                    try:
                        from notifier import get_notifier
                        msg = (
                            f"⚙️ <b>주간 자율 피드백 및 파라미터 자동 튜닝 리포트</b>\n\n"
                            f"• 기간: 최근 7일\n"
                            f"• 총 거래 횟수: {total_trades}회\n"
                            f"• 승률: {win_rate:.1%}\n"
                            f"• 평균 수익률: {avg_profit_rate:.2%}\n"
                            f"• 총 손익: <b>${total_profit:+,.2f}</b>\n\n"
                            f"🔧 <b>조정 내역:</b>\n"
                            f"• ATR_TP_MULT: {current_tp_mult} -> {new_tp_mult:.1f}\n"
                            f"• 사유: {reason}"
                        )
                        get_notifier().send(msg)
                    except Exception as ne:
                        logger.error("Failed to send weekly tuning notification: {}", ne)
                else:
                    logger.error("⚙️ [Weekly Tuning] 환경 설정 파일을 찾을 수 없습니다.")
            else:
                logger.info("⚙️ [Weekly Tuning] 파라미터 조정 조건에 부합하지 않아 기존 설정을 유지합니다.")
                try:
                    from notifier import get_notifier
                    msg = (
                        f"⚙️ <b>주간 자율 피드백 리포트 (유지)</b>\n\n"
                        f"• 기간: 최근 7일\n"
                        f"• 총 거래 횟수: {total_trades}회\n"
                        f"• 승률: {win_rate:.1%}\n"
                        f"• 평균 수익률: {avg_profit_rate:.2%}\n"
                        f"• 총 손익: <b>${total_profit:+,.2f}</b>\n\n"
                        f"🔧 현재 파라미터 설정(ATR_TP_MULT={current_tp_mult})을 유지합니다."
                    )
                    get_notifier().send(msg)
                except Exception as ne:
                    logger.error("Failed to send weekly tuning notification: {}", ne)
                    
        except Exception as e:
            logger.exception("⚙️ [Weekly Tuning] 실행 중 오류 발생")


