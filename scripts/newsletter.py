#!/mnt/c/dev/venvs/uv1/bin/python
"""Generate a regional newsletter: scripts/newsletter.py --region kirkland [--dry-run] [--llm SPEC].
See docs/DESIGN-newsletter.md section 2.3. Credentials come from the environment only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from slackbackup.newsletter import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
