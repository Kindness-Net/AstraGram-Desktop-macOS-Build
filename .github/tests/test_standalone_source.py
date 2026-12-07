from pathlib import Path
import unittest


WORKFLOW = (Path(__file__).resolve().parents[1] / "workflows/build.yml").read_text()


def step(name):
    return WORKFLOW.split(f"      - name: {name}\n", 1)[1].split(
        "\n      - name:", 1
    )[0]


class StandaloneSourceTests(unittest.TestCase):
    def test_release_outputs_remain_release_only_and_dispatch_checks_removed(self):
        for name in ("Pack update.", "Write artifact provenance."):
            with self.subTest(name=name):
                self.assertIn("if: ${{ !inputs.build_only }}", step(name))
        for removed in (
            "Validate dispatcher.",
            "Validate source request.",
            "Validate standalone source.",
        ):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, WORKFLOW)

    def test_manual_mode_is_opt_in_and_artifacts_are_distinct(self):
        inputs = WORKFLOW.split("    inputs:\n", 1)[1]
        build_only = inputs.split("      build_only:\n", 1)[1].split("      source_sha:", 1)[0]
        self.assertIn("default: false", build_only)
        self.assertIn("type: boolean", build_only)
        self.assertIn("inputs.build_only && format('Validation-{0}-AstraGram-", WORKFLOW)
        self.assertIn("inputs.build_only && 'build-only' || 'release'", WORKFLOW)


if __name__ == "__main__":
    unittest.main()
