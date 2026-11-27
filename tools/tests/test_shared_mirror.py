"""Keep the files shared with the sibling LLM module identical.

mod-llm-chatter and mod-llm-guide each ship their own copy of the
provider-agnostic LLM helpers, so either module installs on its own.
When both modules are checked out side by side (modules/<name>/), this
test fails if a mirrored copy differs by even one byte, line endings
included (both repositories store LF). It is skipped only when the
sibling module folder is absent. This file is itself identical in both
modules.
"""

import hashlib
import unittest
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parents[2]
SIBLINGS = {
    'mod-llm-chatter': 'mod-llm-guide',
    'mod-llm-guide': 'mod-llm-chatter',
}
# Files under tools/ that must stay byte-identical in both modules.
MIRRORED_FILES = (
    'llm_compat.py',
    'llm_providers.py',
    'tests/test_shared_answer_reliability.py',
    'tests/test_shared_mirror.py',
)


def digest(path):
    """Hash the raw bytes of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SharedMirrorTests(unittest.TestCase):
    def setUp(self):
        sibling_name = SIBLINGS.get(MODULE_DIR.name)
        if sibling_name is None:
            self.skipTest(f'unexpected module folder {MODULE_DIR.name!r}')
        sibling_dir = MODULE_DIR.parent / sibling_name
        if not sibling_dir.is_dir():
            self.skipTest(f'{sibling_name} is not checked out alongside')
        self.sibling_tools = sibling_dir / 'tools'

    def test_mirrored_files_are_identical(self):
        own_tools = MODULE_DIR / 'tools'
        for name in MIRRORED_FILES:
            with self.subTest(file=name):
                sibling = self.sibling_tools / name
                self.assertTrue(
                    sibling.is_file(),
                    f'{sibling} is missing; copy tools/{name} there',
                )
                self.assertTrue(
                    digest(own_tools / name) == digest(sibling),
                    f'tools/{name} differs from {sibling} (content or '
                    'line endings); mirror the change into both modules',
                )


if __name__ == '__main__':
    unittest.main()
