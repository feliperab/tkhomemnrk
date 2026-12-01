"""Build the reviewer archive from source files and selected discovery artifacts."""

import argparse
import os
import re
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    ".env.example", ".gitignore", "README.md", "REVIEW.md", "CHECKLIST.md", "FAQ.md", "AGENTS.md",
    "alembic.ini", "pytest.ini", "requirements.txt", "scripts/build_review.py",
    "data/brevo.json", "data/brevo.openapi-1.yaml", "data/brevo.sources.json",
    "data/brevo.feature-decisions.json", "data/brevo.feature-docs.json", "data/brevo.inventory-expansion.json",
    "data/brevo-mcp-route-audit-current.json",
    "evidence/brevo-calendar-probe.json", "evidence/brevo-campaign-calendar-mcp.json",
    "evidence/brevo-contact-list-coverage.json", "evidence/brevo-feature-doc-recheck.json",
    "evidence/brevo-inventory-expansion.json", "evidence/brevo-mcp-publication-current.json",
    "evidence/brevo-mcp-publication.json", "evidence/brevo-statistics-filter.json",
    "evidence/brevo-statistics-mcp.json", "evidence/brevo-review-account-mcp.json",
    "evidence/brevo-signup-forms-mcp.json", "evidence/brevo-mcp-capability-tools.json",
    "evidence/brevo-reprobe.json", "evidence/brevo-list-control-check.json",
    "evidence/gitea-discovery.json",
)
SOURCE_PATTERNS = ("product_graph/*.py", "migrations/*.py", "migrations/versions/*.py", "tests/*.py")
SIGNED_SEGMENT = re.compile(r"/eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
PRIVATE_VALUE = re.compile(
    r'\b(?:s|hvs)\.[A-Za-z0-9]{20,}\b'
    r'|"(?i:cookie|set-cookie|authorization|api-key|x-api-key|password|access_token|refresh_token)"'
    r'\s*:\s*"[^"\r\n]+"'
    r'|(?i:access_token|refresh_token|session_id|password|api_key)=[^&"\s]{6,}'
)
BREVO_KEY = re.compile(r"\bxkeysib-[A-Za-z0-9-]{24,}\b", re.IGNORECASE)


def build(output):
    paths = [ROOT / name for name in FILES]
    for pattern in SOURCE_PATTERNS:
        source_paths = sorted(ROOT.glob(pattern))
        if not source_paths:
            raise SystemExit(f"Missing required source files matching {pattern}.")
        paths.extend(source_paths)

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as staged:
        staging_path = Path(staged.name)
    try:
        with ZipFile(staging_path, "w", compression=ZIP_DEFLATED) as archive:
            for path in paths:
                relative = path.relative_to(ROOT).as_posix()
                if not path.is_file() or path.resolve() != ROOT / relative:
                    raise SystemExit(f"Missing regular file inside the project: {relative}")
                contents = path.read_bytes()
                if path.suffix == ".json":
                    report = SIGNED_SEGMENT.sub("/redacted-signed-segment", contents.decode("utf-8"))
                    if PRIVATE_VALUE.search(report) or BREVO_KEY.search(report):
                        raise SystemExit(f"Review possible credential material in {relative}.")
                    contents = report.encode("utf-8")
                elif relative == "data/brevo.openapi-1.yaml":
                    contents = BREVO_KEY.sub("REDACTED_EXAMPLE_API_KEY", contents.decode("utf-8")).encode("utf-8")
                archive.writestr(relative, contents)
        os.replace(staging_path, output)
    finally:
        staging_path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/product-graph-review.zip")
    args = parser.parse_args()
    build(args.output)
    print(args.output)
