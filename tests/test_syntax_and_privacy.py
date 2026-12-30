"""Compile-check all integration Python modules, validate JSON manifests, and enforce privacy."""

import ast
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = re.compile(
    r"\b(chartres|montparnasse|rambouillet|mansart|rouget|terrier|prairie|racinay|cernay|chevreuse|cerrsy|c01736|c01744|5301|5303|5313|5330)\b",
    re.IGNORECASE,
)


class TestSyntaxAndPrivacy(unittest.TestCase):
    def test_all_python_files_parse_cleanly(self) -> None:
        py_files = list((ROOT / "custom_components" / "idfm_commute").glob("*.py"))
        self.assertGreaterEqual(len(py_files), 8)
        for path in py_files:
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path))

    def test_all_json_files_valid_and_version_0_2_0(self) -> None:
        json_files = [
            ROOT / "hacs.json",
            *list((ROOT / "custom_components" / "idfm_commute").rglob("*.json")),
        ]
        for path in json_files:
            data = json.loads(path.read_text(encoding="utf-8"))
            if path.name == "manifest.json":
                self.assertEqual(data["version"], "0.2.0")
                self.assertIn("frontend", data["dependencies"])
                self.assertIn("http", data["dependencies"])

    def test_no_personal_corridor_identifiers(self) -> None:
        for path in ROOT.rglob("*"):
            if ".git" in path.parts or "__pycache__" in path.parts or not path.is_file():
                continue
            if path.name == "test_syntax_and_privacy.py" or path.suffix in (".png",):
                continue
            text = path.read_text(encoding="utf-8")
            match = FORBIDDEN.search(text)
            self.assertIsNone(match, f"Forbidden identifier {match.group(0) if match else ''} in {path}")


if __name__ == "__main__":
    unittest.main()
