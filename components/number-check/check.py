"""number-check: stop the work when the report holds a number that is not in the data.

usage: python check.py [input.json]

With no file named, the check reads its input from standard input. It writes one
JSON document to standard output. The exit code is 0 when that document says
"continue": true, and 1 otherwise. README.md holds the contract.

Each rule is a small function, so that the test can plant a defect in one rule
and prove that the cases catch it.
"""
import json
import re
import sys
import unicodedata
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation

# More digits than any number in a report or in the data needs, so that rounding
# a very large number is exact and never raises.
CONTEXT = Context(prec=1000, Emax=999999, Emin=-999999)

# The most problem lines that one output carries. The rest are counted.
MAX_MESSAGES = 50

# The characters of text kept on each side of an unsupported number.
CONTEXT_SIDE = 20

FIELDS = ("data", "report", "allow", "numbers_required", "ignore")

# A number followed by letters only, as in 5ms, 64GiB, 4am or 17deadlocks, is a number
# with a unit, and it is checked. Letters mixed with digits or an underscore, as in
# 2019R2 or 0x1A2B, make an identifier, and it is skipped. A magnitude scales the number
# (see MAGNITUDE_POWERS). An exponent (1e5) and a number word are not read: they are refused.
ORDINAL_SUFFIXES = frozenset(("st", "nd", "rd", "th"))

# k and M straight after a number, and the words after it with or without a space.
# A lower case m is minutes, so it never scales.
MAGNITUDE_POWERS = {"k": 3, "K": 3, "M": 6}
MAGNITUDE_WORDS = {"thousand": 3, "million": 6, "billion": 9}
MAGNITUDE_WORD = re.compile(r"[ \t]+(thousand|million|billion)(?![\w])", re.IGNORECASE)

# The report writes a rounded whole number only after one of these.
APPROXIMATION = re.compile(r"(?:\b(?:about|around|roughly|nearly)|~)[ \t]*$", re.IGNORECASE)
APPROXIMATE_POWERS = (-1, -2, -3)

# A four-digit year straight after one of these names is a product version.
PRODUCT_YEAR = re.compile(r"\b(?:SQL Server|Windows Server|Visual Studio)[ \t]+$", re.IGNORECASE)

# A string value in the data longer than this is free text, such as a query plan or
# query text. It holds too many numbers to support anything, so none are read.
LONG_STRING = 200

# A number line "1. Blocking" or "2) CPU" is a list marker, not a claim. Up to three digits,
# at the start of a line, and a space after the dot or the parenthesis.
LIST_MARKER = re.compile(r"^[ \t]*(?P<n>[0-9]{1,3})[.)][ \t]", re.MULTILINE)

NOTE_WORD = "write it in digits"
NOTE_EXPONENT = "write it out"
NOTE_DIGITS = "write it in the digits 0 to 9"
NOTE_SEPARATOR = "write the number with no separator"
# #346: a line break between two digits is a real one as often as a drawn space, so the advice for it is LF.
# #355: U+0085, VT and FF are line breaks to a reader too, so they share the note.
NOTE_LINE_BREAK = "U+2028, U+2029, U+0085, U+000B and U+000C are other line break characters, so use LF (\\n) for a line break"

# A character outside ASCII that Unicode classes as a number: a decimal digit (U+FF19,
# U+0669), a letter number (U+2167) or another number (U+00B2, U+2460). The check cannot
# read it, so it is refused with the ASCII digits that touch it, and it is never supported,
# even when the data holds the same text.
NUMBER_CATEGORIES = frozenset(("Nd", "Nl", "No"))

# A format character (Cf: U+200B, U+00AD, U+2060) or a combining mark (Mn: U+0301, Me: U+20DD)
# shows the reader nothing between two digits, so 9, U+200B, 9 reads as 99. Next to an ASCII
# digit, on either side, it is refused with the digits that touch it, like a number character
# outside ASCII. Away from digits, as in an accent on a letter, it changes nothing.
# A private-use character (Co: U+E000 to U+F8FF and planes 15 and 16) counts too: a font
# can map it to nothing, and then 12, U+E000, 34 reads as 1234 (#317).
# An unassigned code point (Cn: U+0378, U+FFFE) and a lone surrogate (Cs: U+D800 to U+DFFF)
# count too: a renderer shows a box or nothing for them, and the check cannot tell which (#322).
# Cn is the category in the Unicode database of the running Python, so a code point that a
# later Unicode version assigns is refused only until that database knows it.
HIDDEN_CATEGORIES = frozenset(("Cf", "Mn", "Me", "Co", "Cn", "Cs"))

# A control character (Cc) shows the reader nothing too: U+0000 to U+001F, U+007F and U+0080
# to U+009F, ASCII ones included, so 12, U+0001, 34 reads as 1234. Each one is a hidden
# character, as above, apart from these three, which the reader sees as a gap or a line break.
VISIBLE_CONTROLS = frozenset("\t\n\r")

# Default_Ignorable_Code_Point, from DerivedCoreProperties.txt of Unicode 15.0.0. Python's
# unicodedata has no such property, so the ranges are written here. A renderer may show none of
# these, and some are not Cf, Mn or Me: the Hangul fillers U+115F, U+1160, U+3164 and U+FFA0 are
# letters (Lo), and U+2065 is unassigned (Cn). Each one is a hidden character, as above.
DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)

# A Hangul filler is a letter to the pattern, so 12, U+3164, 34 would read as an identifier and
# a filler before -5 would drop the sign. ASCII numbers are read in a copy of the text that has
# this character, which is no part of a word, a number or a space, in place of each default
# ignorable character. The positions do not change.
WORD_BREAK = "\x00"

# A space other than U+0020 between two ASCII digits, as in 1, U+202F, 234, reads as a thousands
# separator, and the check would read 1 and 234. It is refused with the digits on each side.
# This is every Zs character but U+0020, the blank U+2800, which is So, and the line separator
# U+2028 (Zl) and paragraph separator U+2029 (Zp), which a renderer can draw with no break (#335).
SEPARATOR_EXTRA = frozenset(("\u2800", "\u2028", "\u2029"))
# #346: the line and paragraph separators can be drawn as nothing, so they also hide beside a
# comma, a dot or a sign, as the hidden characters do.
LINE_SEPARATORS = frozenset(("\u2028", "\u2029"))
# #355: the characters that get the line break note. U+0085, VT and FF are hidden controls, not separator
# spaces, so they join a run as hidden characters do and only the note differs.
LINE_BREAKS = frozenset(("\u2028", "\u2029", "\u0085", "\u000b", "\u000c"))
SIGNS = "-+\u2212\u2013"

_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?![0-9])|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+"

# A date with a month name, in either order: Dec 5, December 4, 2026, 4 Dec 2026.
_DAY = r"[0-9]{1,2}"
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
MONTH_FIRST = _MONTH + r"[ \t]+" + _DAY + r"(?:st|nd|rd|th)?(?:,?[ \t]+[0-9]{4})?"
DAY_FIRST = _DAY + r"[ \t]+" + _MONTH + r"(?:,?[ \t]+[0-9]{4})?"

# Number words from two to ninety-nine, and hundred, thousand, million, billion and dozen. "one"
# is left out because prose uses it everywhere.
_UNITS = "one|two|three|four|five|six|seven|eight|nine"
_TEENS = "ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
_TENS = "twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety"
NUMBER_WORD = (
    r"(?i:(?:" + _TENS + r")(?:[- ](?:" + _UNITS + r"))?|" + _TEENS
    + r"|two|three|four|five|six|seven|eight|nine|hundred|thousand|million|billion|dozen)"
)

# A time is not read when a digit, or a colon and a digit, comes straight after it, because
# the digits belong to a longer string such as 04:05:7. A colon alone after a time is
# punctuation, as in "at 04:05:00: 4 calls", and the time is still a time.
#
# One pass over the text, left to right. A date, a time, a slashed date, a month-name date,
# a clock time or a dotted version is read before a number, so that the digits inside it are
# not read twice. A number never starts inside a word, so Srv2019, sp_who2 and Lab12_Lock
# hold no number. A number word and a number in scientific notation are found so that the
# check can refuse them: it cannot read them.
TOKEN_PATTERN = re.compile(
    r"(?P<date>(?<![\w.-])[0-9]{4}-[0-9]{2}-[0-9]{2}(?![0-9]))"
    r"|(?P<time>(?:(?<![\w.:])|(?<=[0-9]T))[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?(?:\.[0-9]+)?(?![0-9]|[:.][0-9]))"
    r"|(?P<dotted>(?<![\w.])[0-9]+(?:\.[0-9]+){2,})"
    r"|(?P<slash>(?<![\w./-])[0-9]{1,2}/[0-9]{1,2}(?:/[0-9]{2,4})?(?![0-9/]))"
    r"|(?P<monthdate>(?<![\w.])(?:" + MONTH_FIRST + r"|" + DAY_FIRST + r")(?!\w))"
    r"|(?P<clock>(?<![\w.:])[0-9]{1,2}[ \t]?(?i:am|pm)(?!\w))"
    r"|(?P<words>(?<![\w.])" + NUMBER_WORD + r"(?!\w))"
    r"|(?<![\w.])(?P<sign>[-+−]|(?<![^\s])–)?(?P<number>" + _NUMBER + r")"
    r"(?P<exp>[eE][+-]?[0-9]+(?!\w))?"
    r"(?P<percent>[ \t]?%|[ \t]+(?i:percent)\b)?(?P<glue>\w*)"
)


class InputProblem(Exception):
    """One value in the input is not valid."""


class Token:
    """One number, date, time or dotted version found in a text.

    kind is "number", "text" or "unreadable". A number has a value and a precision (the
    digits after the decimal point, as written, or minus the power of ten of a magnitude).
    approx is true when the report wrote about, around, roughly, nearly or ~ just before it.
    A text token is matched as text. An unreadable token is a number word or a number in
    scientific notation: the check cannot read it, so it is never supported, and note tells
    the writer what to do.
    """

    def __init__(
        self, kind, text, start, end, value=None, precision=0, percent=False, approx=False, note=""
    ):
        self.kind = kind
        self.text = text
        self.start = start
        self.end = end
        self.value = value
        self.precision = precision
        self.percent = percent
        self.approx = approx
        self.note = note


def parse_number(sign, digits):
    """The value and the precision of a number as written: sign, then digits like 1,234.50."""
    value = Decimal(digits.replace(",", ""))
    if sign in ("-", "−", "–"):
        value = -value
    precision = len(digits.split(".")[1]) if "." in digits else 0
    return value, precision


def is_identifier_glue(glue):
    """True when the characters straight after a number make it part of an identifier."""
    return bool(glue) and not glue.isalpha()


def is_ordinal(glue):
    """True for the letters of 2nd, 3rd and 4th."""
    return glue.lower() in ORDINAL_SUFFIXES


def is_product_year(before, digits):
    """True for a four-digit year straight after a product name, as in SQL Server 2019."""
    return len(digits) == 4 and digits.isdigit() and bool(PRODUCT_YEAR.search(before))


def is_approximate(before):
    """True when the text before a number ends in about, around, roughly, nearly or ~."""
    return bool(APPROXIMATION.search(before))


def magnitude(glue, text, end):
    """(power of ten, end of the magnitude in the text) for 5k, 3M, 3million and 3 million."""
    if glue in MAGNITUDE_POWERS:
        return MAGNITUDE_POWERS[glue], end
    if glue.lower() in MAGNITUDE_WORDS:
        return MAGNITUDE_WORDS[glue.lower()], end
    if not glue:
        found = MAGNITUDE_WORD.match(text, end)
        if found:
            return MAGNITUDE_WORDS[found.group(1).lower()], found.end()
    return 0, end


def overlaps(start, consumed_to):
    """True when a match starts inside text that an earlier token already took, as the word in 3 million."""
    return start < consumed_to


def is_foreign_number(char):
    """True for a character outside ASCII that Unicode classes as a number."""
    return ord(char) > 127 and unicodedata.category(char) in NUMBER_CATEGORIES


def is_default_ignorable(char):
    """True for a Default_Ignorable_Code_Point."""
    code = ord(char)
    return any(low <= code <= high for low, high in DEFAULT_IGNORABLE)


def is_control(char):
    """True for a control character other than tab, LF and CR, in ASCII or not."""
    return unicodedata.category(char) == "Cc" and char not in VISIBLE_CONTROLS


def is_hidden(char):
    """True for a format character, a combining mark, a control or a default ignorable one: the reader does not see it between two digits."""
    if is_control(char):
        return True
    if ord(char) <= 127:
        return False
    return unicodedata.category(char) in HIDDEN_CATEGORIES or is_default_ignorable(char)


def needs_scan(text):
    """False when the text can hold no refused run: ASCII with no control character but tab, LF and CR."""
    return not text.isascii() or any(is_control(char) for char in text)


def is_separator_space(char):
    """True for a space other than U+0020, which can read as a thousands separator between two digits."""
    return ord(char) > 127 and (unicodedata.category(char) == "Zs" or char in SEPARATOR_EXTRA)


def word_view(text):
    """The text with WORD_BREAK in place of each default ignorable character, so that none joins a number to a word."""
    if text.isascii():
        return text
    return "".join(WORD_BREAK if is_default_ignorable(char) else char for char in text)


def is_gap_char(char):
    """True for a character that can sit in a gap in a number: a separator space or a hidden character (#355)."""
    return is_separator_space(char) or is_hidden(char)


def is_digit(text, index):
    """True when text has an ASCII digit at index."""
    return 0 <= index < len(text) and "0" <= text[index] <= "9"


def digit_before_gap(text, index):
    """True when an ASCII digit is at index, or right before the gap characters that end at index (#355)."""
    while index >= 0 and is_gap_char(text[index]):
        index -= 1
    return is_digit(text, index)


def separator_end(text, index):
    """The end of the gap at index when it joins the digits and signs around it into one refused run. Else index.

    A gap is a run of separator spaces and hidden characters (#355), as one gap for every rule below, so two
    invisible characters in a row join where one does. It joins when an ASCII digit is on each side of it. A gap
    that holds a hidden character, U+2028 or U+2029 also joins in four more places (#346, #355), because a
    renderer can draw each as nothing: between a digit and a comma or a dot that touches another digit, between
    a comma or a dot that has a digit before it, past any gap, and a digit, between a sign and a digit or a dot and a digit, and
    between a dot and a digit when no letter, digit, underscore or dot comes before the dot, where the dot and the
    digit read as a number such as .5. A dot after a letter is the end of a sentence and does not join.
    """
    if index > 0 and is_gap_char(text[index - 1]):
        return index
    end = index
    while end < len(text) and is_gap_char(text[end]):
        end += 1
    if end == index or index == 0 or end == len(text):
        return index
    before, after = text[index - 1], text[end]
    if is_digit(text, index - 1) and is_digit(text, end):
        return end
    if not any(char in LINE_SEPARATORS or is_hidden(char) for char in text[index:end]):
        return index
    if before in SIGNS and (is_digit(text, end) or (after == "." and is_digit(text, end + 1))):
        return end
    if is_digit(text, index - 1) and after in ",." and is_digit(text, end + 1):
        return end
    if before in ",." and is_digit(text, end) and digit_before_gap(text, index - 2):
        return end
    if before == "." and is_digit(text, end) and not (index >= 2 and (text[index - 2].isalnum() or text[index - 2] in "_.")):
        return end
    return index


def is_run_char(char):
    """True for a character that can belong to a refused run: an ASCII digit, a foreign number character or a hidden one."""
    return "0" <= char <= "9" or is_foreign_number(char) or is_hidden(char)


def is_refused_run(run):
    """True when a run holds a number character outside ASCII, a separator space, or a hidden character and the ASCII digit it touches."""
    if any(is_foreign_number(char) or is_separator_space(char) for char in run):
        return True
    return any(is_hidden(char) for char in run) and any("0" <= char <= "9" for char in run)


def foreign_runs(text):
    """(start, end) of each run that the check refuses, with the ASCII digits and hidden characters touching it, and the separator spaces between its digits."""
    if not needs_scan(text):
        return []
    runs = []
    index = 0
    while index < len(text):
        if not is_run_char(text[index]) and separator_end(text, index) == index:
            index += 1
            continue
        start = index
        joined_gap = False
        while index < len(text):
            joined = separator_end(text, index)
            if joined != index:
                joined_gap = True
                index = joined
                continue
            if is_run_char(text[index]):
                index += 1
                continue
            break
        # A gap that joined is refused even when the run holds no ASCII digit, as in a sign, U+2060 and .5 (#355).
        if joined_gap or is_refused_run(text[start:index]):
            runs.append((start, index))
    return runs


def run_note(run):
    """The note for a refused run: digits 0 to 9 when it holds a number or hidden character that is not a line break, LF for a line break when one is the wrong character in it (#346, #355), or no separator when other spaces are."""
    if any((is_foreign_number(char) or is_hidden(char)) and char not in LINE_BREAKS for char in run):
        return NOTE_DIGITS
    if any(char in LINE_BREAKS for char in run):
        return NOTE_LINE_BREAK
    return NOTE_SEPARATOR


def named(text):
    """The text with each number, hidden or separator character outside ASCII written as U+XXXX, apart from a letter or digit beside it."""
    out = []
    after_name = False
    for char in text:
        if is_foreign_number(char) or is_hidden(char) or is_separator_space(char):
            if out and (after_name or out[-1][-1:].isalnum()):
                out.append(" ")
            out.append(f"U+{ord(char):04X}")
            after_name = True
            continue
        if after_name and char.isalnum():
            out.append(" ")
        out.append(char)
        after_name = False
    return "".join(out)


def find_tokens(text):
    """Every number, date, time, version and unreadable number in a text, in order."""
    runs = foreign_runs(text)
    tokens = [
        Token("unreadable", named(text[start:end]), start, end, note=run_note(text[start:end]))
        for start, end in runs
    ]
    for token in ascii_tokens(text):
        if not any(token.start < end and start < token.end for start, end in runs):
            tokens.append(token)
    return sorted(tokens, key=lambda token: token.start)


def ascii_tokens(text):
    """Every number, date, time, version and unreadable number written in ASCII, in order."""
    text = word_view(text)
    tokens = []
    markers = {found.start("n") for found in LIST_MARKER.finditer(text)}
    consumed_to = 0
    for match in TOKEN_PATTERN.finditer(text):
        if match.group("words"):
            if not overlaps(match.start(), consumed_to):
                tokens.append(Token(
                    "unreadable", match.group(0), match.start(), match.end(), note=NOTE_WORD,
                ))
            continue
        kinds = ("date", "time", "dotted", "slash", "monthdate", "clock")
        if any(match.group(kind) for kind in kinds):
            tokens.append(Token("text", match.group(0), match.start(), match.end()))
            continue
        glue = match.group("glue")
        sign = match.group("sign") or ""
        if match.group("exp"):
            tokens.append(Token(
                "unreadable", match.group(0), match.start(), match.end(), note=NOTE_EXPONENT,
            ))
            consumed_to = match.end()
            continue
        if is_identifier_glue(glue) and not match.group("percent"):
            continue  # a number inside an identifier: 2019R2. A percent sign ends the number, as a space does (#56).
        if not sign and match.start() in markers:
            continue  # the 1. of a numbered list
        digits = match.group("number")
        percent = bool(match.group("percent"))
        if not percent and glue and is_ordinal(glue):
            continue  # 2nd, 3rd
        if not sign and not percent and not glue and is_product_year(text[:match.start()], digits):
            continue  # SQL Server 2019
        value, precision = parse_number(sign, digits)
        end = match.end() - len(glue)
        if not percent:
            power, magnitude_end = magnitude(glue, text, match.end())
            if power:
                value = value.scaleb(power, context=CONTEXT)
                precision -= power
                end = magnitude_end
        consumed_to = max(consumed_to, end)
        tokens.append(Token(
            "number", text[match.start():end], match.start(), end, value, precision, percent,
            is_approximate(text[:match.start()]),
        ))
    return tokens


def readable(tokens):
    """The tokens that the check can look for: numbers, dates, times and versions."""
    return [token for token in tokens if token.kind in ("number", "text")]


class Support:
    """What the report may use: the numbers of the data, and the data's own text."""

    def __init__(self):
        self.numbers = set()
        self.texts = []

    def add_text(self, text):
        self.texts.append(text)
        if len(text) > LONG_STRING:
            return  # free text: a plan or query text holds too many numbers to support any
        for token in find_tokens(text):
            if token.kind == "number":
                self.numbers.add(token.value)


    def add_list_length(self, items):
        """A count of the items of a list is supported: 3 deadlocks for a list of 3."""
        self.numbers.add(Decimal(len(items)))


def collect_data(data, support):
    """Walk the data. Add every number and every string. Keys are names, so they are not read."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            support.add_list_length(item)
            stack.extend(item)
        elif isinstance(item, str):
            support.add_text(item)
        elif isinstance(item, Decimal):
            support.numbers.add(item)  # true, false and null are not numbers, and are not read


def rounded(value, precision):
    """value rounded half up to the given number of digits after the decimal point."""
    return value.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP, context=CONTEXT)


def is_fraction(value):
    """True for a data number below one in size, which can be a share written as a fraction."""
    return abs(value) < 1


def rounds_to(data_value, token):
    """True when the data number, rounded at the report's precision, is the report number.

    A percentage in the report also accepts a fraction in the data: 0.125 for 12.5%.
    Only a fraction scales, so the data 1 never supports 100%. The reverse never
    holds, and neither does a rounded data number for a more precise report number.
    After about, around, roughly, nearly or ~, a whole number may also be the data
    rounded to tens, hundreds or thousands.
    """
    try:
        if rounded(data_value, token.precision) == token.value:
            return True
        if token.percent and is_fraction(data_value):
            return rounded(CONTEXT.multiply(data_value, 100), token.precision) == token.value
        if token.approx and token.precision <= 0 and token.value != 0:
            return any(rounded(data_value, power) == token.value for power in APPROXIMATE_POWERS)
    except InvalidOperation:
        return False
    return False


def text_found(token, texts):
    """True when a date, time or version is in one data string, not inside a longer one."""
    pattern = re.compile(r"(?<![0-9:./-])" + re.escape(token.text) + r"(?![0-9/])")
    return any(pattern.search(text) for text in texts)


def is_supported(token, support):
    if token.kind == "text":
        return text_found(token, support.texts)
    if token.kind == "unreadable":
        return False
    return any(rounds_to(value, token) for value in support.numbers)


def context_of(text, token):
    """About 40 characters of the report around a token, on one line.

    The characters are named before the white space is joined, because split() also takes
    U+00A0, U+0085 and U+001C to U+001F as white space, and the context must show them.
    """
    start = max(0, token.start - CONTEXT_SIDE)
    return " ".join(named(text[start:token.end + CONTEXT_SIDE]).split())


def unsupported_tokens(tokens, support):
    return [token for token in tokens if not is_supported(token, support)]


def capped(messages):
    """At most MAX_MESSAGES lines, and a count of the rest."""
    if len(messages) <= MAX_MESSAGES:
        return list(messages)
    return list(messages[:MAX_MESSAGES]) + [f"{len(messages) - MAX_MESSAGES} more problem(s) not shown"]


def status_for(checked, unsupported):
    """The status word says whether the check could look: ok when it did, empty when the report had nothing to look for."""
    return "ok" if checked else "empty"


def continues(status, unsupported, numbers_required):
    """The decision: stop on an unsupported number, and on an empty report when numbers are required."""
    if unsupported:
        return False
    if status == "empty" and numbers_required:
        return False
    return status in ("ok", "empty")


def failure_document(status, messages):
    """The output when nothing was checked: the input was not valid, or the check failed."""
    return {
        "status": status,
        "continue": False,
        "checked": 0,
        "unsupported": [],
        "messages": capped(messages),
    }


def unknown_fields(doc):
    """The fields of the input that this check does not read."""
    return sorted(set(doc) - set(FIELDS))


def report_problem(doc):
    """One line when the report is missing, is not a string or has nothing in it. Else None."""
    if "report" not in doc:
        return "report: required, and missing"
    if not isinstance(doc["report"], str):
        return "report: must be a string"
    if not doc["report"].strip():
        return "report: is empty, so there is nothing to check"
    return None


def read_input(doc, problems):
    """Check the input document. Return (data, report, allow_texts, numbers_required, ignore_texts) or None."""
    if not isinstance(doc, dict):
        problems.append("the input is not a JSON object")
        return None
    for name in unknown_fields(doc):
        problems.append(f"{name}: not a field of this check, and it would change nothing")
    if "data" not in doc:
        problems.append("data: required, and missing")
    problem = report_problem(doc)
    if problem:
        problems.append(problem)
    allow = doc.get("allow", [])
    allow_texts = []
    if not isinstance(allow, list):
        problems.append("allow: must be a list of strings")
    else:
        for index, entry in enumerate(allow):
            if not isinstance(entry, str):
                problems.append(f"allow[{index}]: must be a string")
            elif not readable(find_tokens(entry)):
                problems.append(f"allow[{index}]: holds no number, date or time")
            else:
                allow_texts.append(entry)
    ignore = doc.get("ignore", [])
    if not isinstance(ignore, list):
        problems.append("ignore: must be a list of strings")
    else:
        problems += [f"ignore[{i}]: must be a string" for i, entry in enumerate(ignore) if not isinstance(entry, str)]
    if "numbers_required" in doc and not isinstance(doc["numbers_required"], bool):
        problems.append("numbers_required: must be true or false")
    if problems:
        return None
    return doc["data"], doc["report"], allow_texts, doc.get("numbers_required", False), ignore


def touches_a_word(report, start, end, tokens):
    """Whether the hit at report[start:end] is not at the edge of a word. A letter or a digit right beside it is part of
    the word (`e 5` in `the 5`). So is a dot or a comma with a digit beyond it, because inside a number that is a decimal
    point or a separator, also where the reader splits the number there (`5k` in `1,5k` or `5k.5`, `a 1` in `a 1,5 ms`).
    So is a token of `tokens`, the tokens that the number reader (`find_tokens`) takes once from the report as it is
    written, before any hit of any name is blanked, that crosses an edge of the hit: the hit is at an edge only when
    every token that overlaps it starts and ends inside it. Blanking the hit would otherwise cut the head or the tail off that number, and
    the rest would read as another number or as none: `5k` in `2.5k`, `.5k`, `1,5k` or `2/5k`, `5 GB` in `.5 GB`,
    `500 rows` in `2,500 rows` and `a 2` in `a 2,500 row table` or `a 2/5 split`. Where the reader takes the name as a
    token of its own (`5k` in `2-5k`, `2:5k`, `2+5k` or `2 5k`), the hit is at an edge. A full stop after a name
    (`on server SRV01.`) is in no token and has no digit after it, so it is an edge."""
    if start > 0 and report[start - 1].isalnum():
        return True
    if end < len(report) and report[end].isalnum():
        return True
    if start > 1 and report[start - 1] in ".," and report[start - 2].isdigit():
        return True  # a decimal point or a separator with a digit before it
    if end + 1 < len(report) and report[end] in ".," and report[end + 1].isdigit():
        return True  # a decimal point or a separator with a digit after it
    for token in tokens:
        if token.start < start < token.end:
            return True  # the token crosses the start of the hit
        if token.start < end < token.end:
            return True  # the token crosses the end of the hit
    return False


def blank_ignored(report, ignore_texts):
    """The report with each exact string of `ignore` blanked: each letter, digit and underscore of it becomes an
    underscore, and each other character of it becomes a space, so that no number inside a name is read, and every place
    in the text stays where it was. An underscore is a word character that is not a digit, as the name's own letters
    are, so the text beside a blanked name reads as it did with the name in place for each edge character of the name
    that is a letter, a digit or an underscore. A default ignorable character (U+3164) is not a word character to the
    reader, so it becomes a space too, and so does a punctuation character. A punctuation character is not kept as
    written, because it would still act on the text beside the name: a kept `~` would make the next number approximate
    and a kept `.` would take the sign off the number after it. A percent sign ends a number, so a name of letters right
    after one (`95%db-1`) does not hide the 95%. Spaces for the whole name would let the reader see what is before the
    next number differently: with the name `SRV01`, `about SRV01 5000 rows` would read 5000 as an approximate number,
    `SQL Server SRV01 2019 deadlocks` would read 2019 as a product year, `SRV01 3. deadlocks` would read 3 as a list
    marker and `SRV01-5 rows` would read 5 as -5.
    An ignored string is a name from the data (a database, an object, a login) that the workflow left out of the data
    because a person on the monitored server chose it, so its digits must not support a number. It is never used as
    support, and it only keeps a write-up that quotes the name from stopping on the digits of the name. A string with no
    letter in it (a database named `96`) is not ignored: it would hide that number wherever the report writes it. A
    string with no digit (a database named `k`, `e` or `million`) is not ignored either: it has no number to hide, and
    blanking it would cut a magnitude, an exponent or a number word off a claim (`k` would turn `5k` into 5). A hit is
    blanked only when it is at the edge of a word (`touches_a_word`): no letter or digit is beside it, no dot or comma
    with a digit beyond it is beside it, and no token that the number reader takes from the report as it is written
    crosses either edge of it. So a name does not hide text inside another word
    (`e 5` in `the 5`, `96 a` in `96 active`) or a part of a number (`5k` in `2.5k`, `.5k` or `1,5k`, `500 rows` in
    `2,500 rows`), but it does hide a number that the reader takes as a token of its own (`5k` in `2-5k`). Every hit is
    found in the report as it is written, never in the blank of another name. The longest string goes first, so a name
    that holds another is blanked whole, and a hit that overlaps one already blanked is left alone (the names `Q1 _` and
    `_ 5k` in `On Q1 _ 5k reads` blank `Q1 _` and leave the 5k). Two strings of the same length go in sorted order, so
    the result does not change with the order of the list or the hash seed of the run."""
    tokens = None
    claimed = []  # the (start, end) of each hit that is blanked
    for text in sorted(set(ignore_texts), key=lambda name: (-len(name), name)):
        if not (any(c.isalpha() for c in text) and any(c.isdigit() for c in text)):
            continue
        start = report.find(text)
        while start != -1:
            if tokens is None:
                tokens = find_tokens(report)  # once, from the report as it is written
            end = start + len(text)
            overlaps_a_blank = any(start < c_end and c_start < end for c_start, c_end in claimed)
            if touches_a_word(report, start, end, tokens) or overlaps_a_blank:
                start = report.find(text, start + 1)
            else:
                claimed.append((start, end))
                start = report.find(text, end)
    for start, end in sorted(claimed, reverse=True):
        fill = "".join("_" if (c.isalnum() or c == "_") and not is_default_ignorable(c) else " "
                       for c in report[start:end])
        report = report[:start] + fill + report[end:]
    return report


def add_allowed(support, allow_texts):
    """The numbers that the workflow itself supplies count as data."""
    for entry in allow_texts:
        support.add_text(entry)


def unsupported_entries(report, missing):
    """One entry for each use of a number that is not in the data. A note says what to do when the check cannot read it."""
    entries = []
    for token in missing:
        entry = {"number": token.text, "context": context_of(report, token)}
        if token.note:
            entry["note"] = token.note
        entries.append(entry)
    return entries


def evaluate(doc):
    """Return the output document for one input document."""
    problems = []
    parts = read_input(doc, problems)
    if parts is None:
        return failure_document("precondition", problems)
    data, report, allow_texts, numbers_required, ignore_texts = parts

    support = Support()
    collect_data(data, support)
    add_allowed(support, allow_texts)

    tokens = find_tokens(blank_ignored(report, ignore_texts))
    missing = unsupported_tokens(tokens, support)
    status = status_for(len(tokens), missing)
    go = continues(status, missing, numbers_required)
    messages = []
    if missing:
        listed = ", ".join(token.text for token in missing[:10])
        more = f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        messages.append(
            f"{len(missing)} number(s) in the report are not in the data: {listed}{more}. "
            "The check ran and the report failed it. Read the report."
        )
    elif not go:
        messages.append("numbers_required is true and the report holds no number to look for.")
    return {
        "status": status,
        "continue": go,
        "checked": len(tokens),
        "unsupported": unsupported_entries(report, missing),
        "messages": messages,
    }


def decode(data):
    """Text from bytes in UTF-8 or UTF-16, which PowerShell 5 writes with a redirect."""
    if isinstance(data, str):
        return data
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def utf8_bytes(text):
    """The output as UTF-8. A lone surrogate, which a field name of the input can carry, is written as the JSON escape \\ud800 (#322).

    The strict encode raises on it, outside the try in main, so the check would exit 1 with a
    traceback and no JSON document. The escape is valid inside a JSON string and reads back as
    the same character.
    """
    return text.encode("utf-8", errors="backslashreplace")


def refuse_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def main(argv=None, stdin=None, stdout=None):
    """Run the check. Every failure, including a failure of the check, stops the work."""
    argv = sys.argv if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if len(argv) > 2:
            output = failure_document("precondition", ["usage: python check.py [input.json]"])
        else:
            if len(argv) == 2:
                with open(argv[1], "rb") as handle:
                    data = handle.read()
            else:
                data = stdin.buffer.read() if hasattr(stdin, "buffer") else stdin.read()
            try:
                # Decimal keeps a data number exactly as written: 1234.567 stays 1234.567.
                doc = json.loads(
                    decode(data), parse_float=Decimal, parse_int=Decimal, parse_constant=refuse_constant
                )
            except ValueError as error:
                output = failure_document("precondition", [f"the input is not JSON: {error}"])
            else:
                output = evaluate(doc)
    except OSError as error:
        output = failure_document("precondition", [f"cannot read the input: {error.strerror}"])
    except Exception as error:
        output = failure_document("error", [f"the check failed: {type(error).__name__}: {error}"])
    text = json.dumps(output, indent=2, ensure_ascii=False) + "\n"
    if hasattr(stdout, "buffer"):
        # Bytes, so that a code page that lacks a character of the report (µ, →) cannot raise.
        stdout.buffer.write(utf8_bytes(text))
        stdout.buffer.flush()
    else:
        stdout.write(text)
    return 0 if output["continue"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
