from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import repo_lint  # noqa: E402


_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


class RepoLintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def write(self, relative: str | Path, text: str = "fixture") -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def docx(self, relative: str, **parts: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(path, "w") as docx:
            for name, body in parts.items():
                docx.writestr(name, f'<w:document xmlns:w="{_WORD_NS}"><w:body>{body}</w:body></w:document>')
        return path

    def issues(self) -> list[repo_lint.RepoLintIssue]:
        return repo_lint.lint_repo(self.root)

    def write_contract(self, **values) -> None:
        contract = dict(repo_lint.DEFAULT_CONTRACT)
        contract.update(values)
        self.write("scripts/config/repo_lint.json", json.dumps(contract, sort_keys=True))

    def test_repo001_dispatch_variants_and_text_fallback(self):
        self.write("scripts/live.py", "\n".join([
            "from win32com.client import DispatchEx as start",
            "PROGID = 'Apwn.' + 'Document.40.0'",
            "start(PROGID)",
            'win32com.client.Dispatch("Apwn.Document")',
            'gencache.EnsureDispatch(dispatch="APWN.DOCUMENT")',
            'comtypes.client.CreateObject("Apwn.Document.40")',
            'Dispatch(f"Apwn.Document")',
        ]))
        self.write(repo_lint.TASK_ROOT / "runner.py", "Dispatch(\n    'Apwn.Document'\n)\ninvalid = ")
        self.write("scripts/aspen_connection.py", 'Dispatch("Apwn.Document")')
        self.assertEqual([(issue.code, issue.path, issue.line) for issue in self.issues()], [
            ("REPO001", "scripts/aspen_connection.py", 1),
            ("REPO001", "scripts/live.py", 3),
            ("REPO001", "scripts/live.py", 4),
            ("REPO001", "scripts/live.py", 5),
            ("REPO001", "scripts/live.py", 6),
            ("REPO001", "scripts/live.py", 7),
            ("REPO001", (repo_lint.TASK_ROOT / "runner.py").as_posix(), 1),
        ])

    def test_repo001_ignores_canonical_file_comments_and_excluded_folders(self):
        self.write_contract(excluded_dirs=["excluded"])
        sample = 'app = Dispatch("Apwn.Document")'
        for path in (
            repo_lint.CONNECTION, "scripts/tests/mock.py", "scripts/dist/bundled.py",
            repo_lint.TASK_ROOT / "fixtures/__pycache__/cached.py", "excluded/vendor.py", "scripts/excluded/vendor.py",
        ):
            self.write(path, sample)
        self.write("scripts/allowed.py", f'''"""{sample}"""\n# {sample}\nDispatch("Excel.Application")\n''')
        self.assertEqual(self.issues(), [])

    def test_repo002_checks_all_three_scopes_and_only_the_same_directory(self):
        roots = (Path("assets"), repo_lint.SKILL / "assets", repo_lint.BENCHMARK_TASK)
        expected = []
        for index, root in enumerate(roots):
            unsafe = root / "case"
            self.write(unsafe / "model.BKP")
            for suffix in ("INP", "his", "rep"):
                path = unsafe / f"build.{suffix}"
                self.write(path)
                expected.append(path.as_posix())
            self.write(unsafe / "isolated" / "working.inp")
            self.write(unsafe / "ok.apwz")
            self.write(root / f"safe{index}" / "separate.inp")
            (self.root / root / f"safe{index}" / "folder.bkp").mkdir()
        self.assertEqual([(issue.code, issue.path) for issue in self.issues()], [
            ("REPO002", path) for path in sorted(expected)
        ])

    def test_repo003_exact_benchmark_set_and_hashes(self):
        self.write_contract(benchmark_manifest=repo_lint.BENCHMARK_HASHES.as_posix())
        hashes = {}
        for case in range(1, 55):
            for name in ("model.bkp", "description.md", "answers.md", "meta.md"):
                relative = repo_lint.BENCHMARK_CASES / f"c{case:02}" / name
                file = self.write(relative, f"{case} {name}")
                hashes[relative.as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
        self.write(repo_lint.BENCHMARK_HASHES, json.dumps(hashes, sort_keys=True))
        self.assertEqual(self.issues(), [])

        changed = repo_lint.BENCHMARK_CASES / "c01/model.bkp"
        removed = repo_lint.BENCHMARK_CASES / "c02/answers.md"
        extra = repo_lint.BENCHMARK_CASES / "c03/extra.txt"
        self.write(changed, "modified backup")
        (self.root / removed).unlink()
        self.write(extra)
        self.assertEqual({(issue.code, issue.path): issue.message for issue in self.issues()}, {
            ("REPO003", changed.as_posix()): "benchmark SHA-256 mismatch",
            ("REPO003", removed.as_posix()): "benchmark file is missing",
            ("REPO003", extra.as_posix()): "unexpected benchmark file",
        })

    def test_repo003_missing_or_invalid_manifest_only_matters_with_benchmark(self):
        self.assertEqual(self.issues(), [])
        self.write_contract(benchmark_manifest=repo_lint.BENCHMARK_HASHES.as_posix())
        (self.root / repo_lint.BENCHMARK_CASES).mkdir(parents=True)
        self.assertEqual([issue.code for issue in self.issues()], ["REPO003"])
        self.write(repo_lint.BENCHMARK_HASHES, "{}")
        self.assertEqual([issue.code for issue in self.issues()], ["REPO003"])

    def test_repo004_only_four_final_deliverables_at_root(self):
        self.write_contract(expected_routes=["CASE-ALPHA", "CASE-BETA", "CASE-GAMMA", "CASE-DELTA"])
        root = repo_lint.SUBMISSION_FLOWSHEETS
        routes = (
            "CASE-ALPHA_PASS_run-1.apwz", "CASE-BETA_PASS_run_2.apwz",
            "CASE-GAMMA_DIAGNOSTIC_run.2.apwz", "CASE-DELTA_PASS_run.apwz",
        )
        for name in routes:
            self.write(root / name)
        self.write(root / "runs" / "details.rep")
        self.assertEqual(self.issues(), [])

        (self.root / root / routes[0]).unlink()
        for name in ("CASE-BETA_DIAGNOSTIC_another.apwz", "CASE-BETA-OLD_PASS_run.apwz", "CASE-GAMMA_FINAL_bad.apwz", "notes.txt"):
            self.write(root / name)
        for suffix in ("rep", "his", "log", "inp", "bkp"):
            self.write(root / f"intermediate.{suffix}")
        issues = self.issues()
        self.assertEqual([issue.code for issue in issues], ["REPO004"] * 10)
        self.assertIn("missing final deliverable for CASE-ALPHA", {issue.message for issue in issues})
        self.assertIn("duplicate final deliverable for CASE-BETA", {issue.message for issue in issues})

    def test_repo005_detects_line_numbers_and_declarations_across_word_runs(self):
        bad_manuscript = self.docx("paper/Manuscript_v1.docx", **{
            "word/document.xml": "<w:sectPr><w:lnNumType/></w:sectPr>",
            "word/footer1.xml": "<w:p><w:r><w:t>Declaration of </w:t></w:r><w:r><w:t>Generative AI</w:t></w:r></w:p>",
        })
        self.docx("paper/Cover_Letter v2.docx", **{
            "word/document.xml": "<w:p><w:r><w:t>AI-</w:t></w:r><w:r><w:t>assisted technologies</w:t></w:r></w:p>",
        })
        self.docx("paper/supplementary.docx", **{
            "word/settings.xml": "<w:lnNumType w:countBy=\"1\"/>",
        })
        problems = repo_lint.check_submission_docx(bad_manuscript)
        self.assertEqual(len(problems), 2)
        self.assertIn("lnNumType", problems[0])
        self.assertIn("declaration", problems[1])
        issues = self.issues()
        self.assertEqual([issue.code for issue in issues], ["REPO005"] * 4)
        self.assertEqual({issue.path for issue in issues}, {
            "paper/Manuscript_v1.docx", "paper/Cover_Letter v2.docx", "paper/supplementary.docx",
        })

    def test_repo005_excludes_resources_and_non_submission_documents(self):
        self.write_contract(excluded_dirs=["excluded"])
        banned = {"word/document.xml": "<w:lnNumType/>"}
        self.docx("excluded/Manuscript.docx", **banned)
        self.docx("paper/Appendix.docx", **banned)
        clean = self.docx("paper/Supplementary Material.docx", **{
            "word/document.xml": "<w:p><w:r><w:t>Supporting figure</w:t></w:r></w:p>",
            "docProps/core.xml": "<w:lnNumType/><w:t>Declaration of Generative AI</w:t>",
        })
        self.assertEqual(repo_lint.check_submission_docx(clean), [])
        self.assertEqual(self.issues(), [])

    def test_repo006_resolves_links_and_lints_bundled_inputs(self):
        skill_path = repo_lint.SKILL / "SKILL.md"
        inp_path = repo_lint.SKILL / "assets/nested/demo.INP"
        self.write(repo_lint.SKILL / "references/exists.md")
        self.write(skill_path, "[OK](references/exists.md#heading)\n[Missing](references/missing.md)\n")
        self.write(inp_path, "BLOCK R RPLUG\n  PARAM NTUBE=0")
        issues = self.issues()
        self.assertEqual([(issue.code, issue.path, issue.line) for issue in issues], [
            ("REPO006", skill_path.as_posix(), 2),
            ("REPO006", inp_path.as_posix(), 2),
        ])
        self.assertIn("missing.md", issues[0].message)
        self.assertIn("INP008", issues[1].message)

        self.write(skill_path, "[OK](references/exists.md)")
        self.write(inp_path, "BLOCK R RPLUG\n  PARAM NTUBE=2")
        self.assertEqual(self.issues(), [])

    def test_repo006_lints_inputs_when_skill_is_absent(self):
        self.write(repo_lint.SKILL / "assets/bad.inp", "BLOCK R RPLUG\n  PARAM NTUBE=1")
        self.assertEqual([issue.code for issue in self.issues()], ["REPO006"])

    def test_cli_json_reports_clean_and_failing_exit_status(self):
        args = ["--root", str(self.root), "--json"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(repo_lint.main(args), 0)
        self.assertEqual(json.loads(output.getvalue()), [])
        self.write("scripts/example.py", "Dispatch('Apwn.Document')")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(repo_lint.main(args), 1)
        self.assertEqual(json.loads(output.getvalue())[0]["code"], "REPO001")


if __name__ == "__main__":
    unittest.main()
