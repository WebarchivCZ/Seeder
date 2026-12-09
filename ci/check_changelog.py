"""Validate Seeder changelog structure; does not decide what shipped."""
import re
import sys
from datetime import date
from pathlib import Path

CATEGORIES = {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"}
RELEASE = re.compile(r"\[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})")
ISSUE = re.compile(r"\[#(\d+)\]\(https://github\.com/WebarchivCZ/Seeder/issues/\1\)")


def validate(content):
    lines = content.splitlines()
    errors = [] if lines and lines[0] == "# Changelog" else ["Expected '# Changelog' first"]
    section = None
    category = None
    categories = set()
    seen = set()
    previous_date = None
    for number, line in enumerate(lines, 1):
        if line.startswith("## "):
            label = line[3:]
            category = None
            categories.clear()
            section = label
            if (not seen and label != "[Unreleased]") or label in seen:
                errors.append(f"{number}: [Unreleased] must be first and all sections unique")
            seen.add(label)
            if label == "[Unreleased]":
                continue
            match = RELEASE.fullmatch(label)
            if not match:
                errors.append(f"{number}: expected '[X.Y.Z] - YYYY-MM-DD'")
                continue
            version, day = match.groups()
            if any(other.startswith(f"[{version}] - ") for other in seen - {label}):
                errors.append(f"{number}: duplicate release {version}")
            try:
                released = date.fromisoformat(day)
            except ValueError:
                errors.append(f"{number}: invalid release date")
                continue
            if previous_date is not None and released > previous_date:
                errors.append(f"{number}: release dates must be newest first")
            previous_date = released
        elif line.startswith("### "):
            category = line[4:]
            if not section or category not in CATEGORIES or category in categories:
                errors.append(f"{number}: unexpected or repeated category")
            categories.add(category)
        elif line.startswith("- "):
            if category not in CATEGORIES or not ISSUE.search(line):
                errors.append(f"{number}: entry needs a valid category and a matching issue link")
    if "[Unreleased]" not in seen:
        errors.append("Missing [Unreleased]")
    return errors


def main():
    default_path = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else default_path
    try:
        errors = validate(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        errors = [str(error)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Changelog structure and issue links OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
