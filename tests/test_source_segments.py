"""Check structural boundaries against original line numbers, without a model."""

import unittest
from importlib.util import find_spec
from unittest.mock import patch

from protocol_audit.source_segments import source_segments
from protocol_audit.submission import RfcSection, build_review_index

HAS_CST = all(find_spec(name) for name in (
    "tree_sitter", "tree_sitter_python", "tree_sitter_c", "tree_sitter_cpp",
))


@unittest.skipUnless(HAS_CST, "Install requirements.txt for CST tests")
class SourceSegmentsTests(unittest.TestCase):
    def split(self, name, text, limit=14_000):
        lines = text.splitlines()
        info, ranges = source_segments(name, lines, limit=limit)
        self.assertNotEqual(info["segmentation"], "lines")
        self.assertEqual([i for a, b, _ in ranges for i in range(a, b)], list(range(len(lines))))
        self.assertTrue(all(0 < b - a and len("\n".join(lines[a:b])) <= limit for a, b, _ in ranges))
        return info, [(a, b, kind) for a, b, kind in ranges if any(s.strip() for s in lines[a:b])]

    def test_python_decorator_async_class_and_ast_inventory(self):
        source = "# 中文\r\n@timer\r\nasync def work():\r\n    return 1\r\n\r\nclass Item:\r\n    pass\r\n"
        info, ranges = self.split("demo.py", source)
        self.assertEqual(info["language"], "python")
        self.assertEqual(ranges, [(0, 4, "decorated_definition"), (5, 7, "class_definition")])
        section = RfcSection("99999", "1", "Item", "Item", 1)
        index, windows = build_review_index({"demo.py": source}, section, "Demo")
        row, = index["files"]
        self.assertEqual(row["functions"][0]["start_line"], 3)
        self.assertEqual([(s["start"], s["end"]) for s in row["segments"]], [(1, 4), (6, 7)])
        self.assertEqual([w.id for w in windows], ["w2", "w1"])

    def test_c_function_crossing_old_windows_and_preprocessor(self):
        source = ("#include <math.h>\n\n#ifdef ENABLE\n/** 计算 */\nint sum(void) {\n"
                  + "  int n = 0;\n" + "  n += 1;\n" * 100 + "  return n;\n}\n\n#endif\n"
                  + "int value(void) { return 3; }\n")
        info, ranges = self.split("sample.c", source)
        self.assertEqual(info["segmentation"], "cst")
        self.assertEqual(ranges, [(0, 2, "other"), (2, 110, "function_definition"),
                                  (110, 111, "function_definition")])

    def test_cpp_template_and_header_language(self):
        text = "namespace demo {\ntemplate<typename T>\nT twice(T x) { return x+x; }\n}\n"
        for ext in ("cc", "cpp", "cxx", "hh", "hpp", "hxx", "h"):
            with self.subTest(ext=ext):
                info, ranges = self.split("demo." + ext, text)
                self.assertEqual(info["language"], "cpp")
                self.assertEqual(ranges, [(0, 4, "template_declaration")])
        self.assertEqual(self.split("plain.h", "int f(void);")[0]["language"], "c")
        self.assertEqual(self.split("box.h", "class Box { public: int f(); };")[1],
                         [(0, 1, "class_specifier")])

    def test_large_definition_prefers_statement_boundaries(self):
        text = "void f(void) {\n" + "    add(\n        3,\n        4);\n" * 7 + "}\n"
        _, ranges = self.split("demo.c", text, limit=70)
        self.assertGreater(len(ranges), 1)
        for _, end, kind in ranges[:-1]:
            self.assertEqual(kind, "statements")
            self.assertTrue(text.splitlines()[end - 1].endswith(");"))

    def test_same_line_and_partial_tree(self):
        text = "int a(){return 1;} int b(){return 2;}\n???\nint c(){return 3;}\n"
        info, ranges = self.split("demo.c", text)
        self.assertEqual(info["segmentation"], "cst_partial")
        self.assertEqual(ranges, [(0, 1, "definitions"), (1, 2, "other"), (2, 3, "function_definition")])

    def test_trailing_comments_do_not_create_a_separate_window(self):
        source = "# 示例\ndef value():\n    return 1\n\n# footer\n# end"
        self.assertEqual(self.split("example.py", source)[1], [(0, 6, "function_definition")])
        source = source.replace("# footer", "print(value())")
        self.assertEqual(self.split("example.py", source)[1][-1], (3, 6, "other"))

    def test_oversized_literal_and_global_code(self):
        text = 'value = """\n' + "a" * 20 + "\n" + "b" * 20 + '\n"""\nprint(value)\n'
        _, ranges = self.split("example.py", text, limit=35)
        self.assertEqual(ranges[0][2], "lines")


class FallbackTests(unittest.TestCase):
    @patch("protocol_audit.source_segments._parse", side_effect=ImportError("missing parser"))
    def test_missing_parser_keeps_legacy_overlap_and_records_reason(self, _):
        info, ranges = source_segments("demo.c", ["int x;"] * 90)
        self.assertEqual(info["segmentation"], "lines")
        self.assertIn("missing parser", info["fallback_reason"])
        self.assertEqual(ranges, [(0, 76, "lines"), (60, 90, "lines")])

    def test_unsplittable_single_line_has_original_line_number(self):
        with self.assertRaisesRegex(ValueError, "demo.c, starting near line 2"):
            source_segments("demo.c", ["", "x" * 60], limit=55)
