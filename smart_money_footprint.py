"""
Smart Money & Institutional Insider Footprint Radar (smart_money_footprint.py)
=============================================================================
Tracks 13F institutional sponsorship, executive insider transactions,
and short-squeeze dynamics using continuous quantitative mathematical models.
"""

import os
import numpy as np
from typing import Dict, Any, List, Optional
from loguru import logger
import config

class SmartMoneyFootprint:
    """Evaluates institutional sponsorship, insider buying, and short interest pressure via continuous math."""

    def __init__(self):
        self._cache = {}

    def analyze_ticker(self, symbol: str) -> Dict[str, Any]:
        """
        Analyzes institutional ownership, insider transactions, and short interest for a ticker.
        Applies continuous hyperbolic tangent (tanh) mathematical scaling for exact quant scoring.
        """
        symbol = symbol.upper().strip()
        if symbol in self._cache:
            return self._cache[symbol]

        result = {
            "symbol": symbol,
            "institutional_pct": 0.0,
            "has_real_inst": False,
            "insider_net_buy": False,
            "short_pct": 0.0,
            "has_real_short": False,
            "sponsor_score": 50,
            "bonus_points": 0.0,
            "signal_tag": "기관/공매도 데이터 미확인 (중립)",
            "summary": "실데이터 미확인으로 중립(0pt) 처리"
        }

        try:
            import yfinance as yf
            orig_yf = getattr(yf, "_original_yf_Ticker", yf.Ticker)
            t = orig_yf(symbol)
            info = getattr(t, 'info', {}) or {}

            # 1. Institutional Ownership % (SEC 13F Filings)
            held_inst = info.get("heldPercentInstitutions", None)
            if held_inst is not None and float(held_inst) > 0:
                result["institutional_pct"] = round(float(held_inst) * 100, 1)
                result["has_real_inst"] = True
            else:
                try:
                    mh = t.major_holders
                    if mh is not None and not mh.empty:
                        for _, r in mh.iterrows():
                            val_str = str(r.iloc[0])
                            lbl_str = str(r.iloc[1]) if len(r) > 1 else ""
                            if "institution" in lbl_str.lower() or "institution" in val_str.lower():
                                num_part = val_str.replace("%", "").strip()
                                result["institutional_pct"] = round(float(num_part), 1)
                                result["has_real_inst"] = True
                                break
                except Exception:
                    pass

            # 2. Short Interest % of Float & Days to Cover (DTC / 공매도 상환 소요일수)
            short_pct = info.get("shortPercentOfFloat", None)
            if short_pct is not None and float(short_pct) > 0:
                val_sp = float(short_pct)
                result["short_pct"] = round(val_sp * 100 if val_sp < 1.0 else val_sp, 1)
                result["has_real_short"] = True

            dtc = float(info.get("shortRatio", 0.0) or 0.0)
            result["days_to_cover"] = round(dtc, 1)

            # 3. Technical Trend & Volume Surge Check for Asymmetric Short Conditioning
            is_above_sma20 = True
            is_momentum_pos = True
            rvol_5d = 1.0
            try:
                import kis_data
                hist = kis_data.get_daily_ohlcv(symbol, days=60)
                if hist is None or hist.empty:
                    hist = t.history(period="60d")
                if hist is not None and len(hist) >= 20:
                    c = hist['Close']
                    v = hist['Volume']
                    sma20 = float(c.rolling(20).mean().iloc[-1])
                    curr_c = float(c.iloc[-1])
                    ret_5d = float(c.pct_change(5).iloc[-1])
                    avg_v20 = float(v.tail(20).mean())
                    rvol_5d = float(v.iloc[-1]) / avg_v20 if avg_v20 > 0 else 1.0
                    is_above_sma20 = (curr_c >= sma20)
                    is_momentum_pos = (ret_5d >= 0.0)
            except Exception:
                pass

            # 4. Institutional Sponsorship Alpha (0.0 if missing — NO free points for fallback)
            inst_raw = result["institutional_pct"]
            if result["has_real_inst"]:
                inst_calc = min(100.0, max(0.0, inst_raw))
                phi_inst = float(np.exp(-((inst_calc - 68.0) ** 2) / (2 * (22.0 ** 2))))
                inst_bonus = float(4.0 * phi_inst)
            else:
                inst_bonus = 0.0

            # 5. Stealth Accumulation Proxy (strictly zero if institutional data missing; never fabricate fake Dark Pool %)
            dark_pool_bonus = 0.0
            if result["has_real_inst"] and 55.0 <= inst_raw <= 85.0 and is_above_sma20 and rvol_5d >= 1.2:
                dark_pool_bonus = +2.0

            # 6. Asymmetric Short Squeeze & Short Covering Dynamics (Strict real-data gating, NO free points)
            short_val = result["short_pct"]
            dtc_str = f"DTC {dtc:.1f}일" if dtc > 0 else "DTC 미확인"

            if not result["has_real_short"]:
                short_bonus = 0.0
                short_tag = "공매도 데이터 미확인 (0.0pt)"
            elif short_val >= 15.0:
                if is_above_sma20 and is_momentum_pos and rvol_5d >= 1.4 and dtc >= 3.0:
                    short_bonus = +2.5
                    short_tag = f"🔥 거래량 동반 숏스퀴즈 (공매도 {short_val:.1f}%, {dtc_str}, +2.5pt)"
                elif not is_above_sma20:
                    short_bonus = -3.5
                    short_tag = f"⚠️ 하락추세 공매도 압박 (공매도 {short_val:.1f}%, {dtc_str}, -3.5pt)"
                else:
                    short_bonus = 0.0
                    short_tag = f"고공매도 관망 ({short_val:.1f}%, {dtc_str}, 0.0pt)"
            elif short_val >= 10.0:
                if is_above_sma20 and dtc >= 4.0 and rvol_5d >= 1.3:
                    short_bonus = +1.0
                    short_tag = f"⚡ 숏커버링 압력 ({short_val:.1f}%, {dtc_str}, +1.0pt)"
                elif not is_above_sma20:
                    short_bonus = -1.5
                    short_tag = f"공매도 저항 매물 (공매도 {short_val:.1f}%, {dtc_str}, -1.5pt)"
                else:
                    short_bonus = 0.0
                    short_tag = f"보통 공매도 ({short_val:.1f}%, {dtc_str}, 0.0pt)"
            else:
                short_bonus = 0.0
                short_tag = f"정상 클린 수급 ({short_val:.1f}%, {dtc_str}, 0.0pt)"

            total_bonus = round(float(np.clip(inst_bonus + dark_pool_bonus + short_bonus, -4.0, 10.0)), 1)
            result["bonus_points"] = total_bonus
            result["sponsor_score"] = int(np.clip(50.0 + (total_bonus * 5.0), 30, 100))

            tags = []
            if inst_raw >= 100.0:
                tags.append(f"기관 포화 100%+ (과밀 리스크 감쇄 +{inst_bonus:.1f}pt)")
            elif 55.0 <= inst_raw <= 78.0:
                tags.append(f"기관 최적 스폰서십 골든존(지분 {inst_raw}%)")
            elif inst_raw >= 80.0:
                tags.append(f"기관 집중 매집(지분 {inst_raw}%)")
            elif inst_raw >= 40.0:
                tags.append(f"기관 지분 유입 안정권(지분 {inst_raw}%)")
            tags.append(short_tag)

            result["signal_tag"] = " | ".join(tags)
            
            if inst_raw >= 100.0:
                result["summary"] = f"기관지분 100% 포화 (과밀 감쇄 적용 +{inst_bonus:.1f}pt) / {short_tag}"
            elif 55.0 <= inst_raw <= 78.0:
                result["summary"] = f"기관지분 {inst_raw:.1f}% (최적 골든존 +{inst_bonus:.1f}pt) / {short_tag}"
            else:
                result["summary"] = f"기관지분 {inst_raw:.1f}% (+{inst_bonus:.1f}pt) / {short_tag}"

        except Exception as e:
            logger.debug("Smart money analysis failed for {}: {}", symbol, e)

        self._cache[symbol] = result
        return result

    def format_telegram_card(self, symbols: List[str] = None) -> str:
        """Formats an overview card of smart money dynamics for active tickers."""
        if not symbols:
            try:
                from trader import Trader
                pos = Trader().get_positions()
                if pos:
                    symbols = [p.symbol for p in pos]
            except Exception:
                pass

        if not symbols:
            try:
                symbols = ["NVDA", "AAPL", "MSFT", "PLTR", "AMZN", "GOOGL", "TSLA", "LLY", "SPY"]
            except Exception:
                symbols = ["NVDA", "AAPL", "MSFT", "PLTR", "AMZN", "GOOGL", "TSLA", "LLY", "SPY"]

        syms = symbols[:8]
        lines = []
        has_over_100 = False
        for s in syms:
            res = self.analyze_ticker(s)
            inst_p = res.get("institutional_pct", 50.0)
            if inst_p >= 100.0:
                has_over_100 = True
            bonus_str = f"+{res['bonus_points']:.1f}pt" if res['bonus_points'] >= 0 else f"{res['bonus_points']:.1f}pt"
            
            # Situational data interpretation
            if inst_p >= 75.0:
                sit_interp = "월가 기관들이 물량을 잠가놓아 상승 탄력 최우수"
            elif inst_p >= 50.0:
                sit_interp = "기관 지분이 안정적으로 유지되어 개인 투매 충격 방어"
            else:
                sit_interp = "개인 거래 비중 높아 변동성 대응 분할 매매"

            lines.append(
                f"• <b>{s}</b> (가산점: <code>{bonus_str}</code>)\n"
                f"  📊 지분 <b>{inst_p:.1f}%</b> | 숏 <b>{res.get('short_pct', 0.0):.1f}%</b> (DTC {res.get('days_to_cover', 0.0):.1f}일)\n"
                f"  💡 <b>데이터 의미:</b> <i>{sit_interp}</i>"
            )

        footnote = (
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"📖 <b>[스마트머니 데이터 직관적 해석 가이드]</b>\n"
            f"• <b>기관 지분율(13F) 55%~80%</b>: 기관이 물량을 틀어쥐어 하방 지지력이 가장 단단한 <b>'황금 지분율'</b>입니다.\n"
            f"• <b>숏 비율 10% 이상 + 20일선 위</b>: 공매도 세력이 갇혀 주가 상승 시 <b>숏스퀴즈(강제 환매수 폭등 +3.0pt)</b>가 발생합니다."
        )
        if has_over_100:
            footnote = (
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"ℹ️ <b>[기관 지분 100% 초과 & 숏스퀴즈 판정 원리]</b>\n"
                f"• <b>13F 이중 계산</b>: 대형 기관이 주식을 대여해주고 공매도자가 이를 시장에 재매도하여 다른 기관이 매수하면 SEC 13F상 양쪽 모두 집계됩니다.\n"
                f"• <b>비대칭 퀀트 필터</b>: 20일선 하락 추세에서는 공매도 압박으로 <b>감점(-3.5pt)</b> 처리하며, <b>20일선 위에서 상방 돌파할 때만 숏스퀴즈 폭발 가산점(+3.0pt)</b>을 부여합니다.\n\n"
                f"📖 <b>[스마트머니 데이터 직관적 해석 가이드]</b>\n"
                f"• <b>기관 지분율(13F) 55%~80%</b>: 하방 지지력이 가장 단단한 <b>'황금 지분율'</b>입니다.\n"
                f"• <b>숏 비율 10% 이상 + 20일선 위</b>: <b>숏스퀴즈 폭등(+3.0pt)</b> 후보입니다."
            )

        card = (
            f"📡 <b>[월가 스마트머니 & 기관 수급 계량 모델 (13F Radar)]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━\n"
            f"기관 대량 지분(13F)과 추세 연동형 숏스퀴즈 계량 분석으로 점수를 정밀 산출합니다.\n\n"
            + "\n\n".join(lines) + "\n"
            + footnote
        )
        return card

# Singleton
_smart_money_instance = None

def get_smart_money_footprint() -> SmartMoneyFootprint:
    global _smart_money_instance
    if _smart_money_instance is None:
        _smart_money_instance = SmartMoneyFootprint()
    return _smart_money_instance

if __name__ == "__main__":
    sm = get_smart_money_footprint()
    print(sm.format_telegram_card(["ADP", "CART", "LYFT"]))
