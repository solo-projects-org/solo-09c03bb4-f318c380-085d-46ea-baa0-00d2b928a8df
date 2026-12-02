"""金额格式化：CSV / 数据库一律用“分”(integer fen)，界面用“元”。"""
from decimal import Decimal

_CENT = Decimal("100")
_TWO = Decimal("0.01")


def fen_to_yuan(fen):
    if fen is None:
        return None
    return (Decimal(int(fen)) / _CENT).quantize(_TWO)


def format_yuan(fen) -> str:
    """12500000(分) -> '125,000.00'(元)；None -> '—'。"""
    if fen is None:
        return "—"
    return f"{fen_to_yuan(fen):,.2f}"


def yuan_input_value(fen) -> str:
    """编辑表单里的输入框值：12500000 -> '125000.00'；None -> ''。"""
    if fen is None:
        return ""
    return f"{fen_to_yuan(fen):.2f}"


def yuan_to_fen(raw: str) -> int | None:
    """表单输入的元金额转成分（四舍五入到分）。空串 -> None（表示该方缺报）。"""
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if not s:
        return None
    d = Decimal(s)
    cents = d * 100
    if cents != cents.to_integral_value():
        raise ValueError("金额最多保留两位小数（到分）")
    return int(cents.to_integral_value())
