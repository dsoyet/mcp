from dataclasses import fields, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from math import isfinite

IDS = (
    "vt_symbol", "vt_orderid", "vt_tradeid", "vt_positionid", "vt_accountid",
    "source_market", "source_account", "source_currency",
    "trading_day", "time_in_force", "valid_until", "lifecycle_state", "commission", "source_order",
    "native_symbol", "contract_id", "perm_id",
)
SAFE_EXTRA = {
    "exchange_order_id", "client_order_id", "position_side", "source", "uncertain",
    "exchange_trade_id", "commission", "commission_asset", "realized_pnl",
    "actual_equity_usd", "position_mode", "available_status",
}


def serialize(value):
    if isinstance(value, Enum):
        return {"name": value.name, "value": serialize(value.value)}
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat() if value.utcoffset() is not None else None
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f") if value.is_finite() else None
    if isinstance(value, float):
        return value if isfinite(value) else None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (tuple, list)):
        return [serialize(item) for item in value]
    if isinstance(value, dict):
        return {key: serialize(item) for key, item in value.items() if isinstance(key, str)}
    if is_dataclass(value):
        data = {field.name: getattr(value, field.name) for field in fields(value) if field.name != "extra"}
        data.update({key: getattr(value, key) for key in IDS if hasattr(value, key)})
        extra = getattr(value, "extra", None)
        if isinstance(extra, dict):
            data["extra"] = {key: extra[key] for key in SAFE_EXTRA & extra.keys()}
        return serialize(data)
    return None
