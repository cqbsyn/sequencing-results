from dataclasses import dataclass
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from reference_metadata import feature_labels


@dataclass(frozen=True)
class Reference:
    filename: str
    label: str
    region: str


def load_mapping(path):
    if path is None:
        return {}
    workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        if "参考映射" not in workbook.sheetnames:
            raise ValueError("送样表缺少「参考映射」工作表")
        return _mapping_rows(workbook["参考映射"].values)
    finally:
        workbook.close()


def _text(value):
    return "" if value is None else str(value).strip()


def _mapping_rows(rows):
    columns = None
    mapping = {}
    for row in rows:
        values = [_text(value) for value in row]
        if columns is None:
            positions = {name.split("（", 1)[0].strip(): n for n, name in enumerate(values)}
            sample = next((positions[key] for key in ("样品名称", "样品或平板名") if key in positions), None)
            if sample is not None and "参考文件名" in positions:
                columns = (sample, positions["参考文件名"], positions.get("参考标记名"), positions.get("测序区域"))
            continue
        sample, filename, label, region = (values[n] if n is not None else "" for n in columns)
        if sample and filename:
            mapping.setdefault(sample, set()).add(Reference(filename, label, region))
    if columns is None:
        raise ValueError("参考映射缺少「样品名称」或「参考文件名」表头")
    return mapping


def resolve_reference(mapping, sample, order_folder, reference_folder):
    choices = choices_for(mapping, sample)
    if not choices:
        return None, "缺少参考映射"
    if len(choices) != 1:
        return None, "参考映射冲突"
    reference = next(iter(choices))
    filename = reference.filename
    if not re.fullmatch(r'[^\\/:*?"<>|]+\.dna', filename, re.IGNORECASE):
        return reference, "参考文件名无效"
    reference_path = next((folder / filename for folder in (order_folder / "参考文件", reference_folder)
                           if (folder / filename).is_file()), None)
    if reference_path is None:
        return reference, "找不到参考文件"
    if not reference.label and not reference.region:
        return reference, "缺少参考区段"
    if reference.label:
        try:
            matches = feature_labels(reference_path)[reference.label]
        except (OSError, ValueError, ParseError):
            return reference, "参考标注无法读取"
        if matches != 1:
            return reference, "参考标记找不到或不唯一"
    return reference, "参考映射齐全"


def choices_for(mapping, sample):
    plate = re.sub(r"-[0-9]+$", "", sample)
    return mapping.get(sample, mapping.get(plate, set()))


def find_mapping(folder, samples):
    if not samples:
        return None, {}, ""
    candidates = []
    for path in sorted(folder.glob("*.xlsx")):
        if path.name.startswith("~$"):
            continue
        try:
            values = load_mapping(path)
        except (OSError, ValueError, BadZipFile, InvalidFileException):
            continue
        if all(len(choices_for(values, sample)) == 1 for sample in samples):
            candidates.append((path, values))
    if len(candidates) == 1:
        return (*candidates[0], "")
    return None, {}, "有多份送样表匹配，请指定订单使用的送样表" if candidates else ""


def update_report(path, samples):
    changed = not path.exists()
    if path.exists():
        workbook = load_workbook(path, keep_links=False)
        if not {"比对", "加测", "返样"}.issubset(workbook.sheetnames):
            workbook.close()
            raise ValueError("现有结果工作簿缺少必要工作表")
    else:
        workbook = Workbook()
        workbook.active.title = "比对"
        workbook["比对"].append(["样品编号", "结果批次", "参考文件名", "参考标记名", "测序区域", "映射状态", "比对状态", "备注", "峰图文件", "可信比对"])
        workbook.create_sheet("加测").append(["样品编号", "平板", "入选原因", "引物序列", "处理状态", "备注", "结果批次"])
        workbook.create_sheet("返样").append(["样品编号", "返样材料", "处理状态", "备注", "结果批次"])
        for sheet in workbook:
            sheet.freeze_panes = "B2"

    try:
        sheet = workbook["比对"]
        indices = {cell.value: cell.row for cell in sheet["A"][1:] if cell.value}
        for sample, batches, reference, status in samples:
            row = indices.get(sample)
            if row is None:
                row = sheet.max_row + 1
            values = [sample, ", ".join(batches), reference.filename if reference else "",
                      reference.label if reference else "", reference.region if reference else "", status]
            for column, value in enumerate(values, 1):
                cell = sheet.cell(row, column)
                if (cell.value or "") != value or cell.data_type == "f":
                    cell.value = value
                    cell.data_type = "s"
                    changed = True
        if not changed:
            return
        save_report(workbook, path)
    finally:
        workbook.close()


def save_report(workbook, path):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as file:
            temporary = Path(file.name)
        workbook.save(temporary)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_comparison(path, reports):
    workbook = load_workbook(path, keep_links=False)
    try:
        sheet = workbook["比对"]
        fields = ("自动比对状态", "已覆盖位点", "目标长度", "差异位点数", "疑似缺失数", "骨架有可信匹配", "比对说明",
                  "基因起点匹配", "一致匹配位点", "匹配达到参考长度", "质量提示", "加测质量分级")
        columns = {cell.value: cell.column for cell in sheet[1] if cell.value}
        for field in fields:
            if field not in columns:
                columns[field] = sheet.max_column + 1
                sheet.cell(1, columns[field], field)
        for cell in sheet["A"][1:]:
            if cell.value in reports:
                values = reports[cell.value]
                for field in fields:
                    target = sheet.cell(cell.row, columns[field])
                    target.value = values.get(field)
                    if isinstance(target.value, str):
                        target.data_type = "s"
        save_report(workbook, path)
    finally:
        workbook.close()
