"""Optional maintainer check against a local AKOÚŌ checkout. No install or emit."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from akouo_contract import schema_path

from bench_adapter.client import validate_fixtures


def check(owner: Path) -> None:
    validate_fixtures()
    for packaged in schema_path("command-output").parent.glob("*.schema.json"):
        if packaged.read_bytes() != (owner / "schemas" / packaged.name).read_bytes():
            raise ValueError(f"installed AKOÚŌ schema differs from owner: {packaged.name}")
    app = owner.resolve() / "app"
    module = json.dumps(str(app / "src/akouo/benchmark"))
    statements = [
        f"import type {{ SaveBenchmarkRunPayload, DirectBenchmarkRunPayload }} from {module};"
    ]
    for name in ("save", "direct"):
        fixture = Path(__file__).parent / "fixtures" / f"{name}.json"
        statements.append(
            f"const {name}: {name.title()}BenchmarkRunPayload = {fixture.read_text('utf-8')};"
        )
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "check.ts"
        source.write_text("\n".join(statements), encoding="utf-8")
        subprocess.run(
            [
                app / "node_modules/.bin/tsc", "--noEmit", "--strict", "--skipLibCheck",
                "--module", "esnext", "--moduleResolution", "bundler", "--target", "es2022",
                app / "node_modules/vite/client.d.ts", source,
            ],
            cwd=folder, check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("owner", type=Path)
    check(parser.parse_args().owner)
