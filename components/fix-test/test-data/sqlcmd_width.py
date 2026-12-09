"""How wide sqlcmd prints a (max) value, for the fake sqlcmd of the offline tests (#93 N4).

sqlcmd cuts a value of an nvarchar(max) column at 256 characters unless it gets -y, and the step passes no -y. The check row is the one
output that holds (max) values (the names of what a check found, built with FOR XML), so the fake cuts each cell of that row. The rows of
the harness are left whole, because the cap of the step on an error message (300 characters) could not be tested through a fake that cut
at 256 first. Both fakes, the process in fake_sqlcmd.py and the in-process answer of the test, call this one function.
"""
MAX_WIDTH = 256
SEPARATOR = "\x1f"  # the column separator of the step's output


def cut_check_row(batch, stdout):
    """stdout with each cell of its first line cut at MAX_WIDTH characters, when the batch is the one that prints the check row."""
    if not MAX_WIDTH or batch is None or "INTO #fix_test_checks" not in batch:
        return stdout
    first, newline, rest = stdout.partition("\n")
    body = first.rstrip("\r")
    cells = [cell[:MAX_WIDTH] for cell in body.split(SEPARATOR)]
    return SEPARATOR.join(cells) + first[len(body):] + newline + rest
