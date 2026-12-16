import unittest


class Demo(unittest.TestCase):
    def test_fails_on_purpose(self):
        self.fail("scratch branch: proves the workflow turns red")
