import unittest


class PackageSmokeTest(unittest.TestCase):
    def test_package_imports(self):
        import forensic_timeline

        self.assertEqual(forensic_timeline.__name__, "forensic_timeline")
