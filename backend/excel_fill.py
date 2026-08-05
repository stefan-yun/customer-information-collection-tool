"""把客户提交的数据写进 Annex I 模板的 E 列。

行号是直接用 openpyxl 读取真实模板核对过的，不是猜的（见 plan 文档）。只设置
cell.value，不碰字体/边框/合并单元格样式，格式保持模板原样。
"""

import os
from pathlib import Path

import openpyxl

import extract

SHEET_NAME = "Plan1"
VALUE_COLUMN = 5  # E列

TEMPLATE_PATH = Path(
    os.environ.get(
        "TEMPLATE_PATH",
        Path(__file__).resolve().parent.parent / "template" / "Annex I - New forms(1).xlsx",
    )
)

# 行号 -> client_data["company"] 里的字段key，按模板行3-18原样顺序
COMPANY_ROWS: list[tuple[int, str]] = [
    (3, "razao_social"),
    (4, "nome_fantasia"),
    (5, "site"),
    (6, "gmv_estimate"),
    (7, "revenue_scale"),
    (8, "tax_regime"),
    (9, "capital_social"),
    (10, "cnae_1"),
    (11, "cnae_2"),
    (12, "cnae_3"),
    (13, "cnae_4"),
    (14, "cnae_5"),
    (15, "cnae_6"),
    (16, "cnae_7"),
    (17, "cnae_8"),
    (18, "cnae_9"),
]

# 行号 -> client_data["holding"] 里的字段key，按模板行20-28原样顺序
HOLDING_ROWS: list[tuple[int, str]] = [
    (20, "holding_name"),
    (21, "registration_no"),
    (22, "incorporation_date"),
    (23, "cep"),
    (24, "numero"),
    (25, "logradouro"),
    (26, "bairro"),
    (27, "cidade"),
    (28, "uf"),
]

# 行号 -> client_data["ubo"] 里的字段key，按模板行30-49原样顺序
UBO_ROWS: list[tuple[int, str]] = [
    (30, "nome"),
    (31, "cpf"),
    (32, "nascimento"),
    (33, "passaporte"),
    (34, "data_expedicao"),
    (35, "id_nacional"),
    (36, "mae"),
    (37, "pai"),
    (38, "cep"),
    (39, "numero"),
    (40, "logradouro"),
    (41, "bairro"),
    (42, "cidade"),
    (43, "uf"),
    (44, "naturalidade"),
    (45, "estado_civil"),
    (46, "quotas"),
    (47, "celular"),
    (48, "email"),
    (49, "is_administrador"),
]

# 行号 -> client_data["administrador"] 里的字段key，按模板行51-69原样顺序
# 跟UBO字段结构几乎一样（同样有cpf/estado_civil/quotas/celular/email），只是没有
# UBO那个"是否兼任administrador"标记字段（administrador区块本身就是法人，不需要问）
ADMIN_ROWS: list[tuple[int, str]] = [
    (51, "nome"),
    (52, "cpf"),
    (53, "nascimento"),
    (54, "passaporte"),
    (55, "data_expedicao"),
    (56, "id_nacional"),
    (57, "mae"),
    (58, "pai"),
    (59, "cep"),
    (60, "numero"),
    (61, "logradouro"),
    (62, "bairro"),
    (63, "cidade"),
    (64, "uf"),
    (65, "naturalidade"),
    (66, "estado_civil"),
    (67, "quotas"),
    (68, "celular"),
    (69, "email"),
]


def build_administrador_from_ubo(ubo: dict) -> dict:
    """"法人跟UBO是同一人"时，从UBO的数据复制一份给administrador，去掉UBO专属字段。"""
    return {k: v for k, v in ubo.items() if k != "is_administrador"}


def fill_annex_i(client_data: dict, output_path: Path) -> Path:
    wb = openpyxl.load_workbook(TEMPLATE_PATH)
    ws = wb[SHEET_NAME]

    def write_block(block_key: str, row_map: list[tuple[int, str]]) -> None:
        block = client_data.get(block_key) or {}
        for row, field_key in row_map:
            ws.cell(row=row, column=VALUE_COLUMN, value=block.get(field_key, ""))

    write_block("company", COMPANY_ROWS)
    write_block("holding", HOLDING_ROWS)
    write_block("ubo", UBO_ROWS)
    write_block("administrador", ADMIN_ROWS)

    # 兜底：E列不管是客户数据填的还是模板本身自带的说明文字（比如E19），只要还带
    # 中文，一律翻译成英文——不针对某一格写死特例，模板以后改了/加了新说明文字
    # 也能兜住。
    extract.translate_worksheet_column_to_english(ws, VALUE_COLUMN)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
    return output_path
