"""Old program names become the clean ones, the same way as in Student Payments."""
import hashlib
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helpers import STANDARD_COLLEGE_CODES, infer_student_level, map_college_code  # noqa: E402
from program_catalog import CATALOG, college_name, college_options, program_options, recognize_program  # noqa: E402
from workspace_guard import infer_explicit_program_level  # noqa: E402

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "program_catalog_cases.json"), encoding="utf-8") as fh:
    CASES = json.load(fh)


class ProgramCatalogTests(unittest.TestCase):
    def test_01_same_list_as_student_payments(self):
        """tests/student-programs.test.js in the other app checks the same number."""
        text = json.dumps(CATALOG, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "d43d360b30c857e70c5c01c2612541c4daadb8c262df56d6c76082d4ffaa8819",
        )

    def test_02_every_recorded_name_is_recognised_and_clean_names_are_stable(self):
        for raw, program, level in CASES:
            r = recognize_program(raw)
            self.assertEqual((r.program, r.level, r.known), (program, level, True), raw)
        for p in program_options():
            r = recognize_program(p["name"])
            self.assertEqual((r.program, r.level, r.known), (p["name"], p["level"], True))

    def test_03_unknown_names_are_kept_without_the_tag(self):
        r = recognize_program("(UG) Undergraduate / Bachelor of Science / Robotics-26")
        self.assertEqual((r.program, r.level, r.known), ("Undergraduate / Bachelor of Science / Robotics-26", "UG", False))
        self.assertIsNone(recognize_program("(PG)").program)
        self.assertIsNone(recognize_program(None).program)

    def test_04_level_comes_from_the_program(self):
        self.assertEqual(infer_student_level("UG", "Executive MBA"), "PG")
        self.assertEqual(infer_student_level("PG", "Computer Science"), "UG")
        self.assertEqual(infer_student_level("PG", "Robotics"), "PG")
        self.assertEqual(infer_explicit_program_level("Computer Science"), "UG")
        self.assertEqual(infer_explicit_program_level("Informatics (Professional Master)"), "PG")

    def test_05_clean_college_names_keep_their_tuition_code(self):
        for c in college_options():
            self.assertEqual(map_college_code(c["name"], STANDARD_COLLEGE_CODES), c["code"])
            self.assertEqual(college_name(c["code"]), c["name"])


if __name__ == "__main__":
    unittest.main()
