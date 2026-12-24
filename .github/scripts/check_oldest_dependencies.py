"""Check that nlp2sql loads with the oldest version of each dependency that pyproject.toml allows.

pip keeps a dependency that is already installed when the package allows its version, and
brings the others new. So each one is installed alone at its oldest version, next to the
newest of the rest, and then all of them together. Unit tests with new versions cannot
see a minimum that is too low. The mysql, pgvector and mcp extras are included, and
sentence-transformers is not: it brings PyTorch.

Usage: python .github/scripts/check_oldest_dependencies.py

Needs uv and the network. The environments use the Python that runs this script. Prints one
line per environment and exits 1 if any of them fails.
"""

import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HANDSHAKE = ROOT / ".github/scripts/mcp_handshake.py"
WORKERS = 4

# What needs each dependency without a network or a database: the imports, the clients of
# the three providers, and the two libraries of the schema index
SMOKE = """
import faiss, numpy, psycopg2, pymysql, pgvector.psycopg2
from sklearn.feature_extraction.text import TfidfVectorizer
import nlp2sql, nlp2sql.cli
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.adapters.openai_adapter import OpenAIAdapter

for adapter in (OpenAIAdapter, AnthropicAdapter, GeminiAdapter):
    adapter(api_key="test-key")
vectors = TfidfVectorizer().fit_transform(["orders of a customer", "stores"]).toarray().astype("float32")
index = faiss.IndexFlatIP(vectors.shape[1])
index.add(vectors)
assert index.search(vectors[:1], 1)[1][0][0] == 0
"""


def run(*command: object) -> str:
    """Run a command and return its output, or raise with the last line it wrote."""
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, cwd=ROOT, check=False)
    if done.returncode:
        lines = (done.stderr or done.stdout).strip().splitlines() or [f"exit code {done.returncode}"]
        raise RuntimeError(lines[-1])
    return done.stdout


def oldest(*extras: str) -> dict[str, str]:
    """The oldest versions that install together: name -> ``name==version``, direct dependencies only."""
    command = ["uv", "pip", "compile", "--quiet", "--no-header", "--no-annotate", "--python", sys.executable]
    command += ["--resolution", "lowest-direct", *(f"--extra={extra}" for extra in extras), "pyproject.toml"]
    direct = {line.split("==")[0] for line in run(*command, "--no-deps").splitlines()}
    pins = (line.split(" ")[0] for line in run(*command).splitlines())
    return {pin.split("==")[0]: pin for pin in pins if pin.split("==")[0] in direct}


def check(folder: Path, wheel: Path, extras: str, name: str, pins: list[str]) -> bool:
    """Install the wheel with these pins in a new environment and use it."""
    environment = folder / name.replace(" ", "-")
    python = environment / "bin/python"
    try:
        run("uv", "venv", "--quiet", "--python", sys.executable, environment)
        run("uv", "pip", "install", "--quiet", "--python", python, f"nlp2sql[{extras}] @ {wheel.as_uri()}", *pins)
        run(python, "-c", SMOKE)
        run(environment / "bin/nlp2sql", "--help")
        if "mcp" in extras:
            run(python, HANDSHAKE, environment / "bin/nlp2sql-mcp")
    except RuntimeError as error:
        print(f"FAIL  {name}: {error}", flush=True)
        return False
    print(f"ok    {name}", flush=True)
    return True


def main() -> int:
    """Check every environment, a few at a time."""
    # Without the mcp extra, which only allows newer versions of pydantic
    base, every = oldest("mysql", "pgvector"), oldest("mysql", "pgvector", "mcp")
    cases = [("mysql,pgvector", pin, [pin]) for pin in base.values()]
    cases += [("mysql,pgvector,mcp", every["mcp"], [every["mcp"]])]
    cases += [("mysql,pgvector", "all of them without mcp", list(base.values()))]
    cases += [("mysql,pgvector,mcp", "all of them with mcp", list(every.values()))]
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        run("uv", "build", "--quiet", "--wheel", "--python", sys.executable, "--out-dir", folder)
        wheel = next(folder.glob("*.whl"))
        with ThreadPoolExecutor(WORKERS) as pool:
            passed = list(pool.map(lambda case: check(folder, wheel, *case), cases))
    print(f"{sum(passed)} of {len(passed)} environments work")
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main())
