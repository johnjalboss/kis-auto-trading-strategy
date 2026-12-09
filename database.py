"""
Database Module - SQLite Trade History
=======================================
Persistent storage for trades, daily stats, and performance metrics.
Optimized for Oracle Cloud Free Tier (minimal disk usage).
"""

import os
import sqlite3
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import List, Optional, Dict
from dataclasses import dataclass
from contextlib import contextmanager
from loguru import logger


@dataclass
class TradeRecord:
    """Trade record for database"""
    id: Optional[int] = None
    symbol: str = ""
    side: str = ""  # BUY/SELL
    quantity: int = 0
    price: float = 0.0
    total: float = 0.0
    entry_time: datetime = None
    exit_time: datetime = None
    pnl: float = 0.0
    pnl_pct: float = 0.0
    reason: str = ""
    regime: str = ""
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    holding_minutes: float = 0.0
    spread_at_entry: float = 0.0


@dataclass
class DailyRecord:
    """Daily performance record"""
    date: date
    starting_balance: float
    ending_balance: float
    trades_count: int
    wins: int
    losses: int
    gross_pnl: float
    net_pnl: float
    max_drawdown: float
    regime: str


class TradeDatabase:
    """
    SQLite database for trade history
    
    Tables:
    - trades: Individual trade records
    - daily_stats: Daily performance summary
    - positions: Current open positions
    """
    
    DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trades.db")
    
    def __init__(self, db_path: str = None):
        self.db_path = db_path or self.DB_FILE
        self._init_db()
    
    @contextmanager
    def _get_conn(self):
        """Get database connection with auto-commit and 30s busy timeout (DELETE journal mode)"""
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000;")
            conn.execute("PRAGMA synchronous = FULL;")
            yield conn
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()
    
    def _init_db(self):
        """Initialize database tables"""
        with self._get_conn() as conn:
            # Use standard DELETE rollback journal instead of WAL to eliminate cross-process
            # -shm/-wal descriptor corruption across systemd daemons and cron jobs.
            try:
                conn.execute("PRAGMA journal_mode=DELETE;")
            except Exception as jm_err:
                logger.warning("Failed to set DELETE journal mode: {}", jm_err)
                
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    price REAL NOT NULL,
                    total REAL NOT NULL,
                    entry_time TIMESTAMP,
                    exit_time TIMESTAMP,
                    pnl REAL DEFAULT 0,
                    pnl_pct REAL DEFAULT 0,
                    reason TEXT,
                    regime TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                
                CREATE TABLE IF NOT EXISTS daily_stats (
                    date DATE PRIMARY KEY,
                    starting_balance REAL,
                    ending_balance REAL,
                    trades_count INTEGER DEFAULT 0,
                    wins INTEGER DEFAULT 0,
                    losses INTEGER DEFAULT 0,
                    gross_pnl REAL DEFAULT 0,
                    net_pnl REAL DEFAULT 0,
                    max_drawdown REAL DEFAULT 0,
                    regime TEXT
                );
                
                CREATE TABLE IF NOT EXISTS positions (
                    symbol TEXT PRIMARY KEY,
                    quantity INTEGER,
                    avg_price REAL,
                    entry_time TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    high_since_entry REAL DEFAULT 0.0,
                    stop_price REAL DEFAULT 0.0
                );
                
                CREATE TABLE IF NOT EXISTS sent_reports (
                    report_type TEXT NOT NULL,
                    report_date DATE NOT NULL,
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (report_type, report_date)
                );
                
                CREATE TABLE IF NOT EXISTS macro_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    risk_level TEXT NOT NULL,
                    penalty INTEGER NOT NULL,
                    reason TEXT,
                    resolved INTEGER DEFAULT 0,
                    spy_entry_price REAL,
                    spy_exit_price REAL,
                    accuracy TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    resolved_at TIMESTAMP
                );
                
                CREATE TABLE IF NOT EXISTS trade_details (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    price REAL NOT NULL,
                    pnl REAL DEFAULT 0,
                    pnl_pct REAL DEFAULT 0,
                    setup_reason TEXT,
                    regime TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(entry_time);
                CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
            """)
            
            # Migration for trades and trade_details tables
            try:
                t_cols = [x[1] for x in conn.execute("PRAGMA table_info(trades)").fetchall()]
                if "mfe_pct" not in t_cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN mfe_pct REAL DEFAULT 0.0")
                if "mae_pct" not in t_cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN mae_pct REAL DEFAULT 0.0")
                if "holding_minutes" not in t_cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN holding_minutes REAL DEFAULT 0.0")
                if "spread_at_entry" not in t_cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN spread_at_entry REAL DEFAULT 0.0")
                if "quant_score_at_entry" not in t_cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN quant_score_at_entry INTEGER DEFAULT 50")
            except Exception as _t_mig_err:
                logger.debug("trades schema migration: {}", _t_mig_err)

            # positions 테이블의 컬럼 호환성 및 트레일링 스탑 상태 컬럼 마이그레이션
            try:
                existing_cols = [x[1] for x in conn.execute("PRAGMA table_info(positions)").fetchall()]
                if "avg_price" not in existing_cols and "entry_price" in existing_cols:
                    conn.execute("ALTER TABLE positions ADD COLUMN avg_price REAL DEFAULT 0.0")
                    conn.execute("UPDATE positions SET avg_price = entry_price WHERE avg_price = 0.0 OR avg_price IS NULL")
                if "entry_price" not in existing_cols and "avg_price" in existing_cols:
                    conn.execute("ALTER TABLE positions ADD COLUMN entry_price REAL DEFAULT 0.0")
                    conn.execute("UPDATE positions SET entry_price = avg_price WHERE entry_price = 0.0 OR entry_price IS NULL")
                if "high_since_entry" not in existing_cols:
                    conn.execute("ALTER TABLE positions ADD COLUMN high_since_entry REAL DEFAULT 0.0")
                if "low_since_entry" not in existing_cols:
                    conn.execute("ALTER TABLE positions ADD COLUMN low_since_entry REAL DEFAULT 0.0")
                if "stop_price" not in existing_cols:
                    conn.execute("ALTER TABLE positions ADD COLUMN stop_price REAL DEFAULT 0.0")
            except Exception as e:
                logger.error("Failed to migrate positions table schema: {}", e)
                
        logger.debug("Database initialized: {}", self.db_path)
    
    # ==============================================
    # Trade Records
    # ==============================================
    
    def record_entry(self, symbol: str, quantity: int, price: float,
                    regime: str = "", spread_at_entry: float = 0.0, quant_score: int = 50) -> int:
        """Record trade entry with spread and initial quant score"""
        total = quantity * price
        with self._get_conn() as conn:
            cursor = conn.execute("""
                INSERT INTO trades (symbol, side, quantity, price, total, entry_time, regime, spread_at_entry, quant_score_at_entry)
                VALUES (?, 'BUY', ?, ?, ?, ?, ?, ?, ?)
            """, (symbol, quantity, price, total, datetime.now(), regime, spread_at_entry, quant_score))
            trade_id = cursor.lastrowid
            
            # Update positions with high and low tracking initialized
            conn.execute("""
                INSERT OR REPLACE INTO positions (symbol, quantity, avg_price, entry_price, entry_time, updated_at, high_since_entry, low_since_entry)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (symbol, quantity, price, price, datetime.now(), datetime.now(), price, price))
            
        logger.debug("Recorded entry: {} x {} @ ${:.2f} (Spread: {:.3f}%, Score: {})", symbol, quantity, price, spread_at_entry * 100, quant_score)
        return trade_id

    def update_position(self, symbol: str, quantity: int, avg_price: float):
        """Update or remove a position manually (for synchronization)"""
        with self._get_conn() as conn:
            if quantity <= 0:
                conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
                logger.debug("Removed position via update: {}", symbol)
            else:
                row = conn.execute("SELECT entry_time FROM positions WHERE symbol = ?", (symbol,)).fetchone()
                now_dt = datetime.now()
                if row and row[0] is not None:
                    conn.execute("""
                        UPDATE positions SET quantity = ?, avg_price = ?, entry_price = ?, updated_at = ?
                        WHERE symbol = ?
                    """, (quantity, avg_price, avg_price, now_dt, symbol))
                else:
                    # Recover original entry_time from latest recorded BUY if position row was missing
                    hist_row = conn.execute(
                        "SELECT COALESCE(entry_time, created_at) FROM trades WHERE symbol = ? AND side = 'BUY' ORDER BY id DESC LIMIT 1",
                        (symbol,)
                    ).fetchone()
                    orig_entry_dt = hist_row[0] if (hist_row and hist_row[0]) else now_dt
                    conn.execute("""
                        INSERT OR REPLACE INTO positions (symbol, quantity, avg_price, entry_price, entry_time, updated_at, high_since_entry, low_since_entry)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (symbol, quantity, avg_price, avg_price, orig_entry_dt, now_dt, avg_price, avg_price))
                logger.debug("Updated position via sync: {} x {} @ ${:.2f}", symbol, quantity, avg_price)
                
    def update_position_tracking(self, symbol: str, high_since_entry: float, stop_price: float, low_since_entry: float = None):
        """Update position tracking values (high_since_entry, low_since_entry, stop_price) to prevent state loss on restart"""
        with self._get_conn() as conn:
            if low_since_entry is not None and low_since_entry > 0:
                conn.execute("""
                    UPDATE positions 
                    SET high_since_entry = ?, low_since_entry = ?, stop_price = ?, updated_at = ?
                    WHERE symbol = ?
                """, (high_since_entry, low_since_entry, stop_price, datetime.now(), symbol))
            else:
                conn.execute("""
                    UPDATE positions 
                    SET high_since_entry = ?, stop_price = ?, updated_at = ?
                    WHERE symbol = ?
                """, (high_since_entry, stop_price, datetime.now(), symbol))
        logger.debug("Updated position tracking: {} (High: ${:.2f}, Low: ${:.2f}, Stop: ${:.2f})",
                     symbol, high_since_entry, low_since_entry or 0.0, stop_price)
    
    def record_exit(self, symbol: str, quantity: int, price: float,
                   entry_price: float, reason: str = "",
                   mfe_pct: float = 0.0, mae_pct: float = 0.0,
                   holding_minutes: float = 0.0) -> int:
        """Record trade exit with P&L, MFE, MAE, and holding minutes"""
        total = quantity * price
        pnl = (price - entry_price) * quantity
        pnl_pct = (price - entry_price) / entry_price if entry_price > 0 else 0
        
        with self._get_conn() as conn:
            cursor = conn.execute("""
                INSERT INTO trades (symbol, side, quantity, price, total, exit_time, pnl, pnl_pct, reason, mfe_pct, mae_pct, holding_minutes)
                VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (symbol, quantity, price, total, datetime.now(), pnl, pnl_pct, reason, mfe_pct, mae_pct, holding_minutes))
            trade_id = cursor.lastrowid
            
            # Check remaining quantity in positions table
            cur_pos = conn.execute("SELECT quantity FROM positions WHERE symbol = ?", (symbol,)).fetchone()
            if cur_pos and cur_pos[0] > quantity:
                rem_qty = cur_pos[0] - quantity
                conn.execute("UPDATE positions SET quantity = ?, updated_at = ? WHERE symbol = ?",
                             (rem_qty, datetime.now(), symbol))
                logger.info("Partial exit in DB: {} remaining {} -> {}", symbol, cur_pos[0], rem_qty)
            else:
                conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
            
        logger.info("Recorded exit: {} x {} @ ${:.2f} (P&L: ${:.2f} / {:+.2%}, MFE: {:+.1%}, MAE: {:+.1%}, Hold: {:.0f}m)", 
                    symbol, quantity, price, pnl, pnl_pct, mfe_pct, mae_pct, holding_minutes)
        return trade_id
    
    def get_trades_today(self, target_date: date = None) -> List[TradeRecord]:
        """Get all trades for a specific US Eastern date (defaults to today)"""
        try:
            import pytz
            today = target_date.isoformat() if target_date else datetime.now(pytz.timezone('US/Eastern')).date().isoformat()
        except Exception:
            today = target_date.isoformat() if target_date else date.today().isoformat()
            
        return self.get_trades_range(date.fromisoformat(today), date.fromisoformat(today))
    
    def get_trades_range(self, start: date, end: date) -> List[TradeRecord]:
        """Get trades in date range from both trade_details and trades tables using US Eastern Trading Date offset"""
        trades_list = []
        offset_hours = 13  # Default EDT
        try:
            import pytz
            now_kst = datetime.now(pytz.timezone('Asia/Seoul'))
            now_et = datetime.now(pytz.timezone('US/Eastern'))
            diff_sec = (now_kst.replace(tzinfo=None) - now_et.replace(tzinfo=None)).total_seconds()
            offset_hours = int(round(diff_sec / 3600.0))
        except Exception:
            offset_hours = 13
        offset_modifier = f"-{offset_hours} hours"

        with self._get_conn() as conn:
            # 1. Fetch from trade_details (Modern 2026 format)
            try:
                td_rows = conn.execute("""
                    SELECT id, symbol, side, quantity, price, 
                           (quantity * price) as total,
                           created_at as entry_time,
                           created_at as exit_time,
                           pnl, pnl_pct, 
                           setup_reason as reason, 
                           regime, created_at
                    FROM trade_details
                    WHERE DATE(created_at, ?) BETWEEN ? AND ?
                    ORDER BY created_at ASC
                """, (offset_modifier, start.isoformat(), end.isoformat())).fetchall()
                for r in td_rows:
                    trades_list.append(self._row_to_trade(r))
            except Exception as td_err:
                logger.debug("trade_details query in get_trades_range skipped: {}", td_err)

            # 2. Fetch from trades table (Legacy & Reconciled format)
            try:
                rows = conn.execute("""
                    SELECT * FROM trades 
                    WHERE DATE(COALESCE(exit_time, entry_time, datetime(created_at, '+9 hours')), ?) BETWEEN ? AND ?
                    ORDER BY COALESCE(exit_time, entry_time, datetime(created_at, '+9 hours')) ASC
                """, (offset_modifier, start.isoformat(), end.isoformat())).fetchall()
                for r in rows:
                    tr_rec = self._row_to_trade(r)
                    # If exit_time and entry_time are both missing, synthesize from UTC created_at + 9h
                    if tr_rec.exit_time is None and tr_rec.entry_time is None and 'created_at' in r.keys() and r['created_at']:
                        try:
                            tr_rec.exit_time = datetime.fromisoformat(str(r['created_at'])) + timedelta(hours=9)
                        except Exception:
                            pass
                    # Deduplicate against trade_details using (symbol, side, hour_or_date+pnl)
                    tr_ts = str(tr_rec.exit_time or tr_rec.entry_time or "")
                    is_dup = False
                    for t in trades_list:
                        if t.symbol == tr_rec.symbol and t.side == tr_rec.side:
                            t_ts = str(t.exit_time or t.entry_time or "")
                            if (t_ts[:13] and t_ts[:13] == tr_ts[:13]) or (
                                t_ts[:10] == tr_ts[:10] and int(t.quantity or 0) == int(tr_rec.quantity or 0)
                                and round(float(t.pnl or 0.0), 1) == round(float(tr_rec.pnl or 0.0), 1)
                            ):
                                is_dup = True
                                break
                    if not is_dup:
                        trades_list.append(tr_rec)
            except Exception as tr_err:
                logger.debug("trades query in get_trades_range skipped: {}", tr_err)
        
        return trades_list

    def sync_broker_realized_trades(self, days: int = 14, force: bool = False) -> int:
        """
        Queries KIS Overseas Period Profit API (TTTS3039R / VTTS3039R) for the past `days`
        and backfills any executed SELL trades missing from local SQLite trades.db.
        Returns the number of newly inserted trades.
        """
        import time as _time
        now_ts = _time.time()
        last_sync = getattr(self, "_last_broker_sync_ts", 0.0)
        if not force and (now_ts - last_sync) < 60.0:
            return 0
        self._last_broker_sync_ts = now_ts

        inserted = 0
        try:
            import pytz
            import requests
            from trader import Trader

            t = Trader()
            tr_id = "VTTS3039R" if t.is_paper else "TTTS3039R"
            url = f"{t.base_url}/uapi/overseas-stock/v1/trading/inquire-period-profit"

            now_et = datetime.now(pytz.timezone('US/Eastern'))
            end_dt = (datetime.now() + timedelta(days=1)).strftime("%Y%m%d")
            start_dt = (now_et - timedelta(days=days)).strftime("%Y%m%d")

            all_items = []
            seen_api_keys = set()
            for excd in ["NASD", "NYSE", "AMEX"]:
                _time.sleep(0.1)
                params = {
                    "CANO": t.account_no,
                    "ACNT_PRDT_CD": t.account_cd,
                    "OVRS_EXCG_CD": excd,
                    "NATN_CD": "",
                    "CRCY_CD": "",
                    "PDNO": "",
                    "INQR_STRT_DT": start_dt,
                    "INQR_END_DT": end_dt,
                    "WCRC_FRCR_DVSN_CD": "01",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": ""
                }
                resp = requests.get(url, headers=t._get_headers(tr_id), params=params, timeout=10)
                if not resp.ok:
                    continue
                data = resp.json()
                if data.get("rt_cd") != "0":
                    continue
                for item in data.get("output1", []):
                    trad_day = str(item.get("trad_day", "")).strip()
                    sym = str(item.get("ovrs_pdno", "")).strip()
                    qty = int(float(item.get("slcl_qty", 0) or 0))
                    pnl = float(item.get("ovrs_rlzt_pfls_amt", 0) or 0.0)
                    if not trad_day or not sym or qty <= 0:
                        continue
                    k = (trad_day, sym, qty, round(pnl, 2))
                    if k not in seen_api_keys:
                        seen_api_keys.add(k)
                        all_items.append(item)

            if not all_items:
                return 0

            with self._get_conn() as conn:
                existing_sells = conn.execute("""
                    SELECT symbol, quantity, pnl,
                           COALESCE(exit_time, entry_time, datetime(created_at, '+9 hours')) as ts
                    FROM trades WHERE side = 'SELL'
                    UNION ALL
                    SELECT symbol, quantity, pnl, created_at as ts
                    FROM trade_details WHERE side = 'SELL'
                """).fetchall()

                for item in all_items:
                    trad_day = str(item.get("trad_day", "")).strip()
                    sym = str(item.get("ovrs_pdno", "")).strip()
                    qty = int(float(item.get("slcl_qty", 0) or 0))
                    avg_sell_px = float(item.get("avg_sll_unpr", 0) or 0.0)
                    pnl = float(item.get("ovrs_rlzt_pfls_amt", 0) or 0.0)
                    pftrt = float(item.get("pftrt", 0) or 0.0) / 100.0  # store decimal fraction
                    total_amt = float(item.get("frcr_sll_amt_smtl1", 0) or (avg_sell_px * qty))

                    trad_date_iso = f"{trad_day[:4]}-{trad_day[4:6]}-{trad_day[6:8]}"
                    trad_d = date.fromisoformat(trad_date_iso)

                    already_exists = False
                    for er in existing_sells:
                        if er["symbol"] != sym:
                            continue
                        er_qty = int(er["quantity"] or 0)
                        er_pnl = float(er["pnl"] or 0.0)
                        er_ts = str(er["ts"] or "")[:10]
                        day_close = False
                        if er_ts:
                            try:
                                er_d = date.fromisoformat(er_ts)
                                day_close = abs((er_d - trad_d).days) <= 1
                            except Exception:
                                day_close = False
                        if day_close and (er_qty == qty or abs(er_pnl - pnl) <= 0.50):
                            already_exists = True
                            break

                    if not already_exists:
                        # Store KST timestamp inside the matching US Eastern trading date
                        # (e.g. 23:55 KST on trad_day -> 09:55 EST on trad_day)
                        exit_ts_kst = f"{trad_date_iso} 23:55:00"
                        conn.execute("""
                            INSERT INTO trades (symbol, side, quantity, price, total, exit_time, pnl, pnl_pct, reason)
                            VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            sym, qty, avg_sell_px, total_amt, exit_ts_kst,
                            round(pnl, 4), round(pftrt, 6),
                            "BROKER_PERIOD_PROFIT_SYNC: KIS Realized Settlement"
                        ))
                        inserted += 1
                        logger.info("🔄 [BROKER_SYNC] Backfilled missed SELL into trades.db: {} x{} @ ${:.2f} (PnL ${:+.2f}, {})",
                                    sym, qty, avg_sell_px, pnl, trad_date_iso)
        except Exception as sync_err:
            logger.debug("sync_broker_realized_trades skipped: {}", sync_err)

        return inserted

    def _row_to_trade(self, row) -> TradeRecord:
        """Convert database row to TradeRecord safely"""
        def parse_dt(dt_str):
            if not dt_str: return None
            try: return datetime.fromisoformat(dt_str)
            except Exception: return dt_str

        keys = row.keys() if hasattr(row, 'keys') else []
        return TradeRecord(
            id=row['id'] if 'id' in keys else None,
            symbol=row['symbol'] if 'symbol' in keys else "",
            side=row['side'] if 'side' in keys else "",
            quantity=row['quantity'] if 'quantity' in keys else 0,
            price=row['price'] if 'price' in keys else 0.0,
            total=row['total'] if 'total' in keys else 0.0,
            entry_time=parse_dt(row['entry_time']) if 'entry_time' in keys else None,
            exit_time=parse_dt(row['exit_time']) if 'exit_time' in keys else None,
            pnl=float(row['pnl'] or 0.0) if 'pnl' in keys else 0.0,
            pnl_pct=float(row['pnl_pct'] or 0.0) if 'pnl_pct' in keys else 0.0,
            reason=row['reason'] if 'reason' in keys else "",
            regime=row['regime'] if 'regime' in keys else "",
            mfe_pct=float(row['mfe_pct'] or 0.0) if 'mfe_pct' in keys else 0.0,
            mae_pct=float(row['mae_pct'] or 0.0) if 'mae_pct' in keys else 0.0,
            holding_minutes=float(row['holding_minutes'] or 0.0) if 'holding_minutes' in keys else 0.0,
            spread_at_entry=float(row['spread_at_entry'] or 0.0) if 'spread_at_entry' in keys else 0.0
        )
    
    # ==============================================
    # Daily Stats
    # ==============================================
    
    def save_daily_stats(self, stats: DailyRecord):
        """Save daily statistics"""
        with self._get_conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO daily_stats 
                (date, starting_balance, ending_balance, trades_count, wins, losses,
                 gross_pnl, net_pnl, max_drawdown, regime)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                stats.date.isoformat(),
                stats.starting_balance,
                stats.ending_balance,
                stats.trades_count,
                stats.wins,
                stats.losses,
                stats.gross_pnl,
                stats.net_pnl,
                stats.max_drawdown,
                stats.regime
            ))
        logger.debug("Saved daily stats for {}", stats.date)
    
    def get_daily_stats(self, d: date) -> Optional[DailyRecord]:
        """Get stats for specific date"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM daily_stats WHERE date = ?",
                (d.isoformat(),)
            ).fetchone()
        
        if row:
            return DailyRecord(
                date=datetime.fromisoformat(row['date']).date(),
                starting_balance=row['starting_balance'],
                ending_balance=row['ending_balance'],
                trades_count=row['trades_count'],
                wins=row['wins'],
                losses=row['losses'],
                gross_pnl=row['gross_pnl'],
                net_pnl=row['net_pnl'],
                max_drawdown=row['max_drawdown'],
                regime=row['regime'] or ""
            )
        return None
    
    def get_weekly_stats(self) -> List[DailyRecord]:
        """Get last 7 days stats"""
        end = date.today()
        start = end - timedelta(days=7)
        
        with self._get_conn() as conn:
            rows = conn.execute("""
                SELECT * FROM daily_stats 
                WHERE date BETWEEN ? AND ?
                ORDER BY date DESC
            """, (start.isoformat(), end.isoformat())).fetchall()
        
        return [DailyRecord(
            date=datetime.fromisoformat(row['date']).date(),
            starting_balance=row['starting_balance'],
            ending_balance=row['ending_balance'],
            trades_count=row['trades_count'],
            wins=row['wins'],
            losses=row['losses'],
            gross_pnl=row['gross_pnl'],
            net_pnl=row['net_pnl'],
            max_drawdown=row['max_drawdown'],
            regime=row['regime'] or ""
        ) for row in rows]
    
    # ==============================================
    # Statistics
    # ==============================================
    
    def get_symbol_stats(self, symbol: str) -> dict:
        """Get performance stats for a symbol"""
        with self._get_conn() as conn:
            row = conn.execute("""
                SELECT 
                    COUNT(*) as trades,
                    SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                    SUM(pnl) as total_pnl,
                    AVG(pnl_pct) as avg_pnl_pct
                FROM trades 
                WHERE symbol = ? AND side = 'SELL'
            """, (symbol,)).fetchone()
        
        return {
            "symbol": symbol,
            "trades": row['trades'] or 0,
            "wins": row['wins'] or 0,
            "total_pnl": row['total_pnl'] or 0,
            "avg_pnl_pct": row['avg_pnl_pct'] or 0,
            "win_rate": (row['wins'] or 0) / max(row['trades'] or 1, 1)
        }
    
    def get_open_positions(self) -> List[dict]:
        """Get current open positions"""
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM positions").fetchall()
        
        return [dict(row) for row in rows]

    def get_positions(self) -> Dict[str, dict]:
        """Get current open positions as a dictionary keyed by symbol"""
        with self._get_conn() as conn:
            rows = conn.execute("SELECT * FROM positions").fetchall()
        return {row['symbol']: dict(row) for row in rows}
    
    def cleanup_old_data(self, days_to_keep: int = 90):
        """Remove old data to save disk space"""
        cutoff = (date.today() - timedelta(days=days_to_keep)).isoformat()
        
        with self._get_conn() as conn:
            conn.execute("DELETE FROM trades WHERE DATE(entry_time) < ?", (cutoff,))
            conn.execute("DELETE FROM daily_stats WHERE date < ?", (cutoff,))
            conn.execute("DELETE FROM sent_reports WHERE report_date < ?", (cutoff,))
        
        logger.info("Cleaned up data older than {} days", days_to_keep)

    # ==============================================
    # Report Tracking
    # ==============================================

    def claim_report_sending_lock(self, report_type: str, report_date: date) -> bool:
        """
        Atomically attempts to claim report sending lock.
        Returns True if lock acquired (first to send).
        Returns False if report was already claimed or sent by another process/thread.
        """
        try:
            with self._get_conn() as conn:
                conn.execute(
                    "INSERT INTO sent_reports (report_type, report_date) VALUES (?, ?)",
                    (report_type, report_date.isoformat())
                )
                logger.info("🔒 Atomic report lock claimed for {} on {}", report_type, report_date)
                return True
        except Exception:
            # Primary key constraint violation (already claimed/sent)
            return False

    def is_report_sent(self, report_type: str, report_date: date) -> bool:
        """Check if a report has already been sent for a specific date"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM sent_reports WHERE report_type = ? AND report_date = ?",
                (report_type, report_date.isoformat())
            ).fetchone()
            return row is not None

    def mark_report_sent(self, report_type: str, report_date: date):
        """Mark a report as sent for a specific date"""
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sent_reports (report_type, report_date) VALUES (?, ?)",
                (report_type, report_date.isoformat())
            )
            logger.info("Marked report {} sent for {}", report_type, report_date)

    # ==============================================
    # Macro Feedback Loops (Self-Feedback Audit)
    # ==============================================

    def record_macro_decision(self, risk_level: str, penalty: int, reason: str, spy_price: float = None) -> int:
        """Record macro lockdown decision for future self-feedback audit"""
        with self._get_conn() as conn:
            cursor = conn.execute("""
                INSERT INTO macro_feedback (risk_level, penalty, reason, spy_entry_price, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (risk_level, penalty, reason, spy_price, datetime.now()))
            return cursor.lastrowid

    def get_unresolved_macro_feedbacks(self) -> List[dict]:
        """Fetch macro decisions that are pending resolution (unresolved) and at least 3 days old"""
        with self._get_conn() as conn:
            rows = conn.execute("""
                SELECT * FROM macro_feedback 
                WHERE resolved = 0 AND datetime(created_at) < datetime('now', '-3 days')
            """).fetchall()
        return [dict(row) for row in rows]

    def resolve_macro_feedback(self, feedback_id: int, spy_exit_price: float, accuracy: str):
        """Update macro decision outcome after post-mortem evaluation"""
        with self._get_conn() as conn:
            conn.execute("""
                UPDATE macro_feedback
                SET resolved = 1, spy_exit_price = ?, accuracy = ?, resolved_at = ?
                WHERE id = ?
            """, (spy_exit_price, accuracy, datetime.now(), feedback_id))

    def get_recent_resolved_feedbacks(self, days: int = 30) -> List[dict]:
        """Fetch resolved macro feedbacks within recent days"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._get_conn() as conn:
            rows = conn.execute("""
                SELECT * FROM macro_feedback 
                WHERE resolved = 1 AND datetime(resolved_at) >= ?
            """, (cutoff,)).fetchall()
        return [dict(row) for row in rows]

    def create_daily_backup(self, backup_dir: str = "backups") -> Optional[str]:
        """Creates an atomic timestamped SQLite snapshot backup with 30-day retention."""
        import shutil
        import os
        try:
            os.makedirs(backup_dir, exist_ok=True)
            today_str = datetime.now().strftime("%Y%m%d")
            backup_file = os.path.join(backup_dir, f"trades_backup_{today_str}.db")
            tmp_backup = backup_file + ".tmp"
            
            if os.path.exists(self.db_path):
                # SQLite Online Backup API to temp file then atomic replace
                with self._get_conn() as src_conn:
                    dst_conn = sqlite3.connect(tmp_backup, timeout=30.0)
                    dst_conn.execute("PRAGMA busy_timeout = 30000;")
                    src_conn.backup(dst_conn)
                    ic_row = dst_conn.execute("PRAGMA integrity_check;").fetchone()
                    dst_conn.close()
                if ic_row and ic_row[0] == "ok":
                    os.replace(tmp_backup, backup_file)
                    logger.info("🛡️ [DB_BACKUP] Atomic snapshot created: {}", backup_file)
                else:
                    if os.path.exists(tmp_backup):
                        os.remove(tmp_backup)
                    logger.warning("DB backup skipped: integrity check failed ({})", ic_row)
                    return None
                
                # Retention cleanup (keep last 30 daily backups)
                all_backups = sorted([os.path.join(backup_dir, f) for f in os.listdir(backup_dir) if f.startswith("trades_backup_")])
                if len(all_backups) > 30:
                    for old_b in all_backups[:-30]:
                        try:
                            os.remove(old_b)
                            logger.debug("Cleaned up expired DB backup: {}", old_b)
                        except Exception:
                            pass
                return backup_file
        except Exception as b_err:
            logger.warning("DB backup creation skipped: {}", b_err)
        return None


# Global instance & Aliases
Database = TradeDatabase
_db = None

def get_database() -> TradeDatabase:
    global _db
    if _db is None:
        _db = TradeDatabase()
        try:
            _db.create_daily_backup()
        except Exception:
            pass
    return _db


if __name__ == "__main__":
    print("Testing TradeDatabase...")
    db = TradeDatabase("test_trades.db")
    
    # Test entry/exit
    trade_id = db.record_entry("AAPL", 10, 150.0, "RISK_ON")
    print(f"Entry recorded: ID={trade_id}")
    
    db.record_exit("AAPL", 10, 155.0, 150.0, "Take profit")
    print("Exit recorded")
    
    # Get today's trades
    trades = db.get_trades_today()
    print(f"Today's trades: {len(trades)}")
    
    # Cleanup test file
    Path("test_trades.db").unlink(missing_ok=True)
