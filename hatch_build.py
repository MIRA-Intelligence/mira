"""Generate the offline manual for source, editable, and wheel builds."""

import subprocess
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class MiraFaqHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        faq = root / "mira_engine/builtin_skills/tools/mira-faq"
        if not (faq / "SKILL.md").is_file():
            return  # Docker's dependency-only layer
        if (root / "vendor/mira-docs/docs/variables.md").is_file():
            subprocess.run([sys.executable, str(root / "scripts/sync_mira_faq.py")], check=True)
        elif not (faq / "references/intro.md").is_file():
            # The sdist already includes the rendered pages.
            self.app.display_warning("Offline manual missing. Run git submodule update --init vendor/mira-docs")
        build_data["artifacts"].append("mira_engine/builtin_skills/tools/mira-faq/references/*.md")
