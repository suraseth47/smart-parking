"""ตรวจคำแปลของหน้าสาธารณะ (web/static/js/public_i18n.js) ว่าทุกภาษามีครบทุกข้อความ

อ่านไฟล์ JS เป็นข้อความธรรมดา (ไม่ต้องใช้ Node.js) — ไฟล์เขียนรูปแบบ 1 บรรทัด = 1 ข้อความ
"""
import re
from pathlib import Path

I18N_FILE = Path(__file__).resolve().parents[1] / "web" / "static" / "js" / "public_i18n.js"
EXPECTED_LANGS = ["th", "en", "zh", "ru", "ko", "ja"]


def _source() -> str:
    return I18N_FILE.read_text(encoding="utf-8")


def parse_lang_codes(source: str) -> list[str]:
    """รหัสภาษาใน PUBLIC_LANGS ตามลำดับในเมนู"""
    block = source.split("const PUBLIC_LANGS = [", 1)[1].split("];", 1)[0]
    return re.findall(r'code: "([a-z]{2})"', block)


def parse_strings(source: str) -> dict[str, dict[str, str]]:
    """{ภาษา: {key: บรรทัดค่าดิบ}} จากก้อน STRINGS"""
    body = source.split("const STRINGS = {", 1)[1]
    result: dict[str, dict[str, str]] = {}
    for match in re.finditer(r"^  ([a-z]{2}): \{\n(.*?)^  \},", body, re.S | re.M):
        lang, block = match.group(1), match.group(2)
        result[lang] = dict(re.findall(r"^    (\w+): (.+?),?$", block, re.M))
    return result


def test_menu_has_all_six_languages():
    assert parse_lang_codes(_source()) == EXPECTED_LANGS


def test_every_language_has_every_key():
    strings = parse_strings(_source())
    assert sorted(strings) == sorted(EXPECTED_LANGS)
    base = set(strings["th"])
    for lang, table in strings.items():
        assert set(table) == base, f"{lang}: ขาด {base - set(table)} / เกิน {set(table) - base}"


def test_placeholders_kept_in_translation():
    strings = parse_strings(_source())
    for key, raw in strings["th"].items():
        expected = set(re.findall(r"\{\w\}", raw))
        for lang, table in strings.items():
            assert set(re.findall(r"\{\w\}", table[key])) == expected, f"{lang}.{key}"


def test_days_have_seven_entries():
    for lang, table in parse_strings(_source()).items():
        days = re.findall(r'"([^"]+)"', table["days"])
        assert len(days) == 7, lang


def test_no_empty_translation_except_suffix():
    for lang, table in parse_strings(_source()).items():
        for key, raw in table.items():
            if key == "timeSuffix":
                continue
            assert raw.strip() not in ('""', "''"), f"{lang}.{key}"
