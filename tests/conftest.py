"""Test setup shared by the whole suite."""

import unittest

if not hasattr(unittest.TestCase, "enterContext"):
    # unittest.TestCase.enterContext exists from Python 3.11. The package supports 3.10,
    # so give the tests the same helper there.
    def _enter_context(self, cm):
        result = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        return result

    unittest.TestCase.enterContext = _enter_context
