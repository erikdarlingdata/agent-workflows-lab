# number-check

Looks for every number in an agent's report in the data that the agent was given, and stops the workflow when one is not there.

| Field | Value |
|---|---|
| Kind | Check. |
| Input | One JSON document on standard input, or the path of a JSON file as the only argument. It holds `data` (the JSON that the agent was given), `report` (the agent's text) and, if the workflow supplies numbers of its own, `allow`. `numbers_required` is optional. "Input" below lists the fields. |
| Output | One JSON document on standard output: `status`, `continue`, `checked`, `unsupported` (each number that is not in the data, with its surroundings, and a `note` when the check cannot read the number) and `messages`. The exit code is `0` when `continue` is `true` and `1` otherwise. |
| Status words | The status word says whether the check could do its job. What it found goes in `continue` and in `unsupported`. `ok`: the check looked at the report's numbers. When one is not in the data, `continue` is `false`, the exit code is `1` and `unsupported` lists it. `empty`: the report has text and no numbers, so there was nothing to look for, and `continue` is `true` unless `numbers_required` is true. `precondition`: the input is not valid, so nothing was checked, and `messages` has one line for each problem. `error`: the check itself failed, with exit code `1`. The check never returns `unavailable` or `not_collected`. |
| Changes | Nothing. |
| Permissions | None. It reads its input and writes standard output. It opens only the input file, when one is named. It opens no database or network connection. |
| Time limit | None of its own. It does no I/O beyond its input, so the engine's step limit applies. The time grows with the count of numbers in the report times the count of numbers in the data, so give it the data for one finding (see "Use"). The engine must treat a timeout, a crash or any exit code other than `0` as a stop. |
| Test | `python components/number-check/test_check.py`. It runs every case in `cases/` (at least 152) and the command line rules. Then it plants 130 known defects one at a time, such as "rounding goes both ways", "a number inside an identifier counts" and "an unsupported number lets the work continue". It fails if any case gives the wrong result, if the folder holds fewer cases than it should, or if a planted defect passes every case. Each planted defect also names the one case that must catch it. The test fails when that case passes the defect, and when the defect crashes the check, because a crash would stop every case for the wrong reason. |

## Lesson

An agent that writes up a finding can write a number that is in no data it was given. It reads "1,204 ms" and writes "about 1,400", or it writes a count that sounds right, or it adds a figure from what it knows about systems in general. The report reads the same either way, and a person who approves it has no way to see which numbers came from the data.

So a fixed step, not another model, takes every number in the report and looks for it in the data. A number that it cannot find stops the run, and the report goes no further than the check. This is a narrow check. It proves that each number exists somewhere in the data. It does not prove that the number is used correctly. "What the check does not catch" below says what that leaves open.

## Why `ok` with `continue: false`

The status word says whether the check could do its job. What it found goes in `continue` and in a named field. This is the rule that `CONTRIBUTING.md` sets for every component, so the same word means the same thing in every workflow.

- The check could look. It read the report, read the data and compared every number. So the status is `ok`, even when a number is not in the data.
- What it found is an unsupported number. `continue` is `false`, the exit code is `1` and the `unsupported` list names each number with its surroundings. The engine stops on `continue` and on the exit code, as it does for every stop.
- `unavailable` is wrong. In the other components it means that the source could not be read, so a summary step that follows that rule would turn an invented number into "could not check". The check did look.
- `precondition` is for a call that is wrong: the input is not valid and nothing was checked. A broken call (fix the wiring) and a report that holds a number the data does not (read the report) stay apart.
- `not_collected` means the collector for this data does not run. That is the wrong subject.

The message for an unsupported number says where to look: "The check ran and the report failed it. Read the report."

`continue` is the field that an engine reads, so the status word only says whether the check could look.

An `empty` result lets the run continue, because a report with no numbers makes no numeric claim to check. A report with no characters, or only white space, is different. That is a step upstream that failed to write a report, so it is a `precondition` and never `empty`. If every finding in your workflow must carry numbers, set `numbers_required` to `true`. An `empty` result then has `continue` set to `false` and exit code `1`, so the engine stops on the exit code like every other stop. The status stays `empty`, because the check could look and found no numbers.

## Input

| Field | Required | Meaning |
|---|---|---|
| `data` | Yes | Any JSON: what the agent was given. It is every result of the read steps. A `null` or an empty object is valid, and then every number in the report is unsupported. |
| `report` | Yes | The agent's text, as a string. A string with no characters, or only white space, is a `precondition`. |
| `allow` | No | A list of strings, each holding a number, a date or a time that the workflow itself supplies, such as the length of the window (`"12"`). Each is read like a string in `data`. An entry with nothing to read in it, or one that is not a string, is a `precondition`. |
| `ignore` | No | A list of strings, each a name from the data (a database, an object, a login) that the workflow left out of `data` because a person on the monitored server chose it. Each exact string that the report holds is blanked out of the report before it is read for numbers, so a write-up that quotes `StackOverflow2013` is not stopped on the digits of the name. A hit is blanked with underscores and spaces: each letter, digit and underscore of the name becomes an underscore, and each other character of the name (a bracket, a hyphen, a slash, a tilde, a dot) becomes a space, so every place in the text stays where it was. An underscore is a word character that is not a digit, as the name's letters are, so the text on each side of the name reads as it did with the name in place for each edge character of the name that is a letter, a digit or an underscore. A character of the name that is not kept, such as a tilde at the end of the name, does not act on the text beside the name: "On Srv1~ 5000 rows" does not make the 5000 an approximate number. A default ignorable character such as U+3164 is a space too, because the check reads it as a break between words and an underscore is a word character. A name that begins with letters, written right after a percent sign (`95%db-1`), does not hide the 95%: a percent sign ends the number, so what follows it never makes an identifier. With the name `SRV01`, "about SRV01 5000 rows" does not make the 5000 an approximate number, "On SQL Server SRV01 2019 deadlocks" does not make 2019 a product year, "SRV01 3. deadlocks" does not make the 3 a list marker, and "SRV01-5 rows" does not make the 5 a -5. An ignored string is never support for a number. A hit is blanked only when the string holds both a letter and a digit, and only when it is at the edge of a word: no letter or digit is directly before or after the hit, no dot or comma with a digit beyond it is directly before or after the hit, and no token that the check reads from the report (each token that the check reads, such as a number, a dotted version such as 1.2.5, a number word such as "twelve", a date, a time or a run that it cannot read), taken from the report as it is written, crosses either edge of the hit. Every token that overlaps the hit must start and end inside it. A name with no letter (a name such as `96`) is not blanked, because that would hide the number wherever the report writes it. A name with no digit (a name such as `k`, `e` or `million`) is not blanked, because it has no number to hide, and blanking it would cut a magnitude, an exponent or a number word off a claim. A name does not hide text inside another word, so `e 5` leaves the 5 of "the 5" and `96 a` leaves the 96 of "96 active", and a name does not cut the head or the tail off a number, so `5k` leaves the number of "2.5k", ".5k", "1,5k", "5k.5" and "2/5k", `5 GB` leaves the .5 of ".5 GB", `500 rows` leaves the number of "2,500 rows", and `a 2` leaves the number of "a 2,500 row table" and "a 2/5 split". A full stop after a name ("on server Server 5.") is still an edge, so the name is blanked there. The limits that remain: a name that holds a number as a word of its own, such as `a 5`, or a number with a unit, such as `5k`, still hides that number where the report quotes the name whole, so with those names the 5 of "a 5 second stall" and the 5k of "5k waits" are not read. The same holds where the check reads the name as a number of its own beside another: `5k` is blanked in "2-5k", "2:5k", "2+5k" and "2 5k" with a U+0020 space, and `500 rows` in "2 500 rows" with a U+0020 space, which the check reads as the two numbers 2 and 500 with no name set too. An entry that is not a string is a `precondition`. |
| `numbers_required` | No | `true` or `false`, default `false`. When it is `true`, a report with no numbers stops: status `empty`, `continue` `false`, exit code `1`, and one message. It changes nothing else. Any other value is a `precondition`. |

Any other field is a `precondition`. There is no `tolerance` field. A tolerance that the check ignored would let a person believe that it applied, so the check refuses it, and rounding (below) is the only slack that it gives.

The input is read as UTF-8 or as UTF-16, which PowerShell 5 writes when it redirects. A data number is read as it is written in the JSON: `1234.567` stays `1234.567` and is never turned into a binary float. `NaN` and `Infinity` are not JSON and are a `precondition`. The output is UTF-8, and a lone surrogate in it (a field name of the input can carry one) is written as the JSON escape, such as `\ud800`, so the document is always JSON.

## Output

| Field | Meaning |
|---|---|
| `status` | One of the status words above. |
| `continue` | `true` only when `status` is `ok` or `empty`, no number is unsupported, and the report has a number when `numbers_required` is true. |
| `checked` | The count of numbers, dates, times and dotted versions that were looked for in the report, and of the number words and numbers in scientific notation that the check refused. Every use counts, so a number that the report writes twice counts twice. |
| `unsupported` | One entry for each use of a number that is not in the data, in the order of the report: `number` (as the report wrote it, with its sign and percent sign) and `context` (about 40 characters of the report around it, on one line) and, for a number the check cannot read, `note`: "write it in digits", "write it out", "write it in the digits 0 to 9", "write the number with no separator" or "U+2028, U+2029, U+0085, U+000B and U+000C are other line break characters, so use LF (\n) for a line break". |
| `messages` | `precondition` and `error`: one line for each problem. `ok` with unsupported numbers: one line that counts them. `empty` with `numbers_required`: one line. Else empty. |

## The rules

### What counts as a number in the report

- An integer: `4`.
- A decimal: `41.7`, and `.5`, which is `0.5`.
- Thousands separators: `1,204` and `1,234,567`. A comma counts as a separator only when exactly three digits follow it and no digit follows those, so `1,2,3` is three numbers and `1,2345` is two. Write a list with a space after each comma: `101,102,103` reads as the one number 101102103, and the check stops on it.
- A percentage: `12.5%`, `12.5 %` and `12.5 percent`.
- A sign: `-5` and `+5`. A sign counts only when nothing that belongs to a word or a number is directly before it, so `10-20` is two positive numbers and not 10 and -20.
- A unit written straight after the digits, as in `5ms`, `100GB`, `64GiB`, `900µs`, `30days`, `45seconds`, `2bn` and `17deadlocks`, does not hide the number. Any run of letters straight after the digits is a unit, and the number is still checked. The check has no list of units, so it does not know that `12MB` is not `12 GB` (see "What the check does not catch"). With a space before the unit, the number counts as usual.
- A magnitude scales the number. `k` and `K` (thousand) and `M` (million) straight after the digits, and the words `thousand`, `million` and `billion` (any case, with or without a space), give `5k` = 5,000, `3M` = 3,000,000, `3 million` = 3,000,000 and `1.2 thousand` = 1,200. The precision scales too, so `1.2k` is 1,200 at the hundreds, and the data 1204 supports it by the rounding rule below and the data 1300 does not. A lower case `m` is minutes, so `5m` is the number 5, and `M` is never minutes. `B` and `bn` for billion are not read, and `5 M` with a space is the number 5.
- A time with am or pm, such as `4am` or `4 pm`, is one text token and is looked for as text (see "Dates and times").
- A whole number rounded to tens, hundreds or thousands, but only when `about`, `around`, `roughly`, `nearly` or `~` (any case) comes just before it. See "Rounding".

These cannot be read, and the check refuses them. Each one is listed in `unsupported` with a `note`, so a report that holds one never passes:

- A number in scientific notation, such as `9.9e6`, `1E+5` or `2e-3`. The note is "write it out".
- A number word from two to ninety-nine (`seventeen`, `forty-two`), and `hundred`, `thousand`, `million`, `billion` and `dozen`, in any case. The note is "write it in digits". The word `one` is not refused, because prose uses it everywhere. The word in `3 million` belongs to the number and is not listed again.
- A character outside ASCII that Unicode classes as a number: a decimal digit (`Nd`, such as full-width nine U+FF19 or Arabic-Indic nine U+0669), a letter number (`Nl`, such as Roman numeral eight U+2167) or another number (`No`, such as superscript two U+00B2 or circled one U+2460). It counts anywhere, inside a word too. The whole run it sits in is one entry, with the ASCII digits that touch it, so `9` then U+FF19 is one refused item and not a supported 9. `number` and `context` name each such character as `U+XXXX`, so no raw character reaches a log. The note is "write it in the digits 0 to 9". The run is refused even when the data holds the same text: the check reads only the digits 0 to 9, and the investigation prompt asks for digits. A tool value that holds such a character and is copied into an evidence value therefore stops the write-up; that stop fails closed, and a text match would let any data string, free text included, support a number the data does not hold.
- A character that the reader does not see, next to an ASCII digit: a format character (`Cf`, such as zero width space U+200B, soft hyphen U+00AD or word joiner U+2060) or a combining mark (`Mn`, such as the combining acute accent U+0301, or `Me`, such as the enclosing circle U+20DD), or any other `Default_Ignorable_Code_Point` of Unicode 15.0.0, such as the Hangul fillers U+115F, U+1160, U+3164 and U+FFA0 (letters, `Lo`) and the unassigned U+2065 (`Cn`). A control character (`Cc`) counts too, in ASCII text as well. Only tab, LF and CR do not count, because the reader sees them as a gap or a line break. A private-use character (`Co`), an unassigned code point (`Cn`, as the Unicode database of the running Python has it, such as U+0378 or U+FFFE) and a lone surrogate (`Cs`, U+D800 to U+DFFF) count too, because a font can map them to nothing or a renderer can show a box. `9`, U+200B, `9` shows the reader 99, and without this rule the check reads two numbers 9. Such a character touches a digit when it is directly before or after the digit, or when only other such characters, or number characters outside ASCII, come between them. So it counts between two digits, at the start of a number and at the end, and also between a sign, a comma or a dot and the digits (`-`, U+2060, `5%` is not `5%`). The run is one entry with the digits that touch it, the same as for a number character outside ASCII above. It has the same `U+XXXX` names, in the entry and in its context, the same note, and no support from the data. A data string that holds such a run supplies no number from it. Away from digits the character is text, so an accent on a letter (`café 9`), U+200B between two words, a soft hyphen inside a word, U+FE0F and U+200D in an emoji, and the marks in Arabic and Devanagari words do not stop the report. A keycap digit (`3`, U+FE0F, U+20E3) and a direction mark such as U+200E next to a digit are refused: the check cannot tell them from a hidden split, and a refused run stops the report and costs only a look.
- A space other than U+0020 between two ASCII digits: any `Zs` character but U+0020, such as the no-break space U+00A0, the thin space U+2009 or the narrow no-break space U+202F, the Braille blank U+2800, and the line separator U+2028 and paragraph separator U+2029, which a renderer can draw with no break. `1`, U+202F, `234` can read as 1234, and without this rule the check reads the two numbers 1 and 234. The digits on each side and the spaces between them are one entry, named as `U+XXXX` as above, with the note "write the number with no separator", and no support from the data. `1 234` with an ASCII space is still the two numbers 1 and 234. Such a space between a word and a number, or between a number and its unit, changes nothing. A date and a time with a no-break space between them are refused too: write an ASCII space there. A run that holds U+2028, U+2029, U+0085, U+000B or U+000C has its own note, which says that they are other line break characters and to use LF (`\n`) for a line break, because a report can hold a real line break between a number that ends a line and a number that starts the next. U+0085, U+000B and U+000C are hidden controls (see above), so they are refused between two digits as a hidden character is, and only their note differs. The digits note wins when the run also holds a number character outside ASCII or a hidden character that is not one of these five. U+2028 and U+2029 are also refused between a digit and a comma or a dot that has a digit on its other side, on either side of the comma or the dot or on both, between a sign and a digit or a dot and a digit, and between a dot and a digit when no letter, digit, underscore or dot comes before the dot, as a hidden character is there, because a renderer can draw them as nothing: `1`, U+2028, `,234` and `1,`, U+2028, `234` and `1`, U+2028, `,`, U+2028, `234` can read as 1,234, a minus sign, U+2028, `5` as -5, a minus sign, U+2028, `.5` as -.5 and a dot, U+2028, `5` as .5. A hidden character, such as U+2060, U+0085, U+000B or U+000C, is refused between a sign and a dot and a digit as well, even though it touches no digit. A separator space and a hidden character in a row are one gap for these rules, in either order, so `1`, U+2028, U+0085, `,234` is refused as each of them alone is. A dot after a letter is the end of a sentence, so `ended.`, U+2028, `5` is not refused. A word, then U+2028, then a comma or a dot and a digit is not refused, because no digit comes before the gap, so `the ratio`, U+2028, `.5` and `rows`, U+2028, `,5` are not refused.

These do not count, and the check does not look for them:

- A number inside a word or an identifier: `Srv2019`, `sp_who2`, `Lab12_Lock`, `2019R2`. A number counts only when no letter, digit, underscore or dot is directly before it, and what is directly after it is nothing or letters only. A default ignorable character is not a letter here, so a Hangul filler before `-5` or `.5` does not hide the sign or the number. Letters mixed with a digit or an underscore after the number make an identifier (`2019R2`, `0x1A2B`). A percent sign ends the number: what follows it is not read as part of the number, so `95%Srv2019` holds the number 95%, which is checked. The letters and digits straight after a percent sign are not read as a number (the 5000 of `95%5000` is not read). An exponent such as `1e5` is not an identifier: see above.
- An ordinal: `2nd`, `3rd`, `4th`, `11th`. The agent can say "the 3rd deadlock" without a number to look for. A number that really is a count, written `3rd`, is not checked.
- A four-digit year straight after `SQL Server`, `Windows Server` or `Visual Studio` (any case), as in `SQL Server 2019`. It is a product name, not a claim. The year in `the 2019 build` is read. For any other product name, put the year in `allow`.
- The marker of a numbered list: a number of up to three digits at the start of a line, after optional spaces, with `.` or `)` and a space straight after it, as in `1. Blocking` and `2) CPU`. A report that is a list is checked for the numbers in its lines. The one hole is a sentence that wraps so that a number starts a line and ends a sentence (`17. Then`), which is skipped.

The check reads every number of the report it is given, so a caller leaves out what is not a claim. The morning check puts `[]` in place of a list position, so `buckets[8]` becomes `buckets[]`, in the `field` of an evidence item before it builds the report, and the investigation prompt asks the model for field names without one and for every number in digits (#249). The `value` of the item and the summary are checked in full.

A date such as `2026-01-15`, a date with a month name such as `Dec 5`, `December 4, 2026` or `4 Dec 2026`, a time such as `07:00`, `03:12:44` or `4am`, and a dotted version such as `15.0.4153` are looked for as text. "Dates and times" below says how.

### How the check reads the data

It walks the whole JSON, in lists and objects of any depth, and keeps:

- Every JSON number, as written. `true`, `false` and `null` are not numbers.
- Every string of 200 characters or fewer. Each string is read with the same rules as the report, so a number inside a string counts: `"waited 1,204 ms on 3 sessions"` holds 1204 and 3. A number inside an identifier in the data does not count either, so `"Lab12_Lock"` does not hold 12.
- No number from a string of more than 200 characters. Free text such as a query plan or query text holds hundreds of numbers, enough to support almost any invented one. Its dates and times still count as text. A number that the agent must report from long text has to be given in a short field of its own by the read step.
- The length of each list, at any depth. The report "3 deadlocks" is supported by a list of 3 items, so the most common derived number, a count of the rows in a list, needs no field of its own. **This lets any count equal to the length of any list in the data pass, even a count of the wrong things.** A count of a filtered part of a list ("2 of the 5 servers failed") is not the length of any list, so it stops, and the read step must supply it, for example as `failed_count`.
- The text of each `allow` entry, read like a string.

Object keys are names and are not read. If the agent must report a number that is a key, put it in a value.

A string in the data is read as text, so the check does not parse it as JSON. Give the agent, and the check, the JSON itself.

### Rounding

A report number is found when a data number, rounded at the precision of the report number, is the report number. The precision is the count of digits after the decimal point, as the report wrote them. A tie rounds up, away from zero.

| Data | Report | Found | Why |
|---|---|---|---|
| 1234.567 | 1,234.6 | Yes | rounds to 1234.6 at one decimal |
| 1234.567 | 1,235 | Yes | rounds to 1235 at no decimals |
| 1234.567 | 1,234.57 | Yes | rounds to 1234.57 at two decimals |
| 1235 | 1,234.6 | No | a whole number is not what 1234.6 rounds to, and the report claims more than the data has |
| 1234.567 | 1,234.5 | No | cut off, not rounded |
| 1234.567 | 1,234 | No | rounds to 1235 |
| 2.5 | 3 | Yes | a tie rounds up |
| 2.5 | 2 | No | a tie rounds up |

A whole number in the report that follows `about`, `around`, `roughly`, `nearly` or `~` is also found when the data, rounded to tens, hundreds or thousands, is that number. `about 1,200` finds 1204, `~1,000` finds 1204 and `around 48,000` finds 48210. `about 1,210` does not find 1204, and `about 50,000` does not find 48210, which is ten thousands. Without the word, `1,200` does not find 1204. The words must be just before the number, and a report number of 0 never uses this rule.

A report number that is a rounding of a decimal, such as `42` for the data `41.7`, is found. That is the rounding rule above working as it should, and the check keeps it.

Rounding goes from the data to the report and never back. The one soft spot is trailing zeros: the data 1234.6 supports the report 1,234.60, because 1234.6 is 1234.60. The check does not treat a padded zero as a claim.

### Percentages

A report number with a percent sign is found by a data number that rounds to it (`12.5` in the data supports `12.5%`), or by a fraction in the data that is 100 times smaller (`0.125` supports `12.5%`, and `13%` by the rounding rule). Both are supported, because a monitoring tool reports a share both ways, and the check cannot tell which one a field holds.

Only a data number with an absolute value below 1 is multiplied by 100. A whole number is not a fraction, so the data `1` does not support `100%`, and the data `3` does not support `300%`. The data `12.5` supports `12.5%` and not `1250%`. A ratio of exactly 1 therefore no longer supports `100%`. That is the cheaper mistake: a false stop on a true `100%` costs a look at the report, and a passed invented `100%` costs a wrong morning report, because nearly every data set holds a 1.

- A number with no percent sign is never scaled. The data `0.125` does not support `12.5`.
- A data number is never divided to match a report. The data `12.5` does not support `0.125%`.
- The percent sign may follow a space or the word `percent`: `12.5%`, `12.5 %` and `12.5 percent` are the same claim.

The sign rule below applies to a percent change as it does to any number: the data `5` supports `+5%` and `5%` and does not support `-5%`, and the fraction `-0.05` supports `-5%` and not `5%`. A report that says "fell 5%" holds the number `5%`, which a data `+5` supports. The check reads numbers and never direction words, so it cannot see that "fell" contradicts the sign of the data. The prompt must tell the agent to write the sign of the data, as in "fell -5%".

A percent sign in a data string is dropped, and the number is kept: `"CPU 12.5%"` holds 12.5.

### Units

The check does not convert units. The data `1234` in milliseconds does not support `1.2 seconds`, and `1,234 ms` does not support `1.2 s`. The agent must write numbers in the units of the data. The check drops the unit, so a number with the wrong unit is found: `1,204 seconds` is found by the data `1204` in milliseconds, and `12MB` by `12` in gigabytes. The check cannot catch that, and the prompt line is the only defense. **The prompt writer must say so in the prompt**, for example: "Write every number exactly in the unit that the data gives. Never convert milliseconds to seconds or bytes to megabytes." A prompt that leaves the choice to the model produces reports that the check stops, which is the right result and a poor morning.

### Signs

A negative number is found only by a negative data number, and a positive number only by a positive one. The data `-5` does not support `fell by 5`. The agent must write `-5`, or the prompt must tell it to keep the sign of the data.

### Dates and times

Dates and times are matched as text and not left out. A wrong date is as wrong as a wrong count, and an agent invents a time as readily as it invents a number. The check looks for these in the text of the data:

- A date as `YYYY-MM-DD`.
- A time as `H:MM`, `HH:MM` or `HH:MM:SS`. A fraction can follow the minutes or the seconds, as in `1:23.4` and `10:15:30.5`, and it is part of the time.
- A colon after a time ends the time, unless a digit follows the colon, and a dot after a time ends it only when no digit follows the dot. `04:05:7` is read as the numbers 4, 5 and 7, and `10:15:30.5:7` as the numbers 10, 15, 30.5 and 7, so the fraction is checked. A colon or a dot and a digit after the fraction also end the time.
- A date with a month name, in either order, with an optional year: `Dec 5`, `December 4, 2026` and `4 Dec 2026`. The month is a name or its short form (`Jan` to `Dec`, with a capital) and the day may carry `st`, `nd`, `rd` or `th`. It would otherwise read as two numbers, and a count of 5 in the data would pass the wrong day. It is found only when the data writes the date the same way. A sentence that starts with `May` and a number reads as a date too.
- A time with am or pm, as `4am` or `4 pm`. It would otherwise read as the number 4, and a stray 4 in the data would pass an invented hour. It is found only when the data writes the time the same way, or when `allow` supplies it.
- A date with slashes, as `12/05` or `12/05/2026`. It would otherwise read as the numbers 12 and 5, and a data that holds 12 and 5 would pass a date that is not there. Other digit pairs around a slash, such as `24/7` or `3/4`, are looked for as text too. Put them in `allow` when the workflow writes them.
- A dotted version with at least two dots, such as `15.0.4153`. It would otherwise read as the numbers 15, 0 and 4153, and a version one digit off would pass.

A token is found when the same text is in one data string and is not part of a longer date, time or number there. The date `2026-01-15` and the time `03:12` are found in the data string `"2026-01-15T03:12:44Z"`. The time `7:00` is not found in `"17:00:12"`, and neither is `3:12` in `"03:12:44"`.

The reason for text and not for dates as values: the data holds time stamps in one form, and the check does not know the time zone or the format that a report uses. If it parsed a date, it would have to decide that `7:00 AM` is `07:00:00Z`. Matching as text keeps the rule that the agent writes what the data holds. The cost is that the agent must use the format of the data for a time or a date, and the prompt must say so. A date that the workflow supplies, such as the date of the run, goes in `allow`.

The digits inside a date or a time are not read a second time as numbers, in the report or in the data.

## What the check does not catch

- **A right number attached to the wrong thing.** The check looks for a number anywhere in the data. If the data holds 3 blocked sessions and 3 deadlocks, a report that says "3 deadlocks" when it should say "3 blocked sessions" passes. The same holds for a number taken from the wrong row, the wrong server or the wrong night. The number check itself compares none of these. In the morning check, `engines/morning-check/check_input.py` closes two of them before the data reaches this check: a tool call for another server, and a call whose `as_of` and `hours_back` are not the window of the night (a peak of days earlier then cannot back a claim about the night). A call of a tool that reads no window is kept. A run of the number check outside the morning check has neither guard.
- **A number taken from the data and then misread.** The report says "waits of 1,204 ms are the longest" when 1,204 is the average, or "CPU rose 41.7%" when the data says it was 41.7% busy. The number is in the data, and the claim is not what the data says. No check on numbers can see that.
- A number that is in the data by luck. Small numbers (0, 1, 2, 3) are in nearly any data, so an invented small number passes, and the length of every list in the data is a supported number as well. The more numbers the data holds, the more an invented number passes. Give the check the data for one finding, not the whole night. The check protects best against invented large numbers and numbers with decimals.
- A number with the wrong unit. See "Units".
- A direction word that contradicts the sign. See "Percentages".
- **A number that came from text a person or a program wrote, in a string of 200 characters or fewer.** The check reads every short string of `data` the same way, so a number in a short query text, an application name or a message supports the report. A person who can run one short query on a monitored server controls such a string, and can make the data hold a number that no measurement produced. The check cannot tell collected text from a measured field, so the step that builds `data` must leave the collected text out. The morning check does it in `check_input.py` by key name (a key that ends in `text`, `sql`, `statement`, `batch`, `command`, `query`, `xml`, `plan`, `message`, `note`, `error`, `detail`, `reason`, `description`, `application`, `app`, `program`, `host`, `hostname`, `login`, `user`, `username`, `database` (the key of the name of a database in `findings[].remediation.targets[]`), `name` (which takes every key that ends in `_name`, such as `object_name`, `database_name` and `server_name`), `hint`, `transaction_name` or `input_buffer`, which is the list `COLLECTED_TEXT_KEY` in `check_input.py`, with a plural `s` allowed on each word but `hint`, as a string or as every string of a list or an object, and, in a `wait_resource`, everything from the first `[` after `APPLICATION:` to the end of the string and the 12 hexadecimal digits of a KEY lock hash, #573), and `queries` and `batches` are not on the list, because the `query_text` inside each of their rows is, so a list of text right under either one still supports a number, and a collected text under another name still supports a number, a camelCase or hyphen name such as `queryText` included, because Lite answers in snake_case. A name is chosen by anyone who can create an object on a monitored server, so the digits of a name never support a number. A write-up that quotes a name with digits in it, such as a table `Sales 2024`, has that number unsupported and stops at the number check: it fails closed.
- **A number that the agent sent to a tool and the tool repeats.** A tool that answers with the window it was asked for (`hours_back`) puts the agent's own number in the data. The check cannot know which keys are inputs, so the step that builds `data` must drop them. The morning check drops each top-level key of a result that repeats an input of the same call by name and value. The same number under another key, or in a nested object, still supports a number.
- A number that sits only in a string of more than 200 characters. It is not read, so it does not support the report, and the check stops a report that uses it. That is the intent. Keep plans and query text out of `data` when the agent must quote a number from them, and pass the structured fields.
- A report that says it in words: "a third", "half", "dozens", "most". There is no number to look for.
- A number that is derived: a sum, a difference, an average or a rate that the agent worked out. The result is not in the data, so the check stops it. That is the intended result, and the way to allow it is to compute it in a fixed step before the agent and pass it in `data`.
- Number words are refused and never passed (see "What counts as a number in the report"), so a report that holds `seventeen` stops. Words that are not a number, such as "half", "a third" and "dozens", are not looked for. An ordinal in digits (`2nd`) is skipped, so it is not checked.
- A number inside an identifier. Reports that name `sp_who2` are fine, and so is one that invents `sp_who3`, because an identifier is not a number to this check.
- A number written as Han characters, such as `九十九` for 99 or `玖` for 9. Of the 1912 code points outside ASCII that have a Unicode number value (Unicode 15.1, as in Python 3.13), the check stops 1821, the decimal digits, the letter numbers and the other numbers. The 91 that pass are all in the category `Lo`, the ordinary letters, and refusing them would refuse ordinary words, so they pass. The count of the ones that pass grows with the Unicode version of the Python that runs the check.

So the check shrinks what a person must read in the report. It does not replace the person. The approval step after it is the place that judges whether the right numbers are on the right findings.

## Use

The workflow runs the check after the agent step for a finding and before the approval step. `data` is what the read steps pulled and gave to the agent, and `report` is the agent's text. Pass the check the data for one finding, not the whole night: the more numbers the data holds, the more an invented number passes, and the run grows with the report's numbers times the data's numbers.

The workflow puts the `why` of the proposed fix in `report` with the summary and the evidence, because `why` restates the evidence and an invented number there is the failure that this check exists to stop. It leaves the `what` and `how_to_test` of the fix out. A fix in code holds numbers of its own, such as a fill factor of 90 or a MAXDOP of 8, and the check stops on them. If a number in the `what` or `how_to_test` must be in `report`, the workflow puts it in `allow`, and the report says that those two were never run and their numbers were not checked. The engine continues only on exit code `0`, and a step that reads the JSON continues only when `continue` is `true`.

```
python components/number-check/check.py input.json
```

In this `input.json`, the workflow supplies the window length, `12`, in `allow`, and the agent wrote a count that is not in the data:

```json
{
  "data": {
    "blocking": [{"sessions": 3, "wait_ms": 1204}],
    "cpu": {"avg_pct": 41.7}
  },
  "allow": ["12"],
  "report": "In the last 12 hours, 3 sessions waited 1,204 ms. Average CPU was 41.7%, and 17 deadlocks followed."
}
```

The check exits with `1` and writes:

```json
{
  "status": "ok",
  "continue": false,
  "checked": 5,
  "unsupported": [
    {
      "number": "17",
      "context": "CPU was 41.7%, and 17 deadlocks followed."
    }
  ],
  "messages": [
    "1 number(s) in the report are not in the data: 17. The check ran and the report failed it. Read the report."
  ]
}
```

Tell the agent in its prompt:

- Write every number in the unit that the data gives. Never convert units.
- Write a date or a time in the form that the data uses.
- Keep the sign of a number, in a percent change too, as in "fell -5%".
- Never round a whole number, or round it only after "about", as in "about 1,200 ms", and only to tens, hundreds or thousands.
- Write a magnitude only as k, M, thousand, million or billion.
- Write every number in digits, with no exponent: "17", never "seventeen" and never "1.7e1".
- Never compute a new number. Quote the numbers of the data, and say "not given" if you need one that is not there.

The `cases/` folder holds an input for each rule above and for each kind of bad input, with the result that the check must give. Each case says in its `description` what it proves.
