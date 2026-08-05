"""调用 Qwen-VL (阿里云百炼 DashScope, OpenAI兼容接口) 从客户上传的证件/文件里
提取结构化字段。

设计原则（跟 field_utils.py 顶部注释呼应）：每个客户上传的资料格式都不一样，
提取逻辑必须让AI自己理解语义去对应字段，不能写死模板/固定位置去抠数据。
本文件只负责"AI怎么问、怎么解析JSON"，格式修复/校验交给 field_utils.py 的
确定性兜底函数。
"""

import base64
import json
import mimetypes
import os
import re
from io import BytesIO
from pathlib import Path

import fitz  # PyMuPDF
import httpx
from openai import OpenAI

import field_utils

DASHSCOPE_MODEL = os.environ.get("DASHSCOPE_MODEL", "qwen3-vl-plus")
DASHSCOPE_BASE_URL = os.environ.get(
    "DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
)

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(
            api_key=os.environ["DASHSCOPE_API_KEY"],
            base_url=DASHSCOPE_BASE_URL,
            # 本机开发环境有常驻SOCKS代理会拦截这个请求，必须显式关掉环境变量代理
            http_client=httpx.Client(trust_env=False),
        )
    return _client


def _pdf_first_page_to_png_bytes(path: Path) -> bytes:
    doc = fitz.open(path)
    page = doc.load_page(0)
    longest = max(page.rect.width, page.rect.height)
    # 分辨率上限调高，证件上的小字（签发机关/地址）在放大后更容易被模型看清
    zoom = min(4.0, max(0.5, 2800 / longest)) if longest else 1.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    return pix.tobytes("png")


def _heic_to_jpeg_bytes(path: Path) -> bytes:
    import pillow_heif
    from PIL import Image

    heif_file = pillow_heif.read_heif(str(path))
    image = Image.frombytes(heif_file.mode, heif_file.size, heif_file.data)
    buf = BytesIO()
    image.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _load_content_block(path: Path) -> dict:
    """把一个上传文件转成 Qwen-VL 能吃的 content block(base64 data URI)。"""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        data = _pdf_first_page_to_png_bytes(path)
        mime = "image/png"
    elif suffix in (".heic", ".heif"):
        data = _heic_to_jpeg_bytes(path)
        mime = "image/jpeg"
    else:
        data = path.read_bytes()
        mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    b64 = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


OCR_MODEL = os.environ.get("DASHSCOPE_OCR_MODEL", "qwen-vl-ocr")

_RAW_OCR_PROMPT = (
    "请把这张图片里出现的**每一处**文字原样抄录下来，一行一行列出来，不要做任何解读、"
    "归纳、翻译或格式转换，也不要因为已经抄了某几行显眼的内容（比如大标题、机读码）就"
    "提前结束——图片上通常有好几个区块的文字，都要抄，包括：标题/大字、每一个标签+对应"
    "内容（比如'姓名'/'Name'、'性别'/'Sex'、'国籍'/'Nationality'、'出生日期'/'Date of "
    "birth'、'出生地'/'Place of birth'、'证件号'、'签发日期'/'Date of issue'、'有效期'/"
    "'Date of expiry'、'签发机关'/'Authority'这类字段，逐个找、逐个抄，不要漏掉任何一个）、"
    "小字/角标、印章上的文字、二维码旁边的编号。如果图片里有机读码(MRZ，一串等长的大写"
    "字母/数字/'<'符号，通常在证件底部两行)，也要原样完整抄出来，一个字符都不能漏或猜，"
    "这段内容最后会被单独解码。抄完之后自己检查一遍：图片里看得到的每一个独立文字区块，"
    "抄录结果里是不是都有对应上，不要遗漏。"
)


def _ocr_raw_text(path: Path) -> str:
    """用DashScope专门的OCR模型（qwen-vl-ocr）逐字抄录一张图片/PDF首页的文字。

    专用OCR模型在纯字符识别准确率上比通用视觉理解模型更可靠（实测同一张护照，
    通用模型把机读码里的'S'看成'5'，OCR模型两次都读对了），但只认字、不做语义
    理解——理解/归纳交给 _call_model 的推理阶段去做，两者分工不越界。
    """
    content_block = _load_content_block(path)
    resp = _get_client().chat.completions.create(
        model=OCR_MODEL,
        max_tokens=1500,
        messages=[{"role": "user", "content": [{"type": "text", "text": _RAW_OCR_PROMPT}, content_block]}],
    )
    return resp.choices[0].message.content or ""


def _call_model_with_ocr_first(
    prompt: str,
    labeled_files: list[tuple[str, Path]],
    progress_cb=None,
) -> dict:
    """两阶段提取：先用OCR模型逐张图片老实抄字，再把抄好的文字（不是图片本身）交给
    推理模型做语义理解/字段归纳。

    progress_cb(percent: int)：每完成一份文件的OCR、以及最后的归纳推理调用，都会
    回调一次，percent是真实的完成进度（不是假动画），用于前端进度条显示。
    """
    total_steps = len(labeled_files) + 1  # 每份文件的OCR + 最后一次归纳推理
    completed_steps = 0

    def _report():
        if progress_cb:
            progress_cb(int(completed_steps / total_steps * 100))

    _report()

    content = [{"type": "text", "text": prompt}]
    for label, path in labeled_files:
        raw_text = _ocr_raw_text(path)
        content.append(
            {"type": "text", "text": f"以下是【{label}】的OCR原文（逐字抄录，未经解读）：\n{raw_text}"}
        )
        completed_steps += 1
        _report()

    resp = _get_client().chat.completions.create(
        model=DASHSCOPE_MODEL,
        max_tokens=3000,
        messages=[{"role": "user", "content": content}],
    )
    completed_steps += 1
    _report()

    raw_text = resp.choices[0].message.content or ""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return {"warnings": [f"模型未返回可解析的JSON，原始输出：{raw_text[:300]}"]}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"warnings": [f"模型返回的JSON解析失败，原始输出：{raw_text[:300]}"]}


# ---------------------------------------------------------------------------
# 持股公司文件提取
# ---------------------------------------------------------------------------

COMPANY_DOC_LABELS = {
    "aoa": "公司章程 AOA/AOI (Articles of Association/Incorporation)",
    "ci": "公司注册证书 CI (Certificate of Incorporation)",
    "br": "商业登记证 BR (Business Registration)",
    "nnc1": "NNC1/NAR1（周年申报表，含股东/董事/最终受益人信息）",
}

EXTRACT_COMPANY_PROMPT = """你正在阅读一家境外持股公司（很可能是香港公司）的注册文件，
可能包括公司章程(AOA/AOI)、注册证书(CI)、商业登记证(BR)、周年申报表(NNC1/NAR1，
香港公司注册处的股东/董事/最终受益人申报表)。这些文件具体是什么格式、排版、语言，
每个客户提供的都不一样，你需要自己理解每份文件的内容去找到对应信息，不要假设固定
位置。

请提取以下字段，只输出一个JSON对象，不要有任何其他文字说明：

{
  "holding_name": "公司全称，英文",
  "registration_no": "公司注册号",
  "incorporation_date": "成立日期，格式YYYY-MM-DD",
  "cep": "注册地址的邮编。如果这家公司注册地是香港：香港本身没有官方邮编系统，但国际
物流/中国邮政系统里通用'999077'作为香港的占位邮编（DHL等物流商遇到必填邮编字段时也是
用这个），这种情况直接填'999077'，不要留空，并在warnings里说明这是香港通用占位邮编、
不是真实精确邮编。如果注册地是其他有真实邮编系统的地区，就正常填文件上印的邮编。",
  "numero": "门牌号（纯数字/门牌号，不要带街道名）",
  "logradouro": "街道名（只要街道名本身，不能包含任何数字）",
  "bairro": "区/镇/乡（如果找不到对应概念，可以填最接近的行政区划，比如香港的'区'）",
  "cidade": "市/城市",
  "uf": "省/州。这不一定是巴西式的州代码——如果这家公司注册地本身没有'省/州'这个概念
（比如香港作为一个特别行政区没有巴西式UF的概念），就直接填这个地区的名称本身（比如
香港公司就填'Hong Kong'），不要留空，也不要编造一个巴西州代码硬凑。",
  "warnings": ["任何你不确定、找不到、或者存疑的地方都写在这里，每条一句话说清楚是哪个
字段、为什么不确定"]
}

地址拆分规则：logradouro只放街道/路名本身，不能带任何数字；门牌号/楼层/单元号等带数字
的部分放到numero；如果原文地址写法本身把门牌号和街道名连在一起（比如"2 Some Street"），
你要自己判断怎么正确拆开，不要把数字漏留在logradouro里。

如果四种文件里有些没有提供，就用你能拿到的文件尽力提取，找不到的字段留空字符串，不要
编造。
"""


def extract_company_docs(files: dict[str, Path], progress_cb=None) -> dict:
    """files: {"aoa": Path, "ci": Path, "br": Path, "nnc1": Path}，缺的key可以不传。

    progress_cb(percent: int)：真实分步进度回调，见 _call_model_with_ocr_first。
    """
    labeled = [
        (COMPANY_DOC_LABELS.get(key, key), path)
        for key, path in files.items()
        if path is not None
    ]
    fields = _call_model_with_ocr_first(EXTRACT_COMPANY_PROMPT, labeled, progress_cb=progress_cb)

    field_utils.repair_street_number(fields, "logradouro", "numero")
    field_utils.validate_logradouro(fields, "logradouro")
    field_utils.strip_symbols_from_code_fields(fields, "cep", "numero", "registration_no")

    return fields


# ---------------------------------------------------------------------------
# 个人（UBO / 法人代表）文件提取
# ---------------------------------------------------------------------------

PERSON_DOC_LABELS = {
    "id_front": "身份证正面",
    "id_back": "身份证背面",
    "passport": "护照",
    "cpf_certificate": "CPF个人税号证书（Comprovante de Inscrição - CPF）",
    "proof_of_address": "地址证明（水电煤/银行流水/信用卡账单）",
}

EXTRACT_PERSON_PROMPT = """你正在阅读一位自然人的证件资料，用于填写巴西公司注册的股东/
法人信息表。所有字段信息只从两份文件提取：身份证正面、身份证背面（中国身份证正反两面
信息不同——正面通常是姓名/性别/出生日期/住址/身份证号，背面通常是签发机关/有效期，两张
图都要看，互相配合着提取，不要只看正面就漏掉签发机关）、护照。CPF个人税号证书（这份文件
客户可能还没有，没提供就不用管，提供了也只用来读CPF号码）。**地址证明不是提取来源**，它
只是需要收集存档的资料，不用于提取任何字段——就算给了这份文件也不要从里面读取地址信息。
每个客户的证件版式、语言都不一样，你需要自己理解每份文件的内容去找到对应信息，不要假设
固定位置。

**在判断某个字段"无法识别"之前，请先仔细、逐字地看清楚图片里的每一处文字**——证件上的
字体通常是印刷体、有固定格式，即使图片有一定角度、反光或压缩痕迹，大多数情况下你依然
可以通过上下文（比如身份证号是18位数字、地址通常是"省+市+区/县+街道"这种固定结构）
合理推断出内容，不要因为图片不是完美清晰就轻易放弃、直接留空。只有在真的完全无法辨认
（比如整块被遮挡、图片本身损坏打不开）时才把某个字段标记为无法识别，并在warnings里
具体说明是哪个字段、卡在什么地方看不清。

**信息来源优先级：证件上直接印着的原文 > 护照MRZ解码 > 从身份证号码反推 > 纯猜测。**
每个字段都要先看对应证件上是不是已经直接印着答案——身份证正面有姓名/性别/民族/出生
日期/住址/身份证号，身份证背面有签发机关和有效期限，护照数据页几乎所有个人信息都齐全
（姓名/性别/国籍/出生日期/出生地/护照号/签发日期/有效期/签发机关）。这些能直接读到原文
的字段，必须直接抄原文，不要绕道从身份证号码解码反推（身份证号码里的地区码/出生日期
只应该在证件上确实没有直接给出对应信息时，才作为兜底手段去推断，并在warnings里说明
"这是从身份证号码反推的，不是证件上直接印的"）。id_issuing_authority（身份证签发机关）
必须从身份证背面直接读取原文再翻译成英文，不要凭空翻译一个通用说法。

**护照机读码(MRZ)解码规则，这是判断护照号/出生日期/有效期最权威的依据，优先级高于
数据页上部的印刷体**：MRZ在护照数据页底部，是两行等长的大写字母/数字/'<'组成的字符串。
第二行的固定结构（从左到右）是：护照号(9位，不足9位用'<'补齐) + 校验位(1位) + 国籍代码
(3位字母，比如CHN) + 出生日期(6位，YYMMDD) + 校验位(1位) + 性别(M/F) + 有效期至(6位，
YYMMDD) + 校验位(1位) + 个人号码 + 校验位。请你自己按这个结构切分、解码出护照号、出生
日期、有效期至，然后跟数据页印刷体上对应字段做比对：一致就放心使用；不一致以MRZ解码
结果为准（MRZ是定长机读格式，比自由排版的印刷体更不容易读错），并在warnings里说明"印刷体
显示X，MRZ解码为Y，本次采用MRZ结果"。注意MRZ不包含签发日期(date of issue)，这个字段
必须从数据页印刷体直接读取，没有机读码可以交叉核对，如果看不清就如实标记不确定。

请提取以下字段，只输出一个JSON对象，不要有任何其他文字说明：

{
  "surname": "姓，护照数据页姓名行上的姓氏部分（护照姓名通常写成'姓,名'或'姓 名'这种
姓在前的格式，比如'WU,ZHIJIE'里'WU'就是姓），只抄这一部分，不用管大小写、不用管顺序，
照抄护照上的字母就行",
  "given_name": "名，护照数据页姓名行上除了姓以外剩下的部分（比如'WU,ZHIJIE'里
'ZHIJIE'就是名，多字名连着抄，不要拆开加空格），只抄这一部分，不用管大小写",
  "cpf": "CPF税号，只有提供了CPF证书文件才填，没提供这份文件就留空字符串，不要编造",
  "nascimento": "出生日期，格式YYYY-MM-DD。如果提供了护照，按上面的MRZ解码规则，优先
用MRZ里解码出的出生日期，跟数据页印刷体的出生日期互相核对。",
  "passaporte": "护照号码。按上面的MRZ解码规则，优先用MRZ第二行解码出的护照号码，跟数据页
上部印刷体互相核对。字母和数字容易看混——尤其是字母'S'和数字'5'、字母'O'和数字'0'、字母'B'
和数字'8'，如果两处对不上，以MRZ解码结果为准，并在warnings里写清楚印刷体读到的是什么、
MRZ解码是什么、最终选了哪个。",
  "data_expedicao": "护照签发日期，格式YYYY-MM-DD。这个字段护照数据页上通常直接印着
（标签是'签发日期'或'Date of Issue'），只能直接读取这个原始印刷值。中国护照的日期经常是
'日 中文月份汉字/英文月份缩写 年'这种中英混排格式，比如'16 7月/JUL 2026'表示2026年7月16日，
看到这种格式不要因为它长得不像标准日期就跳过或误判成读不到，正常按'日-月-年'顺序解析就行。
**如果给你的资料里确实没有清楚印出这个字段（既不在护照印刷体、也不在MRZ里——MRZ本来就
不含签发日期），必须把这个字段留空字符串、并在warnings里说明'签发日期未在资料中找到'，
绝对不能用有效期反推、不能用其他任何文件（比如地址证明、身份证）上出现的日期去顶替或
估算——这个字段要么有原文依据，要么留空，不能编。**",
  "id_nacional": "身份证号码",
  "mae": "母亲姓名，如果证件上没有这个信息就留空，不要瞎编",
  "pai": "父亲姓名，如果证件上没有这个信息就留空，不要瞎编",
  "cep": "邮编。地址信息只来自身份证正面的'住址'栏（不是地址证明文件——地址证明只是
需要收集存档的资料，不用于提取任何字段内容）。身份证住址通常只精确到市/区/街道，没有
印邮编，你可以根据自己掌握的邮编知识，按这个市/区给一个该区大致范围内合理的邮编（比如
身份证地址写'深圳市龙华区'，可以填一个龙华区常见邮编区段内的号码），在warnings里注明
'邮编是根据行政区推算的大概值，请人工核实'。不要留空——留空对后续核对来说反而更麻烦，
一个大概但合理的邮编再加warning提示，比空白更有用。",
  "numero": "身份证住址栏里的门牌号（纯数字/门牌号部分，不要带街道名）",
  "logradouro": "身份证住址栏里的街道名（只要街道名本身，不能包含任何数字）",
  "bairro": "身份证住址栏里的区/镇/乡",
  "cidade": "身份证住址栏里的市/城市",
  "uf": "身份证住址栏里的省/州",
  "naturalidade": "出生地——这个字段必须直接抄护照数据页上'出生地点/Place of birth'
那一行的英文内容，不要从身份证号码解码地区码去推断，也不要读身份证上的'住址'一栏（那是
现居住登记地址，不是出生地，两者不能划等号）。护照上出生地通常只精确到省级，不用为了凑
城市信息去编。",
  "id_issuing_authority": "身份证签发机关，必须写英文，不能抄中文原文；有官方英文译名
就直接用，没有就自己准确翻译",
  "passport_issuing_authority": "护照签发机关，必须写英文；护照数据页上通常本来就印着
官方英文译名，优先直接抄这个",
  "warnings": ["任何你不确定、找不到、或者存疑的地方都写在这里，每条一句话说清楚是哪个
字段、为什么不确定"]
}

地址拆分规则：logradouro只放街道/路名本身，不能带任何数字；门牌号/楼层/单元号等带数字
的部分放到numero；如果原文地址写法本身把门牌号和街道名连在一起，你要自己判断怎么正确
拆开，不要把数字漏留在logradouro里。
"""


def extract_person_docs(files: dict[str, Path], role: str, progress_cb=None) -> dict:
    """files: {"id_front": Path, "id_back": Path, "passport": Path,
    "cpf_certificate": Path|None, "proof_of_address": Path}。role仅用于在warnings里
    标注上下文，不影响提取schema（UBO和法人的可提取字段集合本身是一样的，人工填字段的
    差异在前端/Excel映射层处理）。

    proof_of_address 只收集存档、不参与提取——所有字段信息只从身份证+护照读取，见
    EXTRACT_PERSON_PROMPT 顶部说明，这里特意把它从送进模型的文件列表里剔除，避免
    模型误读地址证明上的内容当作身份信息。

    progress_cb(percent: int)：真实分步进度回调，见 _call_model_with_ocr_first。
    """
    labeled = [
        (PERSON_DOC_LABELS.get(key, key), path)
        for key, path in files.items()
        if path is not None and key != "proof_of_address"
    ]
    # 两阶段提取：证件类文件字符准确率要求高（护照号/身份证号错一个字符就是大问题），
    # 先用专门的OCR模型逐张老实抄字，再让推理模型基于抄好的文字做归纳/MRZ解码，
    # 比让一个通用视觉模型同时"认字+理解"更准（实测同一张护照，两阶段方式护照号
    # 识别对了，单阶段方式两次都把'S'看成'5'）。
    fields = _call_model_with_ocr_first(EXTRACT_PERSON_PROMPT, labeled, progress_cb=progress_cb)
    fields["role"] = role

    # 姓名格式是硬性规则（名在前、姓在后、全大写、中间空格），不依赖AI输出稳定，
    # 由代码固定拼装，AI只需要分别认出surname/given_name是什么。
    fields["nome"] = field_utils.format_western_name(
        fields.get("given_name", ""), fields.get("surname", "")
    )

    field_utils.repair_street_number(fields, "logradouro", "numero")
    field_utils.validate_logradouro(fields, "logradouro")
    field_utils.check_authority_field_english(
        fields, "id_issuing_authority", "passport_issuing_authority"
    )
    field_utils.strip_symbols_from_code_fields(
        fields, "cep", "numero", "cpf", "passaporte", "id_nacional"
    )

    return fields


# ---------------------------------------------------------------------------
# 提交前的中文兜底翻译
# ---------------------------------------------------------------------------
# 证件提取的字段已经在提示词里要求AI输出英文（并有 field_utils 的CJK检测兜底），
# 但客户手动填写的字段（公司信息、婚姻状况备注等）完全有可能被客户直接打中文。
# 模板要求全部填英文，所以提交前统一扫一遍 client_data，凡是还带中文字符的value
# 都送一次翻译，人名类字段翻译成规范罗马拼音/护照拼写而不是逐字直译。

_CJK_ANY_RE = re.compile(r"[一-鿿]")

TRANSLATE_PROMPT = """以下是一个JSON对象，key是字段路径，value是客户表单里的原始内容，
其中一些是中文。这份表格最终要交给巴西政府/银行使用，所有内容必须是英文。翻译规则：
- 人名字段（比如姓名、父母姓名）转换成罗马拼音，顺序要反过来写成"名在前、姓在后"（西方
姓名顺序），姓和名之间留一个空格，全部大写。给的名字如果是多字名，多个字的拼音连着写
成一个词、不加空格。比如"李思思"（姓李、名思思）要转换成"SISI LI"，不是"Li Sisi"也不是
"LI SI SI"。不要逐字直译成英文意思。
- 地址、商业描述、备注等其他内容正常翻译成英文
- 已经是英文/葡语/数字/符号的value不用改动，原样返回
- key必须跟输入完全一致，只输出一个JSON对象，不要有任何其他文字说明

{payload}
"""


def translate_client_data_to_english(client_data: dict) -> dict:
    """扫描 client_data 里所有字符串字段，中文的送一次性翻译，其余原样返回。

    没有任何中文字段时直接返回原对象，不额外调用API。
    """
    flat: dict[str, str] = {}
    for block_key, block in client_data.items():
        if not isinstance(block, dict):
            continue
        for field_key, value in block.items():
            if isinstance(value, str) and _CJK_ANY_RE.search(value):
                flat[f"{block_key}.{field_key}"] = value

    if not flat:
        return client_data

    prompt = TRANSLATE_PROMPT.format(payload=json.dumps(flat, ensure_ascii=False, indent=2))
    resp = _get_client().chat.completions.create(
        model=DASHSCOPE_MODEL,
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    raw_text = resp.choices[0].message.content or ""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return client_data
    try:
        translated_flat = json.loads(match.group(0))
    except json.JSONDecodeError:
        return client_data

    result = {
        block_key: (dict(block) if isinstance(block, dict) else block)
        for block_key, block in client_data.items()
    }
    for path, translated_value in translated_flat.items():
        block_key, _, field_key = path.partition(".")
        if block_key in result and isinstance(result[block_key], dict):
            result[block_key][field_key] = translated_value

    return result


def translate_worksheet_column_to_english(ws, column: int) -> None:
    """扫描excel某一列所有行，凡是字符串值里带中文字符的（日期/数字这类天然不会
    命中，不需要单独排除），一律送翻译成英文，直接原地改写单元格的值。

    不管这格内容是客户数据填的，还是模板本身自带的说明文字（比如某个区块标题
    旁边的中文注释），只要还留着中文就会被这里兜住——不针对具体某一行/某个来源
    写死特例，模板以后改动也不用跟着改代码。没有任何中文时不额外调用API。
    """
    flat: dict[str, str] = {}
    for row in range(1, ws.max_row + 1):
        cell = ws.cell(row=row, column=column)
        value = cell.value
        if isinstance(value, str) and _CJK_ANY_RE.search(value):
            flat[str(row)] = value

    if not flat:
        return

    prompt = TRANSLATE_PROMPT.format(payload=json.dumps(flat, ensure_ascii=False, indent=2))
    resp = _get_client().chat.completions.create(
        model=DASHSCOPE_MODEL,
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    raw_text = resp.choices[0].message.content or ""
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if not match:
        return
    try:
        translated_flat = json.loads(match.group(0))
    except json.JSONDecodeError:
        return

    for row_str, translated_value in translated_flat.items():
        try:
            row = int(row_str)
        except ValueError:
            continue
        ws.cell(row=row, column=column, value=translated_value)
