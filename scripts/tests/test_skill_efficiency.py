from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import unquote, urlsplit


def resolve_skill_root(root):
    candidate = root / "scripts" / "aspen-plus-automation"
    return candidate if (candidate / "SKILL.md").is_file() else root


TEST_FILE = Path(__file__).resolve()
SOURCE_ROOT = TEST_FILE.parents[2]
ROOT = SOURCE_ROOT if (SOURCE_ROOT / "scripts" / "aspen-plus-automation" / "SKILL.md").is_file() else TEST_FILE.parent.parent
SKILL_ROOT = resolve_skill_root(ROOT)
SKILL = SKILL_ROOT / "SKILL.md"


class SkillEfficiencyTests(unittest.TestCase):
    def setUp(self):
        if not SKILL.is_file():
            self.skipTest("SKILL.md absent in zero-skill configuration")

    def test_main_skill_fits_size_budget(self):
        contents = SKILL.read_bytes()
        self.assertLessEqual(len(contents.decode("utf-8").splitlines()), 230)
        self.assertLessEqual(len(contents), 24000)

    def test_skill_frontmatter_declares_name_and_short_description(self):
        text = SKILL.read_text(encoding="utf-8-sig")
        frontmatter = re.match(r"^---[ \t]*\n(.*?)^---[ \t]*$", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(frontmatter, "SKILL.md needs YAML frontmatter")
        fields = dict(re.findall(r"^([\w-]+):[ \t]*([^\n]*(?:\n[ \t]+[^\n]*)*)", frontmatter[1], re.MULTILINE))
        self.assertEqual(fields.get("name", "").strip().strip("\"'"), "aspen-plus-automation")
        description = fields.get("description", "").strip()
        first_line, _, continuation = description.partition("\n")
        if re.fullmatch(r"[|>][1-9+\-]{0,2}", first_line):
            description = continuation
        description = " ".join(line.strip() for line in description.splitlines()).strip("\"'")
        self.assertTrue(description, "SKILL.md frontmatter needs a description")
        self.assertLessEqual(len(description), 500)

    def test_reference_links_resolve(self):
        text = SKILL.read_text(encoding="utf-8-sig")
        links = re.findall(r"\]\(\s*(?:<(references/[^>\r\n]+)>|(references/[^\s)]+))", text)
        for enclosed, plain in links:
            relative = enclosed or plain
            with self.subTest(relative=relative):
                self.assertTrue((SKILL_ROOT / unquote(urlsplit(relative).path)).is_file(), relative)

    def test_skill_root_supports_source_and_portable_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "SKILL.md").touch()
            self.assertEqual(resolve_skill_root(root), root)
            source_skill = root / "scripts" / "aspen-plus-automation"
            source_skill.mkdir(parents=True)
            (source_skill / "SKILL.md").touch()
            self.assertEqual(resolve_skill_root(root), source_skill)


if __name__ == "__main__":
    unittest.main()
