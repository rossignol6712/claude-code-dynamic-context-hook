import unittest

from demo.context_hook import ContextStore


class ContextStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ContextStore()

    def test_interactive_turn_gets_runtime_and_consumes_one_shot(self) -> None:
        self.store.arm_one_shot("Review trust boundaries first.")
        self.store.prepare_turn(
            kind="interactive",
            prompt="Review auth.py",
            runtime_context="branch=feature/auth; ci=passing",
        )

        context = self.store.build_context("Review auth.py")

        self.assertIn("[Runtime state]", context)
        self.assertIn("branch=feature/auth", context)
        self.assertIn("[One-time instruction]", context)
        self.assertFalse(self.store.one_shot_pending)

    def test_scheduled_turn_does_not_consume_one_shot(self) -> None:
        self.store.arm_one_shot("Review trust boundaries first.")
        self.store.prepare_turn(
            kind="scheduled",
            prompt="Run scheduled check",
            runtime_context="branch=main",
            turn_context="trigger=hourly",
        )

        context = self.store.build_context("Run scheduled check")

        self.assertIn("[Runtime state]", context)
        self.assertIn("[Turn context]", context)
        self.assertNotIn("[One-time instruction]", context)
        self.assertTrue(self.store.one_shot_pending)

    def test_mismatched_prompt_returns_nothing_and_preserves_one_shot(self) -> None:
        self.store.arm_one_shot("Review trust boundaries first.")
        self.store.prepare_turn(kind="interactive", prompt="Expected prompt")

        context = self.store.build_context("Different prompt")

        self.assertEqual("", context)
        self.assertTrue(self.store.one_shot_pending)

    def test_internal_turn_gets_no_context(self) -> None:
        self.store.arm_one_shot("Review trust boundaries first.")
        self.store.prepare_turn(
            kind="internal",
            prompt="Rotate local logs",
            runtime_context="branch=main",
            turn_context="source=maintenance",
        )

        context = self.store.build_context("Rotate local logs")

        self.assertEqual("", context)
        self.assertTrue(self.store.one_shot_pending)

    def test_only_one_turn_can_be_active(self) -> None:
        self.store.prepare_turn(kind="interactive", prompt="First")

        with self.assertRaisesRegex(RuntimeError, "already active"):
            self.store.prepare_turn(kind="interactive", prompt="Second")

        self.store.clear_turn()
        self.store.prepare_turn(kind="interactive", prompt="Second")


if __name__ == "__main__":
    unittest.main()

