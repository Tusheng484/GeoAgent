"""Offline, fail-closed interpreter for the suitability conversation panel.

Only typed proposals leave this module. The caller owns parent/layer binding,
preview, confirmation, and execution; it must reset on scope changes.
"""

from decimal import Decimal, InvalidOperation
import re
import unicodedata


_NUMBER = r"(?:[+-]?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万点]+|半|half(?:\s+a)?)"
_LENGTH = r"(?:公里|千米|km\b|kilomet(?:er|re)s?\b|米|m\b|met(?:er|re)s?\b)"
_ANGLE = r"(?:°|度|degrees?\b|deg\b)"
_ROAD = r"(?:主要道路|主干道(?:路)?|主要公路|主路|main roads?\b|primary roads?\b)"
_RIVER = r"(?:河流|河道|rivers?\b)"
_BUILT = r"(?:已有建设用地|现有建设用地|已建成区|已经建设的地块|已建设(?:用地|地块|区域)|已建(?:设)?区|建设用地|existing development\b|(?:existing )?built[- ]up areas?\b|developed (?:areas?|land)\b)"
_AREA = r"(?:的?(?:候选)?(?:区域|地方|地块|用地|范围)|\s+(?:areas?|sites?|land))?"
_WITHIN = r"(?:以内|之内|范围内|内)"
_AT_MOST = r"(?:不超过|不大于|至多|最大为|小于等于|小于或等于|<=|≤)"
_EXCLUDE = r"(?:排除|剔除|避开|扣除|去掉|不要选|别选|不选|不能选|不在)"
_ENG_EXCLUDE = r"(?:exclude|avoid|omit|remove|do not select|don't select)\s+"
_CHANGE = r"(?:改为|改成|调整为|调整到|设为|设置为|设成|变更为)"


def _rx(pattern):
    return re.compile(pattern)


def _amount(unit):
    return rf"(?P<number>{_NUMBER})\s*(?P<unit>{unit})"


_SLOPES = (
    _rx(rf"坡度\s*(?:严格)?(?:小于|低于|不到|不足|<)\s*{_amount(_ANGLE)}\s*{_AREA}"),
    _rx(rf"(?:严格)?(?:小于|低于|不到|不足|<)\s*{_amount(_ANGLE)}\s*(?:的)?坡度"),
    _rx(rf"(?:a )?slope\s*(?:is\s+)?(?:strictly\s+)?(?:less than|under|below|<)\s*{_amount(_ANGLE)}\s*{_AREA}"),
)
_ROADS = (
    _rx(rf"(?:距(?:离)?|离)\s*{_ROAD}\s*(?:的?距离\s*)?{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"(?:距(?:离)?|离)\s*{_ROAD}\s*(?:的?距离\s*)?{_AT_MOST}\s*{_amount(_LENGTH)}\s*{_AREA}"),
    _rx(rf"{_ROAD}\s*(?:的?距离\s*)?{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"{_ROAD}\s*(?:的?距离\s*)?{_AT_MOST}\s*{_amount(_LENGTH)}\s*{_AREA}"),
    _rx(rf"within\s+{_amount(_LENGTH)}\s+(?:of|from)\s+(?:the\s+)?{_ROAD}\s*{_AREA}"),
    _rx(rf"distance\s+(?:to|from)\s+(?:the\s+)?{_ROAD}\s*(?:is\s+)?(?:no more than|at most|<=|≤)\s*{_amount(_LENGTH)}\s*{_AREA}"),
)
_ROAD_CHANGES = (
    _rx(rf"(?:把|将)?\s*(?:距(?:离)?\s*|离\s*)?{_ROAD}\s*(?:的?(?:最大)?距离\s*)?{_CHANGE}\s*(?:{_AT_MOST}\s*)?{_amount(_LENGTH)}\s*(?:{_WITHIN})?\s*{_AREA}"),
    _rx(rf"(?:change|set|update)\s+(?:the\s+)?(?:distance\s+to\s+(?:the\s+)?{_ROAD}|{_ROAD}\s+distance)\s+to\s+{_amount(_LENGTH)}"),
)
_RIVER_CLAUSE = rf"(?:距(?:离)?|离)\s*{_RIVER}\s*(?:的?距离\s*)?"
_RIVERS = (
    _rx(rf"{_EXCLUDE}\s*{_RIVER_CLAUSE}{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"{_EXCLUDE}\s*{_RIVER_CLAUSE}{_AT_MOST}\s*{_amount(_LENGTH)}\s*{_AREA}"),
    _rx(rf"{_EXCLUDE}\s*{_RIVER}\s*(?:周边|周围|旁边)?\s*{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"{_EXCLUDE}\s*{_RIVER}\s*{_amount(_LENGTH)}\s*(?:的?缓冲区)\s*{_AREA}"),
    _rx(rf"{_ENG_EXCLUDE}(?:(?:areas?|sites?|land)\s+)?within\s+{_amount(_LENGTH)}\s+(?:of|from)\s+(?:the\s+)?{_RIVER}\s*{_AREA}"),
    _rx(rf"(?:把|将)\s*{_RIVER}\s*(?:的?排除距离|的?缓冲距离|的?避让距离)\s*{_CHANGE}\s*{_amount(_LENGTH)}"),
    _rx(rf"(?:set|change)\s+(?:the\s+)?river\s+exclusion\s+(?:distance|buffer)\s+to\s+{_amount(_LENGTH)}"),
)
_BUILT_CLAUSE = _rx(
    rf"(?:(?:{_EXCLUDE}|{_ENG_EXCLUDE}|不要)\s*{_BUILT}(?:上|内)?\s*{_AREA}|"
    rf"(?:保留|只看|只选|仅选|仅保留)\s*(?:未建设(?:的)?|未开发(?:的)?|未建(?:的)?)\s*(?:区域|地方|地块|用地))"
)
_VAGUE = {
    "slope": _rx(rf"(?:坡度(?:较缓|要缓|小一点|要小|较小|低一点|阈值|限制)|(?:较缓|平缓)的?坡地|gentle slopes?)\s*{_AREA}"),
    "road": _rx(rf"(?:(?:距(?:离)?|离)?\s*{_ROAD}\s*(?:附近|旁边|周边|近一点|距离|要近)|(?:near|close to)\s+(?:the\s+)?{_ROAD})\s*{_AREA}"),
    "river": _rx(rf"(?:{_EXCLUDE}|{_ENG_EXCLUDE})\s*(?:距(?:离)?|离)?\s*{_RIVER}\s*(?:附近|周边|周围|旁边|近)?\s*{_AREA}"),
}
_RIVER_IN_REPLY = (
    _rx(rf"{_RIVER_CLAUSE}{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"{_RIVER}\s*(?:周边|周围)?\s*{_amount(_LENGTH)}\s*{_WITHIN}\s*{_AREA}"),
    _rx(rf"within\s+{_amount(_LENGTH)}\s+(?:of|from)\s+(?:the\s+)?{_RIVER}\s*{_AREA}"),
)
_INIT_PREFIX = _rx(
    r"(?:(?:在)?研究区(?:内|里|中)?\s*)?"
    r"(?:新建(?:一个)?(?:选址(?:任务)?|初选|初版)|重新选址|做(?:一个)?(?:选址(?:分析)?|初选|初版初选)|"
    r"开始(?:一个)?(?:选址|初选)|筛选出?|找出|找到|查找|寻找|选出|找(?!路|到))"
    r"\s*(?:(?:候选|合适|适合的)(?:区域|地块|用地)?\s*(?:满足|要求|条件(?:为|是)?)?|"
    r"(?:符合|满足)(?:以下)?(?:条件(?:的(?:区域|地块))?)?)?\s*[:：]?"
    r"|(?:start|create)\s+(?:a\s+)?(?:new\s+)?(?:baseline|suitability analysis)\b"
    r"|(?:find|select|identify)\s+(?:(?:suitable|candidate)\s+)?(?:areas?|sites?|land)"
    r"(?:\s+(?:in|within)\s+the\s+study\s+area)?(?:\s+with)?\b"
)
_EDIT_PREFIX = _rx(
    r"(?:在|基于)(?:刚才|上次|当前|上版|上一版|已有|现有)(?:的)?(?:结果|版本|方案)?"
    r"(?:的)?(?:基础上|之上|上)?\s*(?:再|还要|也要|进一步|追加|新增|继续)?\s*[:：]?"
    r"|(?:再|还要|也要|进一步|追加|新增|增加|添加)\s*"
    r"|(?:(?:based on|on)\s+the\s+(?:current|previous|selected)\s+(?:revision|result)\s*[:,]?\s*)?"
    r"(?:then|also|additionally|further)\b\s*"
    r"|(?:based on|on)\s+the\s+(?:current|previous|selected)\s+(?:revision|result)\b\s*"
)
_FILLER = _rx(r"^(?:(?:请帮我|麻烦帮我|请|帮我|我希望|我需要|我想要|我想|要求|条件是|条件为)\s*[:：]?\s*|(?:please|i (?:want|need)(?: you)? to)\s+)")
_SPLIT = _rx(r"[,，、;；:：。\n]+|(?<!\d)\.|\.(?!\d)|\b(?:and|then)\b(?=\s+(?:exclude|omit|avoid|change|update|within|slope|distance|find))|并且|同时|且(?!不确定)|并(?=排除|不选|剔除|避开|调整|修改|将|把|设为)")
_SCOPE_ONLY = _rx(r"(?:在)?研究区(?:内|里|中)?|(?:in|within)\s+(?:the\s+)?study area")
_STUDY_SCOPE_LEAD = _rx(r"(?:只看|只在|仅在|在)?研究区(?:内|里|中)\s*")
_VERSION_ID = _rx(r"(?<![a-z0-9_])v[0-9]+(?![a-z0-9_])|版本\s*[a-z0-9_-]+")
_ACCEPT_BUILT = _rx(r"(?:是|是的|对|要|排除|yes|yes please|please do)")
_CANCEL = _rx(r"(?:取消|取消这次分析|重置|重新开始|cancel|reset|start over)[!！。.]?")
_SUGGEST = "请一句话只描述一个选址任务或一组修改。支持坡度小于指定角度、主要道路距离上限、排除已建设用地，以及在所选父版本上调整道路距离或排除河流周边。"
_QUESTIONS = {
    "slope": "坡度必须严格小于多少度？例如：小于 15 度。",
    "road": "到主要道路的最大距离是多少？请给出单位，例如：500 米以内。",
    "exclude_built": "是否排除已有建设用地？本流程要求排除，请明确回答。",
    "river": "要排除距河流多远以内的区域？请给出单位，例如：100 米以内。",
}
_DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))


def _han_integer(value):
    if value and all(char in _DIGITS for char in value):
        return int("".join(str(_DIGITS[char]) for char in value))
    if not re.fullmatch(r"(?:[一二两三四五六七八九]千)?(?:零?[一二两三四五六七八九]百)?"
                        r"(?:零?[一二两三四五六七八九]?十)?(?:零?[一二三四五六七八九])?", value) or not value:
        raise ValueError("Unsupported numeral")
    total = current = 0
    for char in value:
        if char in _DIGITS:
            current = _DIGITS[char]
        else:
            total += (current or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            current = 0
    return total + current


def _decimal(value):
    if value == "半" or value.startswith("half"):
        return Decimal("0.5")
    if not re.search(r"[零〇一二两三四五六七八九十百千万点]", value):
        return Decimal(value)
    integral, dot, fraction = value.partition("点")
    if dot and (not fraction or any(char not in _DIGITS for char in fraction)):
        raise ValueError("Unsupported fractional numeral")
    if "万" in integral:
        head, tail = integral.split("万")
        whole = 10_000 * _han_integer(head) + (_han_integer(tail) if tail else 0)
    else:
        whole = _han_integer(integral)
    digits = "".join(str(_DIGITS[char]) for char in fraction)
    return Decimal(f"{whole}.{digits}" if dot else whole)


def _typed_number(match, slot):
    try:
        raw = match["number"]
        if len(raw) > 16:
            raise ValueError
        amount = _decimal(raw)
        unit = match["unit"]
        if unit in ("千米", "公里", "km") or unit.startswith("kilomet"):
            amount *= 1000
        # Match the backend bounds, and do not round distances when displayed
        # by the side panel's 2-decimal-place change controls.
        upper = 90 if slot == "slope" else 100_000
        if not 0 < amount <= upper or (slot != "slope" and amount % Decimal("0.01")):
            raise ValueError
        return int(amount) if amount == amount.to_integral_value() else float(amount)
    except (ArithmeticError, ValueError, InvalidOperation) as exc:
        limit = "大于 0 且不超过 90 度" if slot == "slope" else "0.01 到 100000 米，精确到厘米"
        raise ValueError(f"请提供{limit}的明确数值。") from exc


def _match_any(patterns, clause):
    return next((match for pattern in patterns if (match := pattern.fullmatch(clause))), None)


def _merge_parse(clause, awaiting):
    for slot, patterns, scope in (
        ("slope", _SLOPES, None), ("road", _ROADS, None), ("road", _ROAD_CHANGES, "apply"),
        ("river", _RIVERS, "apply"),
    ):
        if match := _match_any(patterns, clause):
            return slot, _typed_number(match, slot), scope
    if _BUILT_CLAUSE.fullmatch(clause) or (awaiting == "exclude_built" and _ACCEPT_BUILT.fullmatch(clause)):
        return "exclude_built", True, None
    for slot, pattern in _VAGUE.items():
        if pattern.fullmatch(clause):
            return slot, None, "apply" if slot == "river" else None
    if awaiting in ("slope", "road", "river"):
        unit = _ANGLE if awaiting == "slope" else _LENGTH
        pattern = rf"(?:{_AT_MOST}\s*|within\s+|不超过\s*)?" if awaiting != "slope" else r"(?:小于\s*|less than\s+|<\s*)?"
        suffix = rf"\s*(?:{_WITHIN})?" if awaiting != "slope" else ""
        reply = _rx(pattern + _amount(unit) + suffix)
        patterns = (reply, *_RIVER_IN_REPLY) if awaiting == "river" else (reply,)
        if match := _match_any(patterns, clause):
            return awaiting, _typed_number(match, awaiting), None
    return None


class Dialogue:
    """Collect one proposal at a time, without choosing defaults or GIS data."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._mode = None
        self._values = {}
        self._awaiting = None

    def propose(self, text: str, *, has_baseline: bool) -> dict:
        def question(message):
            return {"question": message}

        if not isinstance(text, str) or not 0 < len(text.strip()) <= 500:
            return question("请用不超过 500 字简述选址条件或修改。")
        text = unicodedata.normalize("NFKC", text).strip().casefold()
        if _CANCEL.fullmatch(text):
            self.reset()
            return question("已清空待补充的选址条件。")
        if _VERSION_ID.search(text):
            return question("当前对话会把上一版通过校验的结果作为父版本，请直接描述改动。")
        if "?" in text:
            return question("如果要制订分析，请用陈述句说明要设置的条件和数值。")

        parsed = {}
        scopes = set()
        clauses = [raw.strip().rstrip("!！").strip() for raw in _SPLIT.split(text) if raw.strip()]
        for clause in clauses:
            if not clause:
                continue
            while prefix := _FILLER.match(clause):
                clause = clause[prefix.end():].strip()
            if clause.startswith("and "):
                clause = clause[4:].strip()
            if not clause:
                continue
            if opener := _INIT_PREFIX.match(clause):
                scopes.add("init")
                clause = clause[opener.end():].strip()
            elif opener := _EDIT_PREFIX.match(clause):
                scopes.add("apply")
                clause = clause[opener.end():].strip()
            if lead := _STUDY_SCOPE_LEAD.match(clause):
                clause = clause[lead.end():].strip()
            if not clause or _SCOPE_ONLY.fullmatch(clause):
                continue
            # A bare scalar is only meaningful as the entire reply to the
            # exact previous prompt, never in a multi-clause instruction.
            try:
                result = _merge_parse(clause, self._awaiting if len(clauses) == 1 and not scopes else None)
            except ValueError as exc:
                return question(str(exc))
            if result is None:
                return question(_SUGGEST)
            slot, amount, scope = result
            if scope:
                scopes.add(scope)
            if slot in parsed and parsed[slot] != amount:
                return question(f"这一条消息含有同一条件的多个口径。{_QUESTIONS[slot]}")
            parsed[slot] = amount

        if len(scopes) > 1:
            return question("请先完成初版选址，再在所选父版本上单独修改河流或道路条件。")
        explicit = next(iter(scopes), None)
        if self._mode and explicit and explicit != self._mode:
            return question("还有一项待补充的分析。请先补全，或输入“取消”后开始另一项。")
        if not parsed and (not explicit or (self._values and self._awaiting is None)):
            return question(_SUGGEST)
        mode = self._mode or explicit
        if mode is None:
            if set(parsed) == {"road"} and has_baseline:
                return question("如果是修改，请说“把主要道路距离改为 500 米”；新任务请说“开始初选”。")
            mode = "init"
        if mode == "apply":
            if not has_baseline:
                return question("请先在本对话完成初选并通过校验，得到父版本后再输入修改。")
            if not set(parsed) <= {"river", "road"}:
                return question("对话修订只支持修改主要道路距离或排除河流周边。坡度及已建设用地条件不会改动。")
            if not (parsed or self._values):
                return question("要修改主要道路距离，还是排除距河流指定距离以内的区域？")

        self._mode = mode
        self._values.update(parsed)
        required = ("slope", "road", "exclude_built") if mode == "init" else tuple(self._values)
        self._awaiting = next((key for key in required if self._values.get(key) is None), None)
        if self._awaiting:
            return question(_QUESTIONS[self._awaiting])
        return {"action": mode, **self._values}
