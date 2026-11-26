"""Read logical pg_dump data without executing the uploaded SQL."""
from __future__ import annotations

import io
import re

from services.restore_error import RestoreError

IDENTIFIER = (
    r'(?:"(?:[^"\n]|"")+"|[A-Za-z_][\w$]*)(?:\.(?:"(?:[^"\n]|"")+"|[A-Za-z_][\w$]*))?'
)
COPY = re.compile(
    rf"^COPY\s+({IDENTIFIER})\s*\((.*?)\)\s+FROM\s+stdin\s*;$", re.I | re.S
)
INSERT = re.compile(
    rf"^INSERT\s+INTO\s+({IDENTIFIER})\s*(?:\((.*?)\))?\s+VALUES\s+(.*);$", re.I | re.S
)
def _identifier(value):
    parts = re.findall(r'"((?:[^"]|"")+)"|([\w$]+)', value)
    names = [
        quoted.replace('""', '"') if quoted else bare.lower() for quoted, bare in parts
    ]
    if len(names) == 2 and names[0] != "public":
        raise RestoreError("فقط schema عمومی public پشتیبانی می‌شود.")
    return names[-1]


def _columns(value):
    return [_identifier(item.strip()) for item in value.split(",")]


def _unescape(value):
    # PostgreSQL COPY text escapes, including octal byte sequences.
    def replace(match):
        escape = match.group(1)
        mapping = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
        if escape in mapping:
            return mapping[escape]
        if re.fullmatch(r"[0-7]{1,3}", escape):
            return chr(int(escape, 8))
        if escape.startswith("x") and len(escape) > 1:
            return chr(int(escape[1:], 16))
        return escape

    return re.sub(r"\\([0-7]{1,3}|x[0-9a-fA-F]{1,2}|.)", replace, value)


def _sql_values(value, standard_strings=True):
    """Only literal VALUES tuples; functions/subqueries are never evaluated."""
    value = value.strip()
    token = re.compile(
        r"\s*(?:((?:E'(?:[^'\\]|\\.|'')*')|(?:'(?:[^']|'')*'))|([-+]?\d+(?:\.\d+)?)|(NULL|TRUE|FALSE)|([(),]))",
        re.I | re.S,
    )
    position, rows, row, expecting_value = 0, [], None, True
    while position < len(value):
        match = token.match(value, position)
        if not match:
            raise RestoreError(
                "INSERT شامل عبارت غیر literal یا cast پشتیبانی‌نشده است."
            )
        position = match.end()
        string, number, keyword, punctuation = match.groups()
        if punctuation == "(":
            if row is not None:
                raise RestoreError("INSERT نامعتبر است.")
            row, expecting_value = [], True
        elif punctuation == ")":
            if row is None or expecting_value:
                raise RestoreError("INSERT نامعتبر است.")
            rows.append(row)
            row = None
        elif punctuation == ",":
            if row is not None:
                if expecting_value:
                    raise RestoreError("INSERT نامعتبر است.")
                expecting_value = True
        else:
            if row is None or not expecting_value:
                raise RestoreError("INSERT نامعتبر است.")
            if string:
                escaped = string[0].upper() == "E"
                item = string[2:-1] if escaped else string[1:-1]
                item = item.replace("''", "'")
                item = _unescape(item) if escaped or not standard_strings else item
            elif number:
                item = int(number) if "." not in number else float(number)
            else:
                item = None if keyword.upper() == "NULL" else keyword.upper() == "TRUE"
            row.append(item)
            expecting_value = False
    if row is not None or not rows:
        raise RestoreError("INSERT ناقص است.")
    return rows


class _SQLBuffer:
    """Linear-memory statement accumulation; no per-line rescanning."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.buffer = io.StringIO()
        self.size = 0
        self.nonspace = False
        self.last = ""

    def __bool__(self):
        return bool(self.size)

    def append(self, value):
        self.size += len(value)
        if self.size > 32 * 1024**2:
            raise RestoreError("یک دستور SQL بیش از حد بزرگ است؛ از COPY استفاده کنید.")
        self.buffer.write(value)
        self.nonspace = self.nonspace or bool(value.strip())
        self.last = value[-1:] or self.last

    def value(self):
        return self.buffer.getvalue()


def parse_dump(lines, add, column_order):
    statement, quoted, dollar, block_comment = _SQLBuffer(), False, None, False
    escaped_string, standard_strings = False, True
    postgres_dump, dump_complete = False, False
    create_columns = {}
    copy_target = None
    for line in lines:
        if not quoted and not dollar and not copy_target:
            postgres_dump |= line.strip() == "-- PostgreSQL database dump"
            dump_complete |= (
                line.strip() == "-- PostgreSQL database dump complete"
            )
        # --inserts emits no SQL for an empty table; pg_dump's
        # TABLE DATA header still identifies the complete snapshot.
        header = re.match(
            r"-- Data for Name: (\w+); Type: TABLE DATA; Schema: public;",
            line,
        )
        if header and not quoted and not dollar and not copy_target:
            add(header[1], [], None)
        if copy_target:
            if line.rstrip("\r\n") == "\\.":
                copy_target = None
                continue
            values = [
                None if item == r"\N" else _unescape(item)
                for item in line.rstrip("\r\n").split("\t")
            ]
            add(*copy_target, values)
            continue
        if not statement and line.lstrip().startswith("\\"):
            if not re.match(r"\\(?:un)?restrict\s+\w+\s*$", line.strip()):
                raise RestoreError("دستور psql در بک‌آپ پشتیبانی نمی‌شود.")
            continue
        i = 0
        while i < len(line):
            if block_comment:
                end = line.find("*/", i)
                if end < 0:
                    break
                block_comment, i = False, end + 2
                continue
            if dollar:
                end = line.find(dollar, i)
                if end < 0:
                    statement.append(line[i:])
                    break
                statement.append(line[i : end + len(dollar)])
                i, dollar = end + len(dollar), None
                continue
            char = line[i]
            if (
                quoted
                and escaped_string
                and char == "\\"
                and i + 1 < len(line)
            ):
                statement.append(line[i : i + 2])
                i += 2
                continue
            if not quoted and line[i : i + 2] == "--":
                break
            if not quoted and line[i : i + 2] == "/*":
                block_comment, i = True, i + 2
                continue
            if not quoted and char == "$":
                match = re.match(r"\$(?:[A-Za-z_]\w*)?\$", line[i:])
                if match:
                    dollar = match[0]
                    statement.append(dollar)
                    i += len(dollar)
                    continue
            if char == "'":
                if quoted and line[i : i + 2] == "''":
                    statement.append("''")
                    i += 2
                    continue
                if not quoted:
                    escaped_string = not standard_strings or bool(
                        statement and statement.last.upper() == "E"
                    )
                quoted = not quoted
            statement.append(char)
            i += 1
            if char != ";" or quoted:
                continue
            sql = statement.value().strip()
            statement.clear()
            match = COPY.match(sql)
            if match:
                copy_target = (_identifier(match[1]), _columns(match[2]))
                add(*copy_target, None)
            elif sql.upper().startswith("COPY"):
                raise RestoreError(
                    "فقط COPY متنی FROM stdin پشتیبانی می‌شود."
                )
            elif match := INSERT.match(sql):
                name = _identifier(match[1])
                columns = (
                    _columns(match[2])
                    if match[2]
                    else create_columns.get(name)
                )
                for values in _sql_values(match[3], standard_strings):
                    columns = columns or column_order(
                        name, len(values)
                    )
                    add(name, columns, values)
            elif sql.upper().startswith("INSERT"):
                raise RestoreError("INSERT غیر literal پشتیبانی نمی‌شود.")
            elif match := re.match(
                rf"CREATE TABLE\s+({IDENTIFIER})\s*\((.*)\);$",
                sql,
                re.I | re.S,
            ):
                name = _identifier(match[1])
                create_columns[name] = re.findall(
                    r'^\s*"?(\w+)"?\s+(?!KEY\b)', match[2], re.M
                )
            elif re.match(
                r"^(?:SET|SELECT\s+(?:pg_catalog\.)?setval|SELECT\s+pg_catalog.set_config|ALTER|CREATE|COMMENT|GRANT|REVOKE|DROP|BEGIN|COMMIT|END)\b",
                sql,
                re.I,
            ):
                setting = re.match(
                    r"SET standard_conforming_strings\s*=\s*(on|off)",
                    sql,
                    re.I,
                )
                if setting:
                    standard_strings = setting[1].lower() == "on"
            else:
                raise RestoreError(
                    "دستور SQL ناشناخته در فایل بک‌آپ وجود دارد."
                )
        if not quoted and statement and not statement.nonspace:
            statement.clear()
    if (
        copy_target
        or quoted
        or dollar
        or block_comment
        or statement.nonspace
    ):
        raise RestoreError("بک‌آپ ناقص یا بریده شده است.")
    if postgres_dump and not dump_complete:
        raise RestoreError(
            "نشانهٔ پایان دامپ PostgreSQL وجود ندارد؛ فایل ناقص است."
        )
