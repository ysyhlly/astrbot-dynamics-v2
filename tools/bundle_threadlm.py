"""Generate the plugin-private, source-only ThreadLM runtime from the pinned offline RC4 ZIP."""

from __future__ import annotations

import argparse
import ast
import hashlib
import subprocess
from pathlib import Path
from zipfile import ZipFile

VERSION = "0.6.0rc4"
CHECKSUM = "1566328d9ff786766302d0a4458db6e1651030cf305ed5574919bef27d46f364"
MODULES = """
__init__ _kernel acts contrast dialogue encoding focus full language lexicon
model network recovery relations review semantics session
""".split()
ASSETS = "acts.json concepts.txt dialogue.json focus.json transitions.json weights.json".split()


def split_source(source, marker, module, exports):
    """Separate existing definitions at module boundaries without rewriting any function."""
    left, right = source.split(marker, 1)
    right = marker + right
    body = ast.parse(left).body
    imports = [i for i in body if isinstance(i, ast.Import | ast.ImportFrom)]
    top = "\n".join(ast.get_source_segment(left, i) for i in imports)
    names = set()
    for i in body:
        if isinstance(i, ast.ClassDef | ast.FunctionDef):
            names.add(i.name)
        elif isinstance(i, ast.Assign):
            names.update(t.id for t in i.targets if isinstance(t, ast.Name))
    used = {n.id for n in ast.walk(ast.parse(right)) if isinstance(n, ast.Name)}
    symbols = [name + (f" as {name}" if name in exports else "") for name in sorted((used & names) | exports)]
    return left, f"{top}\nfrom .{module} import ({', '.join(symbols)})\n\n{right}"


def generate(bundle: Path, output: Path):
    if hashlib.sha256(bundle.read_bytes()).hexdigest() != CHECKSUM:
        raise ValueError("Expected the original ThreadLM RC4 archive")
    output.mkdir(parents=True, exist_ok=False)
    prefix = f"ThreadLM-{VERSION}/threadlm/"
    with ZipFile(bundle) as z:
        for item in ASSETS:
            (output / item).write_bytes(z.read(prefix + item))
        source = {name: z.read(prefix + name + ".py").decode("utf8") for name in MODULES}
    source["context"], source["model"] = split_source(
        source["model"], "class ThreadLM:", "context", {"QuoteAnchor", "_recent", "_with_shortlist", "_older_quote"}
    )
    source["ranking"], source["full"] = split_source(
        source["full"], "COVERAGE_MODES =", "ranking", {"_rank", "_features"}
    )
    source["speech"], source["acts"] = split_source(
        source["acts"],
        "def directed_response(",
        "speech",
        {"Act", "MODES", "TRANSITIONS", "PUBLIC", "classify", "REPLY_SHAPE"},
    )
    for name, text in source.items():
        (output / f"{name}.py").write_text(text, encoding="utf8", newline="\n")
    subprocess.run(["ruff", "check", "--no-cache", "--select", "I,F401", "--fix", str(output)], check=True)
    subprocess.run(["ruff", "format", "--no-cache", "--line-length", "120", str(output)], check=True)
    subprocess.run(["ruff", "check", "--no-cache", str(output)], check=True)
    for path in output.glob("*.py"):
        if len(path.read_bytes().splitlines()) > 600:
            raise ValueError(f"Module must be split at a function boundary: {path.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path, help="New directory, e.g. packages/chat_dynamics/_threadlm_rc4")
    args = parser.parse_args()
    generate(args.bundle, args.output)
