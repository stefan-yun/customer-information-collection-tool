"""确定性校验/修复兜底函数。

设计原则：字段该怎么拆、怎么理解，交给 extract.py 里的 AI 提示词自己判断
（每个客户资料格式都不一样，不能靠这里的正则去"决定"怎么拆）。这个模块
只负责拦住AI输出里已知的、模式明确的错误，不替AI做主提取判断。
"""

import re

_CJK_RE = re.compile(r"[一-鿿]")
_DIGIT_RE = re.compile(r"\d")
_LEADING_NUM_RE = re.compile(r"^\s*(?:No\.?|N[oº]\.?|#)?\s*(\d+[A-Za-z]?)\s*[,\-]?\s*")
_TRAILING_NUM_RE = re.compile(r"[,\-]?\s*(?:No\.?|N[oº]\.?|#)?\s*(\d+[A-Za-z]?)\s*$")
_SYMBOL_STRIP_RE = re.compile(r"[^\w]")


def repair_street_number(fields: dict, street_key: str, number_key: str) -> None:
    """如果街道名里还残留门牌号(比如 'No. 2 Rua das Flores')，拆出来挪到门牌号字段。

    只在门牌号字段本身为空时才动手挪，避免覆盖AI已经拆好、放在正确字段的门牌号。
    就地修改 fields，不返回值。
    """
    street = (fields.get(street_key) or "").strip()
    if not street:
        return
    number_already_set = bool((fields.get(number_key) or "").strip())

    m = _LEADING_NUM_RE.match(street)
    if m and not number_already_set:
        fields[number_key] = m.group(1)
        fields[street_key] = street[m.end():].strip(" ,-")
        fields.setdefault("warnings", []).append(
            f"{street_key} 提取时把门牌号混进去了（开头'{m.group(1)}'），已自动拆到 {number_key}，请核对。"
        )
        return

    m = _TRAILING_NUM_RE.search(street)
    if m and not number_already_set:
        fields[number_key] = m.group(1)
        fields[street_key] = street[: m.start()].strip(" ,-")
        fields.setdefault("warnings", []).append(
            f"{street_key} 提取时把门牌号混进去了（结尾'{m.group(1)}'），已自动拆到 {number_key}，请核对。"
        )


def validate_logradouro(fields: dict, street_key: str) -> None:
    """LOGRADOURO(街道名)残留数字时报warning，不静默放过。"""
    street = (fields.get(street_key) or "").strip()
    if street and _DIGIT_RE.search(street):
        fields.setdefault("warnings", []).append(
            f"{street_key} 里仍然带数字（'{street}'），可能还有门牌号/单元号没拆干净，请人工核对。"
        )


def check_authority_field_english(fields: dict, *keys: str) -> None:
    """签发机关字段必须英文——命中中文字符就报warning，防止AI没听提示词漏翻译。"""
    for key in keys:
        value = fields.get(key) or ""
        if _CJK_RE.search(value):
            fields.setdefault("warnings", []).append(
                f"{key} 仍是中文（'{value}'），模板要求填英文，请人工翻译后再填。"
            )


def strip_symbols_from_code_fields(fields: dict, *keys: str) -> None:
    """CEP/NUMERO/CPF/PASSAPORTE/身份证号等代码类字段，去掉多余符号，只留字母数字。"""
    for key in keys:
        value = fields.get(key)
        if value:
            fields[key] = _SYMBOL_STRIP_RE.sub("", value)


def format_western_name(given_name: str, surname: str) -> str:
    """姓名格式固定规则：名在前、姓在后，全大写，中间一个空格（比如"吴志杰"拆成
    surname='WU'、given_name='ZHIJIE'后拼成"ZHIJIE WU"）。这是硬性格式规则，不依赖
    AI每次都正确输出反转+大写——AI只需要分别认出surname/given_name各是什么（护照上
    通常本来就是姓在前的顺序，照抄即可），最终格式统一由这里拼装，避免"反过来"这个
    动作本身在AI输出里不稳定。
    """
    given = (given_name or "").strip().upper()
    family = (surname or "").strip().upper()
    if given and family:
        return f"{given} {family}"
    return given or family


