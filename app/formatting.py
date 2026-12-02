"""数量格式化：件数一律整数，界面加千分位。"""


def format_int(value) -> str:
    """12500 -> '12,500'；None -> '—'。"""
    if value is None:
        return "—"
    return f"{int(value):,}"
