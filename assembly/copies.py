"""补配影印的领域逻辑（纯函数，无 IO）。

修复师为原卷补缺叶时，从同版馆藏申请影印件：
  * 卷上先设"应有末叶码"和"总预算"；
  * 第 1 叶到末叶之间，已排定原叶的叶码（含由叶串推定出的叶码）与
    已申请影印的叶码，都不再属于补配范围；
  * 每份报价写明馆名、起止叶码、整段价，只能整段申请；
  * 在余额内选出一组报价，使能补的缺叶数最多（报价重叠只算一次），
    补叶数相同则总价最低。

本模块只做"区间 + 整数金额"的核算：缺叶范围由已占叶码和已发申请的
区间合并后取补集，报价覆盖数由区间长度减去区间内已占叶码数得到，
不逐号扫描整卷，也不按预算金额逐元铺表。
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from typing import Any

MAX_QUOTES = 18

# 校验错误类型（接口原样返回，便于页面定位）
BAD_QUOTES = "bad_quotes"
TOO_MANY_QUOTES = "too_many_quotes"
INVALID_INSTITUTION = "invalid_institution"
INVALID_START = "invalid_start"
INVALID_END = "invalid_end"
INVALID_PRICE = "invalid_price"
INVALID_RANGE = "invalid_range"
BAD_SELECTION = "bad_selection"


def _bad(kind: str, message: str, **details: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"type": kind, "message": message}
    item.update(details)
    return item


def to_int(value: Any) -> int | None:
    """接受 JSON 整数或纯数字字符串；bool 不算整数。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def normalize_quotes(raw: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """校验并规范化报价列表。

    返回 (quotes, errors)；errors 非空时 quotes 为空。报价最多 18 份，
    每份须有非空馆名、正整数起止叶码（起 <= 止）和非负整数整段价。
    """
    if not isinstance(raw, list):
        return [], [_bad(BAD_QUOTES, "报价必须是列表")]
    if len(raw) > MAX_QUOTES:
        return [], [
            _bad(
                TOO_MANY_QUOTES,
                f"单次最多填写 {MAX_QUOTES} 份报价（收到 {len(raw)} 份）",
                count=len(raw),
                max=MAX_QUOTES,
            )
        ]

    errors: list[dict[str, Any]] = []
    quotes: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        where = f"第 {index + 1} 份报价"
        if not isinstance(item, dict):
            errors.append(_bad(BAD_QUOTES, f"{where}格式无效", index=index))
            continue
        institution = item.get("institution")
        if not isinstance(institution, str) or not institution.strip():
            errors.append(_bad(INVALID_INSTITUTION, f"{where}缺少馆名", index=index))
            continue
        institution = institution.strip()
        if len(institution) > 120:
            errors.append(
                _bad(INVALID_INSTITUTION, f"{where}馆名过长（最多 120 字）", index=index)
            )
            continue

        start = to_int(item.get("start"))
        if start is None or start < 1:
            errors.append(_bad(INVALID_START, f"{where}起叶须为正整数", index=index))
            continue
        end = to_int(item.get("end"))
        if end is None or end < 1:
            errors.append(_bad(INVALID_END, f"{where}止叶须为正整数", index=index))
            continue
        if end < start:
            errors.append(
                _bad(
                    INVALID_RANGE,
                    f"{where}止叶（{end}）不能小于起叶（{start}）",
                    index=index,
                )
            )
            continue
        price = to_int(item.get("price"))
        if price is None or price < 0:
            errors.append(
                _bad(INVALID_PRICE, f"{where}整段价须为非负整数（按元计）", index=index)
            )
            continue

        quotes.append(
            {
                "institution": institution,
                "start": start,
                "end": end,
                "price": price,
            }
        )
    if errors:
        return [], errors
    return quotes, []


def normalize_indices(raw: Any, quote_count: int) -> tuple[list[int], list[dict[str, Any]]]:
    """校验报价序号（0 起）。返回去重后的升序序号；None 表示未传。"""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [_bad(BAD_SELECTION, "selected 必须是报价序号列表")]
    indices: list[int] = []
    errors: list[dict[str, Any]] = []
    for value in raw:
        index = to_int(value)
        if index is None or index < 0 or index >= quote_count:
            errors.append(
                _bad(
                    BAD_SELECTION,
                    f"报价序号无效：{value!r}（共 {quote_count} 份）",
                    value=value,
                )
            )
            continue
        if index in indices:
            errors.append(_bad(BAD_SELECTION, f"报价序号 {index + 1} 重复", value=index))
            continue
        indices.append(index)
    return sorted(indices), errors


# ---------------------------------------------------------------------------
# 区间工具
# ---------------------------------------------------------------------------


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠或相邻区间；输入须已落在同一有效范围内。"""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end + 1:
            if end > last_end:
                merged[-1] = (last_start, end)
        else:
            merged.append((start, end))
    return merged


def clip_intervals(
    intervals: list[tuple[int, int]], low: int, high: int
) -> list[tuple[int, int]]:
    clipped: list[tuple[int, int]] = []
    for start, end in intervals:
        start = max(start, low)
        end = min(end, high)
        if start <= end:
            clipped.append((start, end))
    return merge_intervals(clipped)


def complement(
    intervals: list[tuple[int, int]], low: int, high: int
) -> list[tuple[int, int]]:
    """在 [low, high] 内取已合并区间的补集。"""
    gaps: list[tuple[int, int]] = []
    cursor = low
    for start, end in intervals:
        if start > cursor:
            gaps.append((cursor, start - 1))
        if end + 1 > cursor:
            cursor = end + 1
        if cursor > high:
            break
    if cursor <= high:
        gaps.append((cursor, high))
    return gaps


class RangeCounter:
    """已合并区间的长度前缀和，可在 O(log n) 内算出区间内被占长度。

    这样把"某段报价里有多少已排定/已申请叶码"变成区间运算，而不是逐号扫描。
    """

    __slots__ = ("starts", "ends", "prefix")

    def __init__(self, intervals: list[tuple[int, int]]):
        self.starts = [start for start, _ in intervals]
        self.ends = [end for _, end in intervals]
        prefix = [0]
        total = 0
        for start, end in intervals:
            total += end - start + 1
            prefix.append(total)
        self.prefix = prefix

    def count(self, low: int, high: int) -> int:
        if low > high or not self.starts:
            return 0
        first = bisect_left(self.ends, low)
        if first >= len(self.ends):
            return 0
        last = bisect_right(self.starts, high) - 1
        if last < first or last < 0:
            return 0
        total = self.prefix[last + 1] - self.prefix[first]
        if self.starts[first] < low:
            total -= low - self.starts[first]
        if self.ends[last] > high:
            total -= self.ends[last] - high
        return total


def interval_length(intervals: list[tuple[int, int]]) -> int:
    return sum(end - start + 1 for start, end in intervals)


def codes_to_ranges(
    codes: list[int], low: int = 1, high: int | None = None
) -> list[tuple[int, int]]:
    """把叶码列表收成连续区间，避免逐个叶码参与后续运算。

    叶码只做一次排序，随后按下标成段；计算缺叶、余额和报价覆盖时全部
    以区间与区间的并/交/长度来处理。
    """
    usable = sorted(
        code
        for code in codes
        if isinstance(code, int)
        and not isinstance(code, bool)
        and code >= low
        and (high is None or code <= high)
    )
    if not usable:
        return []
    merged: list[list[int]] = [[usable[0], usable[0]]]
    for code in usable[1:]:
        if code <= merged[-1][1] + 1:
            if code > merged[-1][1]:
                merged[-1][1] = code
        else:
            merged.append([code, code])
    return [(start, end) for start, end in merged]


def intersect_intervals(
    a_low: int, a_high: int, intervals: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """单个区间与已合并区间列表的交集。"""
    result: list[tuple[int, int]] = []
    for start, end in intervals:
        if end < a_low:
            continue
        if start > a_high:
            break
        low = max(start, a_low)
        high = min(end, a_high)
        if low <= high:
            result.append((low, high))
    return result


# ---------------------------------------------------------------------------
# 从册序取已排定叶码
# ---------------------------------------------------------------------------


def arranged_codes_from_analysis(analysis: dict[str, Any]) -> list[int]:
    """已排定原叶的叶码，含叶串顺推/倒推得到的推定叶码。

    叶串有矛盾等异常时 display_code 可能为空，退回该叶直接录入的叶码。
    """
    codes: list[int] = []
    for chain in analysis.get("chains") or []:
        for leaf in chain.get("leaves") or []:
            code = leaf.get("display_code")
            if not (isinstance(code, int) and not isinstance(code, bool) and code > 0):
                code = leaf.get("direct_code")
            if isinstance(code, int) and not isinstance(code, bool) and code > 0:
                codes.append(code)
    return codes


def applied_intervals(applications: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """已发申请影印的叶码区间：按每单实际整段申请的范围取并集。"""
    pairs: list[tuple[int, int]] = []
    for application in applications:
        selected = application.get("selected")
        if isinstance(selected, list):
            for quote in selected:
                if not isinstance(quote, dict):
                    continue
                start = to_int(quote.get("start"))
                end = to_int(quote.get("end"))
                if start is not None and end is not None and start <= end:
                    pairs.append((start, end))
        else:
            covered = application.get("covered")
            if isinstance(covered, list):
                for pair in covered:
                    if (
                        isinstance(pair, (list, tuple))
                        and len(pair) == 2
                        and isinstance(pair[0], int)
                        and isinstance(pair[1], int)
                    ):
                        pairs.append((pair[0], pair[1]))
    return pairs


# ---------------------------------------------------------------------------
# 估值与挑选
# ---------------------------------------------------------------------------


def _prepare_quotes(
    quotes: list[dict[str, Any]],
    last_code: int,
    blocked: RangeCounter,
    missing_ranges: list[tuple[int, int]],
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for index, quote in enumerate(quotes):
        start = quote["start"]
        end = quote["end"]
        clipped_low = max(start, 1)
        clipped_high = min(end, last_code)
        if clipped_low <= clipped_high:
            segment = (clipped_low, clipped_high)
            missing_count = (clipped_high - clipped_low + 1) - blocked.count(
                clipped_low, clipped_high
            )
            covered_ranges = intersect_intervals(
                clipped_low, clipped_high, missing_ranges
            )
            in_range = True
        else:
            segment = None
            missing_count = 0
            covered_ranges = []
            in_range = False
        prepared.append(
            {
                "index": index,
                "institution": quote["institution"],
                "start": start,
                "end": end,
                "price": quote["price"],
                "segment": segment,
                "in_range": in_range,
                "missing_count": missing_count,
                "covered_ranges": covered_ranges,
            }
        )
    return prepared


def _cover_count(
    segments: list[tuple[int, int]], blocked: RangeCounter
) -> int:
    return sum(
        (end - start + 1) - blocked.count(start, end) for start, end in segments
    )


def selection_coverage(
    prepared: list[dict[str, Any]],
    indices: list[int],
    blocked: RangeCounter,
    missing_ranges: list[tuple[int, int]],
) -> dict[str, Any]:
    """给定报价序号，按当前已占叶码算出整组实际能补的叶码与金额。

    重叠区间只算一次；金额是所选各份报价的实际整段价之和。
    """
    segments: list[tuple[int, int]] = []
    amount = 0
    for index in indices:
        quote = prepared[index]
        amount += quote["price"]
        if quote["segment"] is not None:
            segments.append(quote["segment"])
    merged = merge_intervals(segments)
    filled = _cover_count(merged, blocked)
    upper = max((end for _, end in missing_ranges), default=0)
    covered = clip_intervals(
        [
            pair
            for low, high in merged
            for pair in intersect_intervals(low, high, missing_ranges)
        ],
        1,
        upper,
    )
    return {
        "amount": amount,
        "filled_count": filled,
        "segments": merged,
        "covered_ranges": covered,
    }


def choose_quotes(
    prepared: list[dict[str, Any]],
    balance: int,
    blocked: RangeCounter,
) -> dict[str, Any] | None:
    """在余额内挑一组报价。

    报价只能整段取；重叠只算一次。目标依次为：
    能补缺叶数最多、总价最低、份数最少、报价录入序号从小到大。

    报价至多 18 份，因此枚举"选/不选"的报价组合（至多 2^18 种）即可，
    与叶码多少、预算金额无关。同段同价的后一份报价不会比前一份更优，
    直接跳过以收窄组合。
    """
    if balance < 0 or not prepared:
        return None

    usable = [
        q for q in prepared if q["segment"] is not None and q["missing_count"] > 0
    ]
    if not usable:
        return None

    signatures: dict[tuple, int] = {}
    redundant: list[bool] = []
    for quote in prepared:
        signature = (quote["segment"], quote["price"])
        redundant.append(signature in signatures)
        signatures.setdefault(signature, quote["index"])

    best: dict[str, Any] | None = None
    n = len(prepared)

    def key_of(count: int, amount: int, indices: list[int]) -> tuple:
        return (-count, amount, len(indices), tuple(indices))

    def search(
        start: int,
        segments: list[tuple[int, int]],
        count: int,
        amount: int,
        indices: list[int],
    ) -> None:
        nonlocal best
        if indices and count > 0:
            key = key_of(count, amount, indices)
            if best is None or key < best["key"]:
                best = {
                    "key": key,
                    "indices": list(indices),
                    "amount": amount,
                    "filled_count": count,
                    "segments": list(segments),
                }

        if amount > balance:
            return
        for position in range(start, n):
            quote = prepared[position]
            if redundant[position]:
                continue
            segment = quote["segment"]
            if segment is None or quote["missing_count"] <= 0:
                continue
            price = quote["price"]
            if amount + price > balance:
                continue
            # 新覆盖数 = 本段缺叶数 - 与已选区间重叠的缺叶数（重叠只算一次）
            overlap_missing = sum(
                (high - low + 1) - blocked.count(low, high)
                for low, high in _overlap_segments(segment, segments)
            )
            new_count = count + quote["missing_count"] - overlap_missing
            new_segments = merge_intervals([*segments, segment])
            search(
                position + 1,
                new_segments,
                new_count,
                amount + price,
                [*indices, quote["index"]],
            )

    search(0, [], 0, 0, [])
    return best


def _overlap_segments(
    segment: tuple[int, int], intervals: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    return intersect_intervals(segment[0], segment[1], intervals)


def plan_token(
    *,
    volume_id: int,
    last_code: int,
    budget: int,
    balance: int,
    missing_ranges: list[tuple[int, int]],
    applications: list[dict[str, Any]],
    quotes: list[dict[str, Any]],
    selection: dict[str, Any] | None,
) -> str:
    """把本次试算的全部依据压成一个短指纹，供确认时复核。"""
    payload = {
        "v": 1,
        "volume_id": volume_id,
        "last_code": last_code,
        "budget": budget,
        "balance": balance,
        "missing_ranges": [[a, b] for a, b in missing_ranges],
        "applications": [
            {
                "id": application.get("id"),
                "amount": application.get("amount"),
                "selected": [
                    [q.get("institution"), q.get("start"), q.get("end"), q.get("price")]
                    for q in (application.get("selected") or [])
                    if isinstance(q, dict)
                ],
            }
            for application in applications
        ],
        "quotes": [
            [q["institution"], q["start"], q["end"], q["price"]]
            for q in quotes
        ],
        "selection": (
            None
            if selection is None
            else {
                "indices": selection["indices"],
                "amount": selection["amount"],
                "filled_count": selection["filled_count"],
                "covered_ranges": [
                    [a, b] for a, b in selection["covered_ranges"]
                ],
            }
        ),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def selection_key(volume_id: int, selected_quotes: list[dict[str, Any]]) -> str:
    """同一卷、同一组被选报价 -> 同一个幂等键（重复确认只返回原单）。"""
    payload = {
        "v": 1,
        "volume_id": volume_id,
        "selected": sorted(
            [
                [
                    quote.get("institution"),
                    quote.get("start"),
                    quote.get("end"),
                    quote.get("price"),
                ]
                for quote in selected_quotes
                if isinstance(quote, dict)
            ],
        ),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_plan(
    *,
    volume_id: int,
    last_code: int,
    budget: int,
    occupied_codes: list[int],
    applications: list[dict[str, Any]],
    quotes: list[dict[str, Any]],
) -> dict[str, Any]:
    """由最新册序、已发申请、余额与报价算出补配方案。

    quotes 须先经 normalize_quotes。返回值同时包含逐份报价的可补情况、
    被选中整组、应付金额、能补区间和 plan_token。
    """
    last_code = int(last_code)
    budget = int(budget)

    arranged_ranges = codes_to_ranges(occupied_codes, 1, last_code)
    applied_pairs = clip_intervals(
        applied_intervals(applications), 1, last_code
    )
    blocked_intervals = merge_intervals([*arranged_ranges, *applied_pairs])
    missing_ranges = complement(blocked_intervals, 1, last_code)
    blocked = RangeCounter(blocked_intervals)

    spent = sum(
        int(a.get("amount") or 0)
        for a in applications
        if isinstance(a.get("amount"), int) and not isinstance(a.get("amount"), bool)
    )
    balance = budget - spent

    prepared = _prepare_quotes(quotes, last_code, blocked, missing_ranges)
    best = choose_quotes(prepared, balance, blocked)

    selection: dict[str, Any] | None = None
    if best is not None:
        selected_quotes = [quotes[i] for i in best["indices"]]
        coverage = selection_coverage(
            prepared, best["indices"], blocked, missing_ranges
        )
        selection = {
            "indices": best["indices"],
            "quotes": [
                {
                    "institution": q["institution"],
                    "start": q["start"],
                    "end": q["end"],
                    "price": q["price"],
                }
                for q in selected_quotes
            ],
            "amount": coverage["amount"],
            "filled_count": coverage["filled_count"],
            "covered_ranges": [[a, b] for a, b in coverage["covered_ranges"]],
            "balance_after": balance - coverage["amount"],
            "quote_count": len(selected_quotes),
        }

    token = plan_token(
        volume_id=volume_id,
        last_code=last_code,
        budget=budget,
        balance=balance,
        missing_ranges=missing_ranges,
        applications=applications,
        quotes=quotes,
        selection=selection,
    )

    selected_indices = set(selection["indices"]) if selection else set()
    quote_details: list[dict[str, Any]] = []
    for item in prepared:
        quote_details.append(
            {
                "index": item["index"],
                "institution": item["institution"],
                "start": item["start"],
                "end": item["end"],
                "price": item["price"],
                "in_range": item["in_range"],
                "missing_count": item["missing_count"],
                "covered_ranges": [[a, b] for a, b in item["covered_ranges"]],
                "affordable": item["price"] <= balance,
                "selected": item["index"] in selected_indices,
            }
        )

    return {
        "volume_id": volume_id,
        "last_code": last_code,
        "budget": budget,
        "spent": spent,
        "balance": balance,
        "arranged_ranges": [[a, b] for a, b in arranged_ranges],
        "arranged_count": interval_length(arranged_ranges),
        "applied_ranges": [[a, b] for a, b in applied_pairs],
        "applied_count": interval_length(applied_pairs),
        "blocked_ranges": [[a, b] for a, b in blocked_intervals],
        "missing_ranges": [[a, b] for a, b in missing_ranges],
        "missing_count": interval_length(missing_ranges),
        "quotes": quote_details,
        "selection": (
            None
            if selection is None
            else selection
        ),
        "plan_token": token,
    }

