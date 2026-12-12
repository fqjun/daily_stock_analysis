# -*- coding: utf-8 -*-
"""
===================================
股票数据服务层
===================================

职责：
1. 封装股票数据获取逻辑
2. 提供实时行情和历史数据接口
"""

import logging
from datetime import date, datetime
from math import isfinite
from typing import Optional, Dict, Any, List

from src.repositories.stock_repo import StockRepository

logger = logging.getLogger(__name__)


def _aware_quote_time(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.utcoffset() is not None else None


class StockService:
    """
    股票数据服务
    
    封装股票数据获取的业务逻辑
    """
    
    def __init__(self):
        """初始化股票数据服务"""
        self.repo = StockRepository()
    
    def get_realtime_quote(self, stock_code: str) -> Optional[Dict[str, Any]]:
        """
        获取股票实时行情
        
        Args:
            stock_code: 股票代码
            
        Returns:
            实时行情数据字典
        """
        try:
            # 调用数据获取器获取实时行情
            from data_provider.base import DataFetcherManager
            
            manager = DataFetcherManager()
            quote = manager.get_realtime_quote(stock_code)
            
            price = getattr(quote, "price", None)
            if price is None or isinstance(price, bool) or not isfinite(price) or price <= 0:
                logger.warning("获取 %s 行情失败：缺少有效价格", stock_code)
                return None

            supplied = _aware_quote_time(getattr(quote, "as_of", None)) or _aware_quote_time(
                getattr(quote, "provider_timestamp", None)
            )
            trade_date = getattr(quote, "trade_date", None)
            provider_date = getattr(quote, "quote_date", None)
            if supplied is not None:
                date_from_time = supplied.date().isoformat()
                if all(day is None or day == date_from_time for day in (trade_date, provider_date)):
                    as_of, trade_date = supplied.isoformat(), date_from_time
                else:
                    as_of = trade_date = None
            else:
                as_of = None
                try:
                    trade_date = date.fromisoformat(provider_date).isoformat()
                except (TypeError, ValueError):
                    trade_date = None
            provenance = getattr(quote, "provenance", None)
            if not isinstance(provenance, dict):
                provenance = {}
            provider = getattr(quote, "source", None)
            source = getattr(provider, "value", provider)
            shared_quote = provenance if source == "tencent" and provenance.get("upstream") == "qt.gtimg.cn" else {}
            observed_at = _aware_quote_time(shared_quote.get("collected_at"))
            cache_hit = shared_quote.get("cache_hit")
            request_count = shared_quote.get("request_count")
            time_status = "timestamp_unverified"
            if as_of is not None:
                snapshot_status = provenance.get("snapshot_date_status")
                time_status = snapshot_status if snapshot_status in ("current_date", "previous_date") else "timestamp_available"
            
            # UnifiedRealtimeQuote 是 dataclass，使用 getattr 安全访问字段
            # 字段映射: UnifiedRealtimeQuote -> API 响应
            # - code -> stock_code
            # - name -> stock_name
            # - price -> current_price
            # - change_amount -> change
            # - change_pct -> change_percent
            # - open_price -> open
            # - high -> high
            # - low -> low
            # - pre_close -> prev_close
            # - volume -> volume
            # - amount -> amount
            return {
                "stock_code": getattr(quote, "code", stock_code),
                "stock_name": getattr(quote, "name", None),
                "current_price": price,
                "change": getattr(quote, "change_amount", None),
                "change_percent": getattr(quote, "change_pct", None),
                "open": getattr(quote, "open_price", None),
                "high": getattr(quote, "high", None),
                "low": getattr(quote, "low", None),
                "prev_close": getattr(quote, "pre_close", None),
                "volume": getattr(quote, "volume", None),
                "amount": getattr(quote, "amount", None),
                "update_time": as_of,
                "as_of": as_of,
                "observed_at": observed_at.isoformat() if observed_at is not None else None,
                "cache_hit": cache_hit if type(cache_hit) is bool else None,
                "source_request_count": request_count if type(request_count) is int and request_count >= 0 else None,
                "trade_date": trade_date,
                "market": getattr(quote, "market", None),
                "data_mode": getattr(quote, "data_mode", None) or "snapshot",
                "source": source,
                "price_unit": "points" if provenance.get("instrument_type") == "index" else None,
                "volume_unit": getattr(quote, "volume_unit", None),
                "amount_unit": getattr(quote, "amount_unit", None),
                "quote_time_status": time_status,
            }

        except ImportError:
            logger.warning("DataFetcherManager 不可用，无法返回行情")
            return None
        except Exception as e:
            logger.error(f"Failed to get realtime quote: {e}", exc_info=True)
            return None
    
    def get_history_data(
        self,
        stock_code: str,
        period: str = "daily",
        days: int = 30
    ) -> Dict[str, Any]:
        """
        获取股票历史行情
        
        Args:
            stock_code: 股票代码
            period: K 线周期 (daily/weekly/monthly)
            days: 获取天数
            
        Returns:
            历史行情数据字典
            
        Raises:
            ValueError: 当 period 不是 daily 时抛出（weekly/monthly 暂未实现）
        """
        # 验证 period 参数，只支持 daily
        if period != "daily":
            raise ValueError(
                f"暂不支持 '{period}' 周期，目前仅支持 'daily'。"
                "weekly/monthly 聚合功能将在后续版本实现。"
            )
        
        try:
            # 调用数据获取器获取历史数据
            from data_provider.base import DataFetcherManager
            
            manager = DataFetcherManager()
            df, source = manager.get_daily_data(stock_code, days=days)
            
            if df is None or df.empty:
                logger.warning(f"Failed to get historical data for {stock_code}")
                return {"stock_code": stock_code, "period": period, "data": []}
            
            # 获取股票名称
            stock_name = manager.get_stock_name(stock_code)

            ohlc_synthesized = bool(getattr(df, "attrs", {}).get("ohlc_synthesized", False))
            raw_adjustment = getattr(df, "attrs", {}).get("price_adjustment")
            if isinstance(raw_adjustment, str):
                normalized_adj = raw_adjustment.strip().lower()
                if normalized_adj in ("none", "unadjusted"):
                    price_adjustment = "unadjusted"
                elif normalized_adj in ("forward", "backward", "unknown"):
                    price_adjustment = normalized_adj
                else:
                    price_adjustment = None
            elif source in ("AlphaVantageFetcher", "TushareFetcher", "PytdxFetcher"):
                price_adjustment = "unadjusted"
            else:
                price_adjustment = None

            # 转换为响应格式
            data = []
            for _, row in df.iterrows():
                date_val = row.get("date")
                if hasattr(date_val, "strftime"):
                    date_str = date_val.strftime("%Y-%m-%d")
                else:
                    date_str = str(date_val)
                
                data.append({
                    "date": date_str,
                    "open": 0.0 if ohlc_synthesized else float(row.get("open", 0)),
                    "high": 0.0 if ohlc_synthesized else float(row.get("high", 0)),
                    "low": 0.0 if ohlc_synthesized else float(row.get("low", 0)),
                    "close": float(row.get("close", 0)),
                    "volume": float(row.get("volume", 0)) if row.get("volume") else None,
                    "amount": float(row.get("amount", 0)) if row.get("amount") else None,
                    "change_percent": float(row.get("pct_chg", 0)) if row.get("pct_chg") else None,
                })
            
            return {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "period": period,
                "data": data,
                "price_adjustment": price_adjustment,
                "ohlc_synthesized": ohlc_synthesized,
            }
            
        except ImportError:
            logger.warning("DataFetcherManager not found, returning empty data")
            return {"stock_code": stock_code, "period": period, "data": []}
        except Exception as e:
            logger.error(f"Failed to get historical data: {e}", exc_info=True)
            return {"stock_code": stock_code, "period": period, "data": []}
