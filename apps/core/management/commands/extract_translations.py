"""Pure-Python management command to extract translatable strings into GNU .po files.

Works without system `xgettext`/`msgmerge` binaries. Supports:
  - templates/**/*.html: {% trans %}, {% translate %}, {% blocktrans %} (incl. {% plural %})
  - apps/**/*.py: _(), _l(), gettext(), gettext_lazy(), ngettext(), ngettext_lazy()
Preserves all existing translations when merging into locale/<lang>/LC_MESSAGES/django.po.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

TRANS_TAG_RE = re.compile(
    r"""\{%-?\s*(?:trans|translate)\s+(?P<quote>['"])(?P<text>(?:\\.|(?!(?P=quote)).)*)(?P=quote)(?:\s+[^%]*)?-?%\}""",
    re.DOTALL,
)

BLOCKTRANS_RE = re.compile(
    r"""\{%-?\s*(?:blocktrans|blocktranslate)(?P<args>[^%]*)-?%\}(?P<body>.*?)\{%-?\s*end(?:blocktrans|blocktranslate)\s*-?%\}""",
    re.DOTALL,
)

PLURAL_SPLIT_RE = re.compile(r"\{%-?\s*plural\s*-?%\}", re.DOTALL)
TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

PLURAL_HEADERS = {
    "de": "nplurals=2; plural=(n != 1);",
    "fr": "nplurals=2; plural=(n > 1);",
    "nl": "nplurals=2; plural=(n != 1);",
    "pl": "nplurals=3; plural=(n==1 ? 0 : n%10>=2 && n%10<=4 && (n%100<12 || n%100>14) ? 1 : 2);",
}


def po_escape(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\t", "\\t")
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def po_unescape(s: str) -> str:
    out = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == '"':
                out.append('"')
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_po(path: Path) -> tuple[dict[str, str], dict[tuple[str, str], dict[int, str]]]:
    """Parse existing singular and plural entries from a .po file."""
    if not path.exists():
        return {}, {}

    singulars: dict[str, str] = {}
    plurals: dict[tuple[str, str], dict[int, str]] = {}

    section: str | int | None = None
    cur_id: list[str] = []
    cur_id_plural: list[str] | None = None
    cur_str: list[str] = []
    cur_plural_strs: dict[int, list[str]] = {}

    def flush():
        nonlocal cur_id, cur_id_plural, cur_str, cur_plural_strs
        if cur_id:
            msgid = "".join(cur_id)
            if cur_id_plural is not None:
                plural_id = "".join(cur_id_plural)
                plurals[(msgid, plural_id)] = {
                    idx: "".join(parts) for idx, parts in sorted(cur_plural_strs.items())
                }
            else:
                singulars[msgid] = "".join(cur_str)
        cur_id = []
        cur_id_plural = None
        cur_str = []
        cur_plural_strs = {}

    plural_str_re = re.compile(r"^msgstr\[(\d+)\]\s+(\".*\")$")

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("msgid "):
            flush()
            section = "id"
            cur_id.append(po_unescape(line[6:].strip()[1:-1]))
        elif line.startswith("msgid_plural "):
            section = "id_plural"
            cur_id_plural = [po_unescape(line[13:].strip()[1:-1])]
        elif line.startswith("msgstr "):
            section = "str"
            cur_str.append(po_unescape(line[7:].strip()[1:-1]))
        elif (pm := plural_str_re.match(line)) is not None:
            idx = int(pm.group(1))
            section = idx
            cur_plural_strs.setdefault(idx, []).append(po_unescape(pm.group(2)[1:-1]))
        elif line.startswith('"') and line.endswith('"'):
            val = po_unescape(line[1:-1])
            if section == "id":
                cur_id.append(val)
            elif section == "id_plural" and cur_id_plural is not None:
                cur_id_plural.append(val)
            elif section == "str":
                cur_str.append(val)
            elif isinstance(section, int):
                cur_plural_strs.setdefault(section, []).append(val)
    flush()
    return singulars, plurals


def _normalize_blocktrans_part(part: str, trimmed: bool) -> str:
    if trimmed:
        part = re.sub(r"\s+", " ", part.strip())
    # Django escapes literal '%' to '%%' before turning {{ var }} into %(var)s
    part = part.replace("%", "%%")
    return TEMPLATE_VAR_RE.sub(r"%(\1)s", part)


def extract_from_template(path: Path) -> tuple[set[str], set[tuple[str, str]]]:
    text = path.read_text(encoding="utf-8")
    singulars: set[str] = set()
    plurals: set[tuple[str, str]] = set()

    for m in TRANS_TAG_RE.finditer(text):
        raw = m.group("text").replace('\\"', '"').replace("\\'", "'")
        if raw:
            singulars.add(raw)

    for m in BLOCKTRANS_RE.finditer(text):
        body = m.group("body")
        args = m.group("args") or ""
        trimmed = "trimmed" in args.split()
        parts = PLURAL_SPLIT_RE.split(body, maxsplit=1)
        if len(parts) == 2:
            s = _normalize_blocktrans_part(parts[0], trimmed)
            p = _normalize_blocktrans_part(parts[1], trimmed)
            if s and p:
                plurals.add((s, p))
        else:
            s = _normalize_blocktrans_part(parts[0], trimmed)
            if s.strip():
                singulars.add(s)

    return singulars, plurals


def _const_str(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def extract_from_python(path: Path) -> tuple[set[str], set[tuple[str, str]]]:
    singulars: set[str] = set()
    plurals: set[tuple[str, str]] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return singulars, plurals

    singular_funcs = {"_", "_l", "gettext", "gettext_lazy", "ugettext", "ugettext_lazy"}
    plural_funcs = {"ngettext", "ngettext_lazy", "ungettext", "ungettext_lazy"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = None
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name in singular_funcs and node.args:
                val = _const_str(node.args[0])
                if val:
                    singulars.add(val)
            elif name in plural_funcs and len(node.args) >= 2:
                s = _const_str(node.args[0])
                p = _const_str(node.args[1])
                if s and p:
                    plurals.add((s, p))
    return singulars, plurals


def format_po_string(prefix: str, value: str) -> str:
    if "\n" not in value:
        return f'{prefix} "{po_escape(value)}"'
    lines = [f'{prefix} ""']
    parts = value.split("\n")
    for idx, part in enumerate(parts):
        suffix = "\\n" if idx < len(parts) - 1 else ""
        if part or suffix:
            lines.append(f'"{po_escape(part)}{suffix}"')
    return "\n".join(lines)


class Command(BaseCommand):
    help = "Extract translatable strings into locale/<lang>/LC_MESSAGES/django.po without requiring xgettext."

    def handle(self, *args, **options):
        base_dir = Path(settings.BASE_DIR)
        all_singulars: set[str] = set()
        all_plurals: set[tuple[str, str]] = set()

        for tpl in sorted((base_dir / "templates").rglob("*.html")):
            s, p = extract_from_template(tpl)
            all_singulars.update(s)
            all_plurals.update(p)

        for py_file in sorted((base_dir / "apps").rglob("*.py")):
            if "migrations" in py_file.parts:
                continue
            s, p = extract_from_python(py_file)
            all_singulars.update(s)
            all_plurals.update(p)

        # Default ReactionType labels & dynamic labels
        all_singulars.update({"+1", "Applause", "Heart", "Insightful"})

        locale_dir = base_dir / "locale"
        langs = [code for code, _ in getattr(settings, "LANGUAGES", []) if code != "en"]

        for lang in langs:
            po_path = locale_dir / lang / "LC_MESSAGES" / "django.po"
            po_path.parent.mkdir(parents=True, exist_ok=True)
            existing_s, existing_p = parse_po(po_path)
            plural_rule = PLURAL_HEADERS.get(lang, "nplurals=2; plural=(n != 1);")
            nplurals = 3 if lang == "pl" else 2

            header = existing_s.get(
                "",
                (
                    "Project-Id-Version: Virtual Pipe Organ\n"
                    f"Language: {lang}\n"
                    "MIME-Version: 1.0\n"
                    "Content-Type: text/plain; charset=UTF-8\n"
                    "Content-Transfer-Encoding: 8bit\n"
                    f"Plural-Forms: {plural_rule}\n"
                ),
            )
            if "Plural-Forms:" not in header:
                header = header.rstrip("\n") + f"\nPlural-Forms: {plural_rule}\n"

            out_lines = [
                f"# Virtual Pipe Organ translations ({lang})",
                format_po_string("msgid", ""),
                format_po_string("msgstr", header),
                "",
            ]

            translated_count = 0
            for msgid in sorted(all_singulars):
                msgstr = existing_s.get(msgid, "")
                if msgstr:
                    translated_count += 1
                out_lines.append(format_po_string("msgid", msgid))
                out_lines.append(format_po_string("msgstr", msgstr))
                out_lines.append("")

            for s_id, p_id in sorted(all_plurals):
                forms = existing_p.get((s_id, p_id), {})
                if forms.get(0):
                    translated_count += 1
                out_lines.append(format_po_string("msgid", s_id))
                out_lines.append(format_po_string("msgid_plural", p_id))
                for idx in range(nplurals):
                    out_lines.append(format_po_string(f"msgstr[{idx}]", forms.get(idx, "")))
                out_lines.append("")

            po_path.write_text("\n".join(out_lines), encoding="utf-8")
            self.stdout.write(
                f"[{lang}] Extracted {len(all_singulars)} singular + {len(all_plurals)} plural strings "
                f"({translated_count} translated) -> {po_path}"
            )
