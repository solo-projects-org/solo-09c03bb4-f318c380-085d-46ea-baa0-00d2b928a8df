"""CSV 解析公共工具：编码兼容、中英文表头归一化、整数解析。"""
from __future__ import annotations

import csv
import io
import re


class CsvFormatError(ValueError):
    """CSV 缺少必需列或整体无法解析。"""


class IntParseError(ValueError):
    def __init__(self, raw, field_label: str):
        self.raw = raw
        super().__init__(f"无法解析{field_label}（应为整数）：{raw!r}")


def norm_header(h: str) -> str:
    return re.sub(r"[\s_\-/\\()（）\[\]【】:：.。,，]+", "", str(h or "")).lower()


def build_header_map(fieldnames, aliases: dict[str, list[str]]) -> dict[str, str]:
    """把 CSV 实际表头映射到规范字段名（兼容常见中英文别名）。"""
    normalized = {norm_header(h): h for h in (fieldnames or []) if h is not None}
    mapping: dict[str, str] = {}
    for canonical, names in aliases.items():
        for candidate in [canonical, *names]:
            actual = normalized.get(norm_header(candidate))
            if actual is not None:
                mapping[canonical] = actual
                break
    return mapping


def decode_csv_bytes(data) -> str:
    """Excel 导出的中文 CSV 可能是 UTF-8-BOM 或 GBK。"""
    if isinstance(data, str):
        return data
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def open_dict_reader(text) -> csv.DictReader:
    return csv.DictReader(io.StringIO(decode_csv_bytes(text)))


def parse_int(raw, field_label: str):
    """把 CSV 单元格解析为整数；空值 -> None。兼容千分位逗号。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace(",", "").replace("，", "")
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    raise IntParseError(raw, field_label)


def row_is_empty(row: dict) -> bool:
    return not any((v or "").strip() for v in row.values() if v is not None)
