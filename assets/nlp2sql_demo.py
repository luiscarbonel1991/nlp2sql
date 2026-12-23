"""The demo of the README: a question, the SQL the model writes and the rows.

nlp2sql-demo.tape records it. It needs the sample database and the key of the provider in the
environment, and each run asks the provider one question.
"""

import asyncio
import os
import re
import shutil
import sys
import textwrap

import nlp2sql

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://testuser:testpass@localhost:5432/testdb")
PROVIDER = os.environ.get("DEMO_PROVIDER", "anthropic")
RED, BLUE, CYAN, BOLD, RESET = "\033[31m", "\033[34m", "\033[36m", "\033[1m", "\033[0m"


def print_sql(sql: str) -> None:
    """Print the SQL as the model wrote it, in color. A line that does not fit is wrapped at a space."""
    columns = shutil.get_terminal_size().columns - 1
    lines = [part for line in sql.splitlines() for part in textwrap.wrap(line, columns, drop_whitespace=False)]
    text = "\n".join(line.rstrip() for line in lines)
    print(re.sub(r"('[^']*')|\b[A-Z]{2,}\b", lambda m: f"{BLUE if m[1] else RED}{m[0]}{RESET}", text))


def print_rows(columns: list[str], rows: list[dict[str, object]]) -> None:
    """Print the rows as a table, with the numbers in color."""
    widths = {column: max(len(column), *(len(str(row[column])) for row in rows)) for column in columns}
    print("  ".join(f"{BOLD}{column.ljust(widths[column])}{RESET}" for column in columns))
    for row in rows:
        cells = [(row[column], str(row[column]).ljust(widths[column])) for column in columns]
        print("  ".join(text if isinstance(value, str) else f"{CYAN}{text}{RESET}" for value, text in cells))


async def main(question: str) -> None:
    nlp = await nlp2sql.connect(DATABASE_URL, provider=nlp2sql.ProviderConfig(provider=PROVIDER))
    result = await nlp.ask(question, validate=True)
    if not result.is_valid or not result.rows or not result.columns:
        sys.exit(f"No rows to show: {result.validation['errors']}")

    print()
    print_sql(result.sql)
    print()
    print_rows(result.columns, result.rows)


if __name__ == "__main__":
    asyncio.run(main(input("Question: ")))
